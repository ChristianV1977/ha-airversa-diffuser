"""Persistent BLE connection manager for an Airversa Scenta diffuser.

This is the integration equivalent of the original add-on's ``diffuser_daemon.py``.
The key difference: instead of talking to BlueZ directly with a bare
``BleakScanner`` / ``BleakClient`` (which only ever sees the host's own
adapter), it goes through Home Assistant's Bluetooth stack:

* ``bluetooth.async_ble_device_from_address(..., connectable=True)`` returns a
  ``BLEDevice`` that may live behind an ESPHome / Shelly **Bluetooth proxy**.
* ``bleak_retry_connector.establish_connection`` routes the connection through
  whichever adapter or proxy actually has the best path to the device.

The result is the same persistent-connection + keepalive + auto-reconnect
behaviour as the add-on, but no longer limited to the host's internal antenna.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import timedelta

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CHAR_UUID,
    DOMAIN,
    CONNECT_BACKOFF,
    IDLE_AFTER,
    STALE_AFTER_H,
    CMD_OFF,
    CMD_ON,
    DEVICE_WAIT_TIMEOUT,
    HANDSHAKE,
    HANDSHAKE_SETTLE,
    KEEPALIVE,
    KEEPALIVE_SETTLE,
    RECONNECT_DELAY,
    SESSION_BUDGET,
    CONFIRM_WAIT,
    DEFAULT_RANGE,
    SLOTS,
)
from .protocol import (
    build_write, content_key, days_to_text, is_allday, local_copy, parse_slot, range_text,
)

_LOGGER = logging.getLogger(__name__)


class AirversaDiffuser:
    """BLE link to one diffuser: on demand (default) or permanent (keep=True)."""

    def __init__(
        self, hass: HomeAssistant, address: str, keepalive: float,
        keep: bool = False, write_enabled: bool = False,
    ) -> None:
        self.hass = hass
        self.address = address.upper()
        self.keepalive = keepalive
        self.keep = keep  # True = permanent link like before
        self.write_enabled = write_enabled  # gate for schedule writes (slots)

        self._client: BleakClientWithServiceCache | None = None
        self._run_task: asyncio.Task | None = None
        self._ka_task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()  # one session at a time
        self._idle_gen = 0
        self._idle_handle: asyncio.TimerHandle | None = None
        self._store = Store(hass, 1, f"{DOMAIN}.{self.address.replace(':', '').lower()}")

        self._connected = False
        self._login_evt = asyncio.Event()
        self._login_error = False
        self._seen_4d = False
        self._t0 = 0.0  # loop time at connect start
        self._last_push = 0.0
        self._fresh_slots: set[int] = set()

        self._listeners: set[CALLBACK_TYPE] = set()
        # cached values (persisted in Store, survive HA restart)
        self._is_on: bool | None = None
        self.fan: bool | None = None
        self.custom: bool | None = None
        self.slots: dict[int, bytes] = {}  # 4A layout per slot index
        self.last_range: dict[int, tuple] = {}  # last non-ganztägig (start, end) per slot
        self.paused: list[str] | None = None  # content keys of slots paused by pause_schedules
        self.last_contact = None  # datetime of last status push
        self.reply: bool | None = None  # per connection

    # ------------------------------------------------------------------ state
    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def is_on(self) -> bool | None:
        return self._is_on

    @property
    def fresh(self) -> bool:
        """Entities stay available while the last contact is younger than 2 h."""
        return self.last_contact is not None and (
            dt_util.utcnow() - self.last_contact < timedelta(hours=STALE_AFTER_H)
        )

    def slot_info(self, n: int) -> dict | None:
        raw = self.slots.get(n)
        return None if raw is None else parse_slot(raw)

    @property
    def times(self) -> tuple[int, int] | None:
        """(spray s, pause s) of slot 1 if the device reports custom times."""
        s = self.slot_info(1)
        if not self.custom or s is None or "on" not in s:
            return None
        return (s["on"], s["off"])

    @callback
    def add_listener(self, update_callback: CALLBACK_TYPE) -> Callable[[], None]:
        self._listeners.add(update_callback)
        return lambda: self._listeners.discard(update_callback)

    @callback
    def _notify_listeners(self) -> None:
        for update_callback in list(self._listeners):
            update_callback()

    def _data(self) -> dict:
        return {
            "is_on": self._is_on, "fan": self.fan, "custom": self.custom,
            "slots": {str(k): v.hex() for k, v in self.slots.items()},
            "ranges": {str(k): [list(v[0]), list(v[1])] for k, v in self.last_range.items()},
            "paused": self.paused,
            "last": None if self.last_contact is None else self.last_contact.isoformat(),
        }

    async def _async_load(self) -> None:
        try:
            d = await self._store.async_load() or {}
            self._is_on, self.fan, self.custom = d.get("is_on"), d.get("fan"), d.get("custom")
            self.slots = {int(k): bytes.fromhex(v) for k, v in d.get("slots", {}).items()}
            self.last_range = {int(k): (tuple(v[0]), tuple(v[1])) for k, v in d.get("ranges", {}).items()}
            self.paused = d.get("paused")
            if d.get("last"):
                self.last_contact = dt_util.parse_datetime(d["last"])
        except Exception as err:  # noqa: BLE001 - cache is optional
            _LOGGER.warning("%s: cache not loaded: %s", self.address, err)

    @callback
    def _touch(self) -> None:
        """Successful status response: refresh timestamp and persist."""
        self.last_contact = dt_util.utcnow()
        self._store.async_delay_save(self._data, 5)

    # ------------------------------------------------------------- lifecycle
    async def async_start(self) -> None:
        await self._async_load()
        self._stop.clear()
        if self.keep:
            self._start_run()

    def _start_run(self) -> None:
        self._stop.clear()
        self._run_task = self.hass.async_create_background_task(
            self._run(), name=f"airversa_diffuser[{self.address}]"
        )

    async def _stop_run(self) -> None:
        self._stop.set()
        if self._run_task:
            self._run_task.cancel()
            try:
                await self._run_task
            except asyncio.CancelledError:
                pass
            self._run_task = None

    def _cancel_idle(self) -> None:
        self._idle_gen += 1
        if self._idle_handle:
            self._idle_handle.cancel()
            self._idle_handle = None

    async def async_set_keep(self, keep: bool) -> None:
        """True = permanent link, False = on demand (frees the slot for the app)."""
        async with self._lock:
            if keep == self.keep:
                return
            self.keep = keep
            self._cancel_idle()
            if keep:
                await self._async_close()
                self._start_run()
            else:
                await self._stop_run()
                await self._async_close()

    async def async_stop(self) -> None:
        self._cancel_idle()
        await self._stop_run()
        await self._async_close()
        await self._store.async_save(self._data())

    async def _async_close(self) -> None:
        if self._ka_task and self._ka_task is not asyncio.current_task():
            self._ka_task.cancel()
        self._ka_task = None
        client = self._client
        self._client = None
        self._connected = False
        if client is not None:
            try:
                await client.stop_notify(CHAR_UUID)
            except Exception as err:  # noqa: BLE001 - best effort
                _LOGGER.debug("%s: stop_notify failed: %s", self.address, err)
            try:
                await client.disconnect()
            except BleakError as err:
                _LOGGER.debug("%s: error during disconnect: %s", self.address, err)
        self._notify_listeners()

    # --------------------------------------------------------------- session
    async def _acquire_connected(self) -> None:
        """Take the lock and make sure a link exists (cancel-safe)."""
        await self._lock.acquire()
        try:
            self._cancel_idle()
            await self._ensure_connected()
        except BaseException:
            # also on budget timeout: drop a half-open link, free the lock
            try:
                if not self.keep:
                    await self._async_close()
            finally:
                self._lock.release()
            raise

    @asynccontextmanager
    async def _session(self, idle: float = IDLE_AFTER, budget: float = SESSION_BUDGET):
        """Lock + link within `budget` s (else abort, nothing runs later), disconnect `idle` s later."""
        try:
            await asyncio.wait_for(self._acquire_connected(), budget)
        except asyncio.TimeoutError as err:
            raise HomeAssistantError("Diffusor belegt (App verbunden?), bitte später erneut") from err
        try:
            yield
        finally:
            try:
                if not self.keep:
                    if idle <= 0:
                        await self._async_close()
                    else:
                        gen = self._idle_gen

                        async def _idle_close() -> None:
                            async with self._lock:
                                if gen == self._idle_gen and not self.keep:
                                    await self._async_close()

                        self._idle_handle = self.hass.loop.call_later(
                            idle, lambda: self.hass.async_create_task(_idle_close())
                        )
            finally:
                self._lock.release()

    async def _ensure_connected(self) -> None:
        if self._client is not None and self._client.is_connected and self._connected:
            return
        if self.keep:  # background loop owns the link: wait for it
            for _ in range(20):
                if self._connected:
                    return
                await asyncio.sleep(1)
            raise HomeAssistantError("Diffusor nicht verbunden (Dauerverbindung)")
        last: Exception | None = None
        for delay in CONNECT_BACKOFF:
            await asyncio.sleep(delay)
            try:
                await self._async_open()
                return
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                last = err
                _LOGGER.debug("%s: connect attempt failed: %s", self.address, err)
                await self._async_close()
        raise HomeAssistantError(f"Diffusor nicht erreichbar (belegt oder ausser Reichweite): {last}")

    async def _async_open(self) -> None:
        """Connect, login (PIN frame from const), keepalive, time sync."""
        device = bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
        if device is None:
            raise HomeAssistantError("Diffusor wird nicht beworben")
        loop = asyncio.get_running_loop()
        self._t0 = loop.time()
        self._login_evt.clear()
        self._login_error = False
        self._seen_4d = False
        self._fresh_slots = set()
        self.reply = None
        client = await establish_connection(
            BleakClientWithServiceCache, device, self.address,
            disconnected_callback=self._on_disconnect, max_attempts=2,
        )
        self._client = client
        await client.start_notify(CHAR_UUID, self._on_notify)
        await asyncio.sleep(HANDSHAKE_SETTLE)
        await client.write_gatt_char(CHAR_UUID, HANDSHAKE, response=False)
        try:
            await asyncio.wait_for(self._login_evt.wait(), 2.0)
        except asyncio.TimeoutError:
            pass  # older firmware answered late/never in earlier tests; carry on
        if self._login_error:
            raise HomeAssistantError("Login abgelehnt (PIN)")
        await asyncio.sleep(KEEPALIVE_SETTLE)
        await client.write_gatt_char(CHAR_UUID, KEEPALIVE, response=False)
        await self._async_time_sync()
        self._connected = True
        self._notify_listeners()
        _LOGGER.info("%s: connected + handshaked", self.address)
        if not self.keep:
            self._ka_task = self.hass.async_create_background_task(
                self._ka_loop(client), name=f"airversa_ka[{self.address}]"
            )

    async def _ka_loop(self, client) -> None:
        while client.is_connected:
            await asyncio.sleep(self.keepalive)
            try:
                await client.write_gatt_char(CHAR_UUID, KEEPALIVE, response=False)
            except BleakError as err:
                _LOGGER.debug("%s: keepalive failed (%s)", self.address, err)
                return

    async def _await_quiet(self, max_wait: float = 8.0, quiet: float = 1.5) -> None:
        """Wait until the connect-time pushes have stopped arriving."""
        loop = asyncio.get_running_loop()
        end = loop.time() + max_wait
        while loop.time() < end:
            await asyncio.sleep(0.25)
            if self._last_push >= self._t0 and loop.time() - self._last_push > quiet:
                return

    async def async_status_check(self, _now=None, raise_err: bool = False) -> None:
        """Periodic check: connect, collect pushes, disconnect right away.

        Busy/unreachable fails silently (debug log), the next interval counts;
        raise_err=True (button, services) reports it to the caller.
        """
        if self.keep:
            return  # live link already delivers the pushes
        try:
            async with self._session(idle=0):
                await self._await_quiet()
            for n in sorted(self.slots):
                _LOGGER.info("%s: slot %d: %s", self.address, n, self._slot_text(n))
        except HomeAssistantError as err:
            _LOGGER.debug("%s: status check failed: %s", self.address, err)
            if raise_err:
                raise
        self._notify_listeners()  # lets availability expire after 2 h

    def _slot_text(self, n: int) -> str:
        s = self.slot_info(n)
        if s is None:
            return "-"
        t = f"{range_text(s)} {days_to_text(s['days'])}"
        t += f" belegt={s['occupied']} aktiv={s['active']} luefter={s['fan']} wm={s['work_mode']}"
        if "on" in s:
            t += f" {s['on']}s/{s['off']}s"
        return t

    # -------------------------------------------------------------- commands
    async def _write(self, data: bytes) -> None:
        client = self._client
        if client is None or not client.is_connected:
            raise HomeAssistantError("Diffusor nicht verbunden")
        try:
            await client.write_gatt_char(CHAR_UUID, data, response=False)
        except BleakError as err:
            raise HomeAssistantError(f"Schreiben fehlgeschlagen: {err}") from err

    async def async_turn_on(self) -> None:
        async with self._session():
            await self._write(CMD_ON)
        self._is_on = True  # 0x59 corrects while the link is up
        self._notify_listeners()

    async def async_turn_off(self) -> None:
        async with self._session():
            await self._write(CMD_OFF)
        self._is_on = False
        self._notify_listeners()

    async def async_set_fan(self, on: bool) -> None:
        async with self._session():
            await self._write(bytes.fromhex("2a01020" + ("3" if on else "1")))
        self.fan = on  # no push follows (only aa01 ack); next connect corrects
        self._notify_listeners()

    async def async_set_times(self, spray: int | None = None, pause: int | None = None) -> None:
        """Legacy numbers: slot 1 spray/pause (not behind the schedule gate)."""
        cur = self.times
        if cur is None:
            raise HomeAssistantError("slot 1 not read yet or device has no custom times")
        await self.async_write_slot(
            1, gate=False,
            on=cur[0] if spray is None else spray, off=cur[1] if pause is None else pause,
        )

    async def async_write_slot(self, n: int, gate: bool = True, **ch) -> None:
        """Read-modify-write of one slot; the cache changes only after the device confirms."""
        if gate and not self.write_enabled:
            raise HomeAssistantError("Zeitplan-Schreiben ist gesperrt (Schalter 'Zeitplan-Schreiben freigeben')")
        try:
            async with self._session():
                if n not in self._fresh_slots:
                    await self._await_quiet()
                base = self.slots.get(n)
                if n not in self._fresh_slots or base is None:
                    raise HomeAssistantError(f"Zeitplan {n} wurde nicht gelesen, Schreiben abgebrochen")
                try:
                    frame = build_write(base, bool(self.fan), **ch)
                except ValueError as err:
                    raise HomeAssistantError(str(err)) from err
                _LOGGER.info("%s: write slot %d %s", self.address, n, sorted(ch))
                await self._write(frame)
                expected = local_copy(base, frame)
                if not await self._confirm_slot(n, expected):
                    if n not in self._fresh_slots:  # no push at all: cache stays as before the write
                        self.slots[n] = base
                    _LOGGER.warning("%s: slot %d: write not confirmed by the device, cache unchanged", self.address, n)
                    raise HomeAssistantError(f"Zeitplan {n}: Schreiben vom Diffusor nicht bestätigt")
                self._store.async_delay_save(self._data, 5)
        finally:
            self._notify_listeners()  # entities fall back to the cached (old) value on failure

    async def _confirm_slot(self, n: int, expected: bytes) -> bool:
        """No read command exists: re-connect so the device pushes 0x4A again, compare.

        The push itself updates the cache (_on_notify); a mismatch is logged, the device value wins.
        """
        await asyncio.sleep(1.0)  # let the device store the frame
        self._fresh_slots.discard(n)
        await self._async_close()
        if not self.keep:  # keep=True: the run loop reconnects by itself
            try:
                await self._async_open()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s: re-connect for confirmation failed: %s", self.address, err)
                await self._async_close()
                return False
        loop = asyncio.get_running_loop()
        end = loop.time() + CONFIRM_WAIT + (RECONNECT_DELAY + 5 if self.keep else 0)
        while n not in self._fresh_slots:
            if loop.time() > end:
                return False
            await asyncio.sleep(0.25)
        got = self.slots[n]
        if got[5:] != expected[5:]:
            _LOGGER.warning("%s: slot %d: device reports %s, expected %s", self.address, n,
                            self._slot_text(n), self._text_of(expected))
            return False
        return True

    def _text_of(self, raw: bytes) -> str:
        s = parse_slot(raw)
        return "-" if s is None else f"{range_text(s)} {days_to_text(s['days'])} aktiv={s['active']}"

    async def async_set_allday(self, n: int, on: bool) -> None:
        """'ganztägig' = start = end = 00:00 (app convention); off restores the last known range."""
        if on:
            await self.async_write_slot(n, start=(0, 0), end=(0, 0))
        else:
            s, e = self.last_range.get(n, DEFAULT_RANGE)
            await self.async_write_slot(n, start=s, end=e)

    async def async_pause_schedules(self) -> None:
        """Switch all active slots off, remembering them by content (not by index)."""
        if not self.write_enabled:
            raise HomeAssistantError("Zeitplan-Schreiben ist gesperrt (Schalter 'Zeitplan-Schreiben freigeben')")
        if self.paused is not None:
            _LOGGER.debug("%s: already paused (%s)", self.address, self.paused)
            return
        await self.async_status_check(raise_err=True)  # indices/content as of now
        act = [(n, s) for n in range(1, SLOTS + 1) if (s := self.slot_info(n)) and s["active"]]
        self.paused = [content_key(s) for _, s in act]
        await self._store.async_save(self._data())  # remember first, then switch off
        for n, _ in act:
            await self.async_write_slot(n, active=False)

    async def async_resume_schedules(self) -> None:
        """Switch the remembered slots on again, matched by content; index shifts do not matter."""
        if not self.write_enabled:
            raise HomeAssistantError("Zeitplan-Schreiben ist gesperrt (Schalter 'Zeitplan-Schreiben freigeben')")
        if self.paused is None:
            return
        await self.async_status_check(raise_err=True)
        todo, used = list(self.paused), set()
        for key in list(todo):
            hit = next((n for n in range(1, SLOTS + 1) if n not in used
                        and (s := self.slot_info(n)) and content_key(s) == key), None)
            if hit is None:
                _LOGGER.warning("%s: schedule %r no longer exists, not restored", self.address, key)
            else:
                used.add(hit)
                if not self.slot_info(hit)["active"]:
                    await self.async_write_slot(hit, active=True)
            todo.remove(key)
            self.paused = todo  # a failure above keeps the rest for the next resume
            await self._store.async_save(self._data())
        self.paused = None
        await self._store.async_save(self._data())
        self._notify_listeners()

    async def _async_time_sync(self) -> None:
        n = dt_util.now()
        await self._async_write(
            bytes([0x21, n.isoweekday() % 7, n.year % 100, n.month, n.day, n.hour, n.minute, n.second])
        )

    async def _async_write(self, data: bytes) -> None:
        """Best-effort write (acks, time sync)."""
        client = self._client
        if client is None or not client.is_connected:
            return
        try:
            await client.write_gatt_char(CHAR_UUID, data, response=False)
        except BleakError as err:
            _LOGGER.debug("%s: write failed: %s", self.address, err)

    # ----------------------------------------------------------- ble notify
    @callback
    def _on_notify(self, _char, data: bytearray) -> None:
        payload = bytes(data)
        if not payload:
            return
        head = payload[0]
        # 0x8F = login reply: log only its length, never the raw bytes.
        if head == 0x8F:
            b13 = payload[13] if len(payload) > 13 else None
            b14 = payload[14] if len(payload) > 14 else None
            self.custom = None if b13 is None else bool(b13 & 4)
            self.reply = None if b14 is None else bool(b14 & 0x80)
            self._login_error = b"ERROR" in payload
            self._login_evt.set()
            _LOGGER.debug("%s: RX login reply len=%d error=%s custom=%s reply=%s",
                          self.address, len(payload), self._login_error, self.custom, self.reply)
        else:
            _LOGGER.debug("%s: RX %s", self.address, payload.hex())
        if head in (0x4A, 0x4D, 0x59):
            self._last_push = asyncio.get_running_loop().time()
        if head == 0x4D and len(payload) > 1 and not self._seen_4d:
            # first 0x4D per connection: byte1 bit0 = enable (protocol doc section 5)
            self._seen_4d = True
            self._is_on = bool(payload[1] & 1)
            self._touch()
            self._notify_listeners()
        elif head == 0x59 and len(payload) > 2:
            # byte2 low3 = program source, 0 = idle/off; measured 28.11.
            running = (payload[2] & 7) != 0
            self._touch()
            if running != self._is_on:
                self._is_on = running
            self._notify_listeners()
        elif head == 0x4A and len(payload) >= 14 and 1 <= payload[5] <= SLOTS:
            self.slots[payload[5]] = payload
            self._fresh_slots.add(payload[5])
            if (s := parse_slot(payload)) and not is_allday(s):
                self.last_range[payload[5]] = (s["start"], s["end"])
            if payload[5] == 1:
                self.fan = bool(payload[3] & 2)
            self._touch()
            self._notify_listeners()
        # With login flag reply the device expects CMD|0x80 per push (4A: + aroma + slot).
        if self.reply and head < 0x80 and head != 0x8F:
            ack = bytes([head | 0x80])
            if head == 0x4A and len(payload) > 5:
                ack += bytes([payload[1], payload[5]])
            self.hass.async_create_task(self._async_write(ack))

    @callback
    def _on_disconnect(self, _client) -> None:
        _LOGGER.debug("%s: link dropped", self.address)
        self._connected = False
        self._notify_listeners()

    # ------------------------------------------------- permanent-link loop
    async def _run(self) -> None:
        """keep=True: connect, hold, keepalive, reconnect (old behaviour)."""
        while not self._stop.is_set():
            if bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True) is None:
                _LOGGER.debug("%s: not advertising; waiting", self.address)
                await self._async_wait_for_device()
                continue
            try:
                await self._async_open()
                await self._ka_loop(self._client)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep the loop alive
                _LOGGER.debug("%s: connection error: %s", self.address, err)
            finally:
                await self._async_close()
            if not self._stop.is_set():
                await asyncio.sleep(RECONNECT_DELAY)

    async def _async_wait_for_device(self) -> None:
        """Block until the device is seen by any adapter/proxy, or timeout."""
        found = asyncio.Event()

        @callback
        def _on_advert(_si: bluetooth.BluetoothServiceInfoBleak, _c: bluetooth.BluetoothChange) -> None:
            found.set()

        cancel = bluetooth.async_register_callback(
            self.hass, _on_advert,
            bluetooth.BluetoothCallbackMatcher(address=self.address, connectable=True),
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
        try:
            await asyncio.wait_for(found.wait(), timeout=DEVICE_WAIT_TIMEOUT)
        except asyncio.TimeoutError:
            pass
        finally:
            cancel()

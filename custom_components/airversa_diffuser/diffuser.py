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
from datetime import datetime, timedelta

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
    LOCK_WAIT,
    CONNECT_BUDGET,
    NAME_BYTES,
    CONFIRM_WAIT,
    DEFAULT_RANGE,
    SLOTS,
    OIL_CAPACITY,
    OIL_FALLBACK_CYCLE,
    OIL_ML_PER_SPRAY_S,
)
from .protocol import (
    build_write, content_key, days_to_text, decode_name, encode_name, is_allday, local_copy,
    parse_fill, parse_slot, range_text, spray_seconds,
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
        self._fresh: set[int] = set()  # slot numbers 1..5 and pushes 0x42 / 0x48 seen on this connection
        self._busy: str | None = None  # name of the operation holding the session
        self.last_op: dict | None = None
        self.device_name: str | None = None
        self.name_raw: bytes | None = None
        self.oil_name: str | None = None
        self.oil_raw: bytes | None = None
        self.oil_custom: str = ""
        self.oil_total: int | None = None  # 0x4B bytes 2-3 = tank capacity mL (400), app-managed
        self.oil_rest: int | None = None
        self._acks: set[int] = set()
        self._clock = dt_util.now  # tests replace it
        self.oil_est: float | None = None  # estimated mL (model, see const.OIL_ML_PER_SPRAY_S); None until "Nachgefüllt"
        self._oil_ts: datetime | None = None  # naive local time up to which oil_est is integrated
        self.fill_raw: bytes | None = None  # last 0x43 push (label + refill record the app wrote into the device)
        self.fill: dict | None = None  # parse_fill() of it
        self.fill_anchor: dict | None = None  # {time, amount, rest}: the refill record the model started from
        self.op_counter: int | None = None  # 0x4E u32 = cumulative spray seconds (measured 29.11.)
        self.counter_anchor: int | None = None  # op_counter value at the last refill; None = take the next 0x4E value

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
            "paused": self.paused, "name": self.name_raw.hex() if self.name_raw else None,
            "oil": self.oil_raw.hex() if self.oil_raw else None, "oil_custom": self.oil_custom,
            "oil_est": self.oil_est, "oil_ts": None if self._oil_ts is None else self._oil_ts.isoformat(),
            "fill": self.fill_raw.hex() if self.fill_raw else None, "fill_anchor": self.fill_anchor, "op_counter": self.op_counter,
            "counter_anchor": self.counter_anchor,
            "last": None if self.last_contact is None else self.last_contact.isoformat(),
        }

    async def _async_load(self) -> None:
        try:
            d = await self._store.async_load() or {}
            self._is_on, self.fan, self.custom = d.get("is_on"), d.get("fan"), d.get("custom")
            self.slots = {int(k): bytes.fromhex(v) for k, v in d.get("slots", {}).items()}
            self.last_range = {int(k): (tuple(v[0]), tuple(v[1])) for k, v in d.get("ranges", {}).items()}
            self.paused = d.get("paused")
            self._set_name(bytes.fromhex(d["name"])) if d.get("name") else None
            self._set_oil(bytes.fromhex(d["oil"])) if d.get("oil") else None
            self.oil_custom = d.get("oil_custom") or ""
            self.oil_est = d.get("oil_est")
            if d.get("fill"):
                self.fill_raw = bytes.fromhex(d["fill"])
                self.fill = parse_fill(self.fill_raw)
            self.fill_anchor = d.get("fill_anchor")
            self.op_counter = d.get("op_counter")
            self.counter_anchor = d.get("counter_anchor")
            if "counter_anchor" not in d and (self.fill_anchor or {}).get("time", "").startswith("2026-11-29T13:52"):
                self.counter_anchor = 576  # shortcut: one-off seed for the 29.11. refill (first counter read after it, 15:07)
            self._oil_ts = datetime.fromisoformat(d["oil_ts"]) if d.get("oil_ts") else None
            if d.get("last"):
                self.last_contact = dt_util.parse_datetime(d["last"])
        except Exception as err:  # noqa: BLE001 - cache is optional
            _LOGGER.warning("%s: cache not loaded: %s", self.address, err)

    def _set_name(self, raw: bytes) -> None:
        self.name_raw, self.device_name = raw, decode_name(raw[1:1 + NAME_BYTES])  # push 0x42: name from byte 1 (live 29.11.: SP2ANA_7F00013C)

    def _set_oil(self, raw: bytes) -> None:
        self.oil_raw, self.oil_name = raw, decode_name(raw[1:1 + NAME_BYTES])  # 0x48 = [48][16 B name, zero padded] (live 29.11.)

    # ---------------------------------------------------------- oil estimate
    @property
    def oil_capacity(self) -> int:
        return self.oil_total or OIL_CAPACITY

    @callback
    def oil_advance(self, _now=None) -> None:
        """Integrate spray seconds since the last call (current schedules, switch on, not paused). No BLE."""
        if self.oil_est is None:
            return
        now = self._clock().replace(tzinfo=None)
        t0, self._oil_ts = self._oil_ts, now
        if t0 is None or now <= t0:
            return
        if self._is_on is not False and self.paused is None:
            slots = [s for n in range(1, SLOTS + 1) if (s := self.slot_info(n))]
            self.oil_est = max(0.0, self.oil_est - OIL_ML_PER_SPRAY_S * spray_seconds(slots, t0, now, OIL_FALLBACK_CYCLE))
        self._store.async_delay_save(self._data, 5)
        self._notify_listeners()

    @callback
    def _set_fill(self, raw: bytes) -> None:
        """0x43 push. A new refill record (time or amount changed) restarts the model from the device values."""
        self.fill_raw, self.fill = raw, parse_fill(raw)
        _LOGGER.debug("%s: 0x43 raw=%s rest_raw=%s at %s", self.address, raw.hex(),
                      None if self.fill is None else self.fill["rest"], dt_util.utcnow().isoformat(timespec="seconds"))
        f, a = self.fill, self.fill_anchor
        if f is not None and (a is None or a["time"] != f["time"].isoformat() or a["amount"] != f["amount"]):
            self.fill_anchor = {"time": f["time"].isoformat(), "amount": f["amount"], "rest": f["rest"]}
            self.oil_est = min(f["rest"] / 10, float(self.oil_capacity))
            self._oil_ts = dt_util.as_local(f["time"]).replace(tzinfo=None)
            self.counter_anchor = None  # re-anchored on the next 0x4E value
        self._store.async_delay_save(self._data, 5)
        self._notify_listeners()

    @property
    def oil_level(self) -> tuple[float | None, str | None]:
        """(mL, source). Device spray counter since the refill; else device rest if it moved; else the model."""
        f, a = self.fill, self.fill_anchor
        if a and self.counter_anchor is not None and self.op_counter is not None:
            return max(0.0, min(a["amount"], float(self.oil_capacity)) - (self.op_counter - self.counter_anchor) * OIL_ML_PER_SPRAY_S), "zaehler"
        if f and a and f["rest"] != a["rest"] and 0 <= f["rest"] / 10 <= self.oil_capacity:
            return f["rest"] / 10, "geraet"  # shortcut: rest/10 is a hypothesis (0.1 mL), check against the first real decrease
        return (self.oil_est, "modell") if self.oil_est is not None else (None, None)

    @property
    def oil_per_day(self) -> float:
        """mL per day (mean of the next 7 days) at the current schedules, switch state ignored."""
        t0 = self._clock().replace(tzinfo=None)
        slots = [s for n in range(1, SLOTS + 1) if (s := self.slot_info(n))]
        return OIL_ML_PER_SPRAY_S * spray_seconds(slots, t0, t0 + timedelta(days=7), OIL_FALLBACK_CYCLE) / 7

    def _record(self, action: str, err: Exception | None = None) -> None:
        self.last_op = {
            "zeit": dt_util.now().isoformat(timespec="seconds"), "aktion": action,
            "ergebnis": "ok" if err is None else f"Fehler: {err}",
        }
        self._notify_listeners()

    async def async_background(self, action: str, fn) -> None:
        """Run a service operation after the service call returned; the result lands in last_op."""
        self.last_op = {"zeit": dt_util.now().isoformat(timespec="seconds"), "aktion": action, "ergebnis": "läuft"}
        self._notify_listeners()
        try:
            await fn()
        except HomeAssistantError as err:
            _LOGGER.warning("%s: %s failed: %s", self.address, action, err)
            self._record(action, err)
        except Exception as err:  # noqa: BLE001 - a background task must not die silently
            _LOGGER.exception("%s: %s crashed", self.address, action)
            self._record(action, err)
        else:
            self._record(action)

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
    @asynccontextmanager
    async def _session(self, name: str = "Vorgang", idle: float = IDLE_AFTER,
                       lock_wait: float = LOCK_WAIT, connect_budget: float = CONNECT_BUDGET):
        """Lock (own operation, `lock_wait` s) then link (`connect_budget` s); nothing runs late."""
        try:
            await asyncio.wait_for(self._lock.acquire(), lock_wait)
        except asyncio.TimeoutError as err:
            raise HomeAssistantError(f"Eigener Vorgang läuft noch ({self._busy or 'Verbindung trennen'})") from err
        try:
            self._busy = name
            self._cancel_idle()
            try:
                await asyncio.wait_for(self._ensure_connected(), connect_budget)
            except asyncio.TimeoutError as err:
                raise HomeAssistantError(
                    f"Verbindung fehlgeschlagen: Zeitüberschreitung nach {connect_budget:.0f} s") from err
        except BaseException:
            # drop a half-open link, free the lock
            try:
                if not self.keep:
                    await self._async_close()
            finally:
                self._busy = None
                self._lock.release()
            raise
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
                self._busy = None
                self._lock.release()

    async def _ensure_connected(self) -> None:
        if self._client is not None and self._client.is_connected and self._connected:
            return
        if self.keep:  # background loop owns the link: wait for it
            for _ in range(20):
                if self._connected:
                    return
                await asyncio.sleep(1)
            raise HomeAssistantError("Verbindung fehlgeschlagen: Dauerverbindung steht nicht")
        last: Exception | None = None
        advertised = True
        for delay in CONNECT_BACKOFF:
            await asyncio.sleep(delay)
            try:
                await self._async_open()
                return
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                last = err
                advertised = advertised and bluetooth.async_ble_device_from_address(
                    self.hass, self.address, connectable=True) is not None
                _LOGGER.warning("%s: connect attempt failed: %s", self.address, err)
                await self._async_close()
        hint = " (App vermutlich verbunden)" if advertised else ""
        raise HomeAssistantError(f"Verbindung fehlgeschlagen: {last}{hint}")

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
        self._fresh = set()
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
            async with self._session("Statusabfrage", idle=0):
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
        async with self._session("Einschalten"):
            await self._write(CMD_ON)
        self._is_on = True  # 0x59 corrects while the link is up
        self._notify_listeners()

    async def async_turn_off(self) -> None:
        async with self._session("Ausschalten"):
            await self._write(CMD_OFF)
        self._is_on = False
        self._notify_listeners()

    async def async_set_fan(self, on: bool) -> None:
        async with self._session("Lüfter"):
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

    def _gate(self) -> None:
        if not self.write_enabled:
            raise HomeAssistantError("Zeitplan-Schreiben ist gesperrt (Schalter 'Zeitplan-Schreiben freigeben')")

    async def async_write_slot(self, n: int, gate: bool = True, **ch) -> None:
        await self.async_write_slots({n: ch}, gate=gate)

    async def async_write_slots(self, changes, gate: bool = True, action: str = "Zeitplan schreiben") -> None:
        """Bulk RMW in ONE session with ONE confirming re-connect.

        `changes` = {slot: fields} or a callable(self) -> {slot: fields} evaluated inside the
        session after the pushes arrived. All frames are built before the first one is sent;
        the cache changes only through the device's own pushes.
        """
        if gate:
            self._gate()
        try:
            async with self._session(action):
                need = set(range(1, SLOTS + 1)) if callable(changes) else set(changes)
                if not need <= self._fresh:
                    await self._await_quiet()
                ch = changes(self) if callable(changes) else changes
                if callable(changes):
                    await self._store.async_save(self._data())  # merker first (pause)
                if not ch:
                    return
                frames, bases = {}, {}
                for n, c in ch.items():
                    bases[n] = self.slots.get(n)
                    if n not in self._fresh or bases[n] is None:
                        raise HomeAssistantError(f"Zeitplan {n} wurde nicht gelesen, Schreiben abgebrochen")
                    try:
                        frames[n] = build_write(bases[n], bool(self.fan), **c)
                    except ValueError as err:
                        raise HomeAssistantError(str(err)) from err
                for i, (n, f) in enumerate(frames.items()):
                    _LOGGER.info("%s: write slot %d %s", self.address, n, sorted(ch[n]))
                    await self._write(f)
                    if i < len(frames) - 1:
                        await asyncio.sleep(0.3)
                expected = {n: local_copy(bases[n], f) for n, f in frames.items()}
                bad = await self._confirm(set(expected))
                bad |= {n for n in expected if n not in bad and self.slots[n][5:] != expected[n][5:]}
                for n in sorted(bad):
                    _LOGGER.warning("%s: slot %d: write not confirmed, device reports %s", self.address, n, self._slot_text(n))
                if bad:
                    raise HomeAssistantError("Zeitplan %s: Schreiben vom Diffusor nicht bestätigt"
                                             % ", ".join(map(str, sorted(bad))))
                self._store.async_delay_save(self._data, 5)
        except HomeAssistantError as err:
            self._record(action, err)
            raise
        else:
            self._record(action)
        finally:
            self._notify_listeners()  # entities fall back to the cached value on failure

    async def _confirm(self, keys: set[int]) -> set[int]:
        """No read command exists: re-connect once so the device pushes again; returns keys that never came.

        The pushes themselves update the cache (_on_notify); the caller compares.
        """
        await asyncio.sleep(1.0)  # let the device store the frames
        self._fresh -= keys
        await self._async_close()
        if not self.keep:  # keep=True: the run loop reconnects by itself
            try:
                await self._async_open()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s: re-connect for confirmation failed: %s", self.address, err)
                await self._async_close()
                return set(keys)
        loop = asyncio.get_running_loop()
        end = loop.time() + CONFIRM_WAIT + (RECONNECT_DELAY + 5 if self.keep else 0)
        while not keys <= self._fresh and loop.time() < end:
            await asyncio.sleep(0.25)
        return keys - self._fresh

    def _text_of(self, raw: bytes) -> str:
        s = parse_slot(raw)
        return "-" if s is None else f"{range_text(s)} {days_to_text(s['days'])} aktiv={s['active']}"

    async def async_set_allday(self, n: int, on: bool) -> None:
        """'ganztägig' = start = end (app convention, any time); on keeps the current start, off restores the last range."""
        if on:
            cur = self.slot_info(n)
            start = cur["start"] if cur else (0, 0)
            await self.async_write_slot(n, start=start, end=start)
        else:
            s, e = self.last_range.get(n, DEFAULT_RANGE)
            await self.async_write_slot(n, start=s, end=e)

    async def async_delete_slot(self, n: int) -> None:
        await self.async_write_slots({n: {"delete": True}}, action=f"Zeitplan {n} löschen")

    async def async_create_slot(self, n: int) -> None:
        """Only for free slots; own times like slot 1 (if occupied), else 10/60 s."""
        if (s := self.slot_info(n)) and s["occupied"]:
            raise HomeAssistantError(f"Zeitplan {n} ist bereits belegt")
        s1 = self.slot_info(1)
        on_off = (s1["on"], s1["off"]) if s1 and s1["occupied"] and "on" in s1 else (10, 60)
        await self.async_write_slots({n: {"create": on_off}}, action=f"Zeitplan {n} anlegen")

    # ---------------------------------------------------- device name / oil
    async def _write_text(self, key: int, head: int, text: str, get, action: str) -> None:
        """Name frame symmetric to the push: [head][16 B UTF-8, zero padded] (no header bytes; live 29.11.).

        Success = new push shows the text OR the device acked with head|0x80 (0xA2 / 0xA8).
        """
        self._gate()
        try:
            async with self._session(action):
                want = decode_name(encode_name(text, NAME_BYTES))
                self._acks.discard(head | 0x80)
                await self._write(bytes([head]) + encode_name(text, NAME_BYTES))
                await self._confirm({key})
                if get() != want:
                    if (head | 0x80) not in self._acks:
                        raise HomeAssistantError(f"{action}: Schreiben vom Diffusor nicht bestätigt")
                    # acked but no fresh push: take the written value into the cache
                    (self._set_name if key == 0x42 else self._set_oil)(bytes([key]) + encode_name(text, NAME_BYTES))
                    self._touch()
        except HomeAssistantError as err:
            self._record(action, err)
            raise
        else:
            self._record(action)

    async def async_set_device_name(self, text: str) -> None:
        await self._write_text(0x42, 0x22, text, lambda: self.device_name, "Gerätename schreiben")

    async def async_set_oil_name(self, text: str) -> None:
        await self._write_text(0x48, 0x28, text, lambda: self.oil_name, "Duftöl schreiben")

    async def async_pause_schedules(self) -> None:
        """Switch all active slots off, remembering them by content (not by index); one session."""
        self._gate()
        if self.paused is not None:
            # already paused: only act if cached slots of the remembered contents are active again
            left = list(self.paused)
            todo = [n for n in range(1, SLOTS + 1) if (s := self.slot_info(n)) and s["active"]
                    and content_key(s) in left and not left.remove(content_key(s))]
            if not todo:
                return

        def plan(d: "AirversaDiffuser") -> dict:
            act = [(n, s) for n in range(1, SLOTS + 1) if (s := d.slot_info(n)) and s["active"]]
            if d.paused is None:
                d.paused = [content_key(s) for _, s in act]
            else:  # retry after a failed run: only slots that belong to the remembered pause
                left = list(d.paused)
                act = [(n, s) for n, s in act if content_key(s) in left and not left.remove(content_key(s))]
            return {n: {"active": False} for n, _ in act}

        await self.async_write_slots(plan, action="Zeitpläne pausieren")

    async def async_resume_schedules(self) -> None:
        """Switch the remembered slots on again, matched by content; index shifts do not matter."""
        self._gate()
        if self.paused is None:
            return

        def plan(d: "AirversaDiffuser") -> dict:
            out, used = {}, set()
            for key in d.paused:
                hit = next((n for n in range(1, SLOTS + 1) if n not in used
                            and (s := d.slot_info(n)) and content_key(s) == key), None)
                if hit is None:
                    _LOGGER.warning("%s: schedule %r no longer exists, not restored", d.address, key)
                    continue
                used.add(hit)
                if not d.slot_info(hit)["active"]:
                    out[hit] = {"active": True}
            return out

        await self.async_write_slots(plan, action="Zeitpläne fortsetzen")
        # only a fully confirmed run forgets the merker; on failure the next resume repeats it (idempotent)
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
            self.oil_advance()  # book the time up to now with the OLD state before the push changes it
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
        elif head == 0x42 and len(payload) > 1:
            self._set_name(payload)
            self._fresh.add(0x42)
            self._touch()
            self._notify_listeners()
        elif head == 0x48 and len(payload) > 1:
            self._set_oil(payload)
            self._fresh.add(0x48)
            self._touch()
            self._notify_listeners()
        elif head == 0x4B and len(payload) >= 6:
            # UNCONFIRMED reading: 4b 00 01 90 01 90 -> bytes 2-3 = oil total, 4-5 = oil rest (u16 BE; unit unknown)
            self.oil_total = int.from_bytes(payload[2:4], "big")
            self.oil_rest = int.from_bytes(payload[4:6], "big")
            self._touch()
            self._notify_listeners()
        elif head == 0x4E and len(payload) >= 5:
            # 4e 00 00 01 e1 -> u32 481 = cumulative spray seconds
            self.op_counter = int.from_bytes(payload[1:5], "big")
            if self.fill_anchor and (self.counter_anchor is None or self.op_counter < self.counter_anchor):
                if self.counter_anchor is not None:
                    _LOGGER.warning("%s: counter reset (%d < anchor %d), re-anchoring", self.address, self.op_counter, self.counter_anchor)
                self.counter_anchor = self.op_counter
            _LOGGER.debug("%s: 0x4E counter=%d (u16=%d raw=%s) at %s", self.address, self.op_counter,
                          int.from_bytes(payload[3:5], "big"), payload.hex(), dt_util.utcnow().isoformat(timespec="seconds"))
            self._store.async_delay_save(self._data, 5)
            self._notify_listeners()
        elif head == 0x43:
            self._set_fill(payload)
        elif head == 0x50:
            _LOGGER.info("%s: push 0x%02X %s (not evaluated)", self.address, head, payload.hex())
        elif head in (0xA2, 0xA8):  # device ack of a name write (CMD|0x80, protocol doc)
            self._acks.add(head)
        elif head == 0x4A and len(payload) >= 14 and 1 <= payload[5] <= SLOTS:
            self.slots[payload[5]] = payload
            self._fresh.add(payload[5])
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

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

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import (
    CHAR_UUID,
    CMD_OFF,
    CMD_ON,
    DEVICE_WAIT_TIMEOUT,
    HANDSHAKE,
    HANDSHAKE_SETTLE,
    KEEPALIVE,
    KEEPALIVE_SETTLE,
    RECONNECT_DELAY,
)

_LOGGER = logging.getLogger(__name__)


class AirversaDiffuser:
    """Maintains one always-on BLE connection to a single diffuser."""

    def __init__(
        self, hass: HomeAssistant, address: str, keepalive: float, enabled: bool = True
    ) -> None:
        """Initialise the connection manager."""
        self.hass = hass
        self.address = address.upper()
        self.keepalive = keepalive
        self.enabled = enabled  # BLE link wanted (persisted in entry options)

        self._client: BleakClientWithServiceCache | None = None
        self._run_task: asyncio.Task | None = None
        self._stop = asyncio.Event()

        self._connected = False
        self._is_on: bool | None = None  # last ACK-confirmed state
        self._desired: bool | None = None  # last requested state (queued)

        self._listeners: set[CALLBACK_TYPE] = set()
        self.custom: bool | None = None
        self.reply: bool | None = None
        self.fan: bool | None = None  # from 4A byte3 bit1
        self.slot: bytes | None = None  # last 4A push of slot 1 (read-modify-write base)

    # ------------------------------------------------------------------ state
    @property
    def connected(self) -> bool:
        """Return True while a live BLE link is held."""
        return self._connected

    @property
    def is_on(self) -> bool | None:
        """Return the last ACK-confirmed on/off state (None if unknown)."""
        return self._is_on

    @callback
    def add_listener(self, update_callback: CALLBACK_TYPE) -> Callable[[], None]:
        """Register an entity callback fired when state changes."""
        self._listeners.add(update_callback)

        def _remove() -> None:
            self._listeners.discard(update_callback)

        return _remove

    @callback
    def _notify_listeners(self) -> None:
        for update_callback in list(self._listeners):
            update_callback()

    # ------------------------------------------------------------- lifecycle
    async def async_start(self) -> None:
        """Start the background connection task."""
        self._stop.clear()
        if not self.enabled:
            return
        self._run_task = self.hass.async_create_background_task(
            self._run(), name=f"airversa_diffuser[{self.address}]"
        )

    async def async_set_enabled(self, enabled: bool) -> None:
        """Release the single BLE client slot (False) or reconnect (True)."""
        if enabled == self.enabled:
            return
        self.enabled = enabled
        if enabled:
            await self.async_start()
        else:
            await self.async_stop()

    async def async_stop(self) -> None:
        """Stop the background task and tear down any live connection."""
        self._stop.set()
        if self._run_task:
            self._run_task.cancel()
            try:
                await self._run_task
            except asyncio.CancelledError:
                pass
            self._run_task = None
        await self._async_disconnect()

    async def _async_disconnect(self) -> None:
        client = self._client
        self._client = None
        self._connected = False
        if client is not None:
            try:
                await client.disconnect()
            except BleakError as err:
                _LOGGER.debug("%s: error during disconnect: %s", self.address, err)
        self._notify_listeners()

    # -------------------------------------------------------------- commands
    async def async_turn_on(self) -> None:
        """Request the diffuser turn on."""
        await self._async_send(CMD_ON, desired=True)

    async def async_turn_off(self) -> None:
        """Request the diffuser turn off."""
        await self._async_send(CMD_OFF, desired=False)

    async def _async_send(self, command: bytes, desired: bool) -> None:
        self._desired = desired
        client = self._client
        if client is None or not client.is_connected:
            _LOGGER.debug(
                "%s: queued %s (not connected yet)",
                self.address,
                "ON" if desired else "OFF",
            )
            return
        try:
            await client.write_gatt_char(CHAR_UUID, command, response=False)
            _LOGGER.debug("%s: sent %s", self.address, "ON" if desired else "OFF")
        except BleakError as err:
            _LOGGER.warning(
                "%s: failed to send %s: %s",
                self.address,
                "ON" if desired else "OFF",
                err,
            )

    # ----------------------------------------------------------- ble notify
    @callback
    def _on_notify(self, _char, data: bytearray) -> None:
        payload = bytes(data)
        if not payload:
            return
        head = payload[0]
        # 0x8F = login reply: log only its length, never the raw bytes.
        if head == 0x8F:
            # shortcut: byte13/14 offsets inferred from protocol doc (hex pos 26-28 / byte 14), verify live.
            b13 = payload[13] if len(payload) > 13 else None
            b14 = payload[14] if len(payload) > 14 else None
            self.custom = None if b13 is None else bool(b13 & 4)
            self.reply = None if b14 is None else bool(b14 & 0x80)
            _LOGGER.debug(
                "%s: RX login reply len=%d error=%s b13=%s b14=%s custom=%s reply=%s",
                self.address, len(payload), b"ERROR" in payload,
                None if b13 is None else f"{b13:02x}",
                None if b14 is None else f"{b14:02x}", self.custom, self.reply,
            )
        else:
            _LOGGER.debug("%s: RX %s", self.address, payload.hex())
        # ACK frames (head CMD|0x80) carry no state; app only checks the head byte.
        if head == 0x4D and len(payload) > 1 and self._is_on is None:
            # 0x4D push: byte1 bit0 = enable (protocol doc section 5).
            self._is_on = bool(payload[1] & 1)
            self._notify_listeners()
        elif head == 0x59 and len(payload) > 2:
            # 59 is the only push that tracks real runs (4D/4A come once at connect):
            # byte2 low3 = program source, 0 = idle/off; measured 28.11. (09=spray, 01=pause).
            running = (payload[2] & 7) != 0
            if running != self._is_on:
                self._is_on = running
                self._notify_listeners()
        elif head == 0x4A and len(payload) >= 14 and payload[5] == 1:
            self.slot = payload
            self.fan = bool(payload[3] & 2)
            self._notify_listeners()
        # With login flag reply the device expects CMD|0x80 per push (4A: + aroma + slot).
        if self.reply and head < 0x80 and head != 0x8F:
            ack = bytes([head | 0x80])
            if head == 0x4A and len(payload) > 5:
                ack += bytes([payload[1], payload[5]])
            self.hass.async_create_task(self._async_write(ack))

    async def _async_write(self, data: bytes) -> None:
        client = self._client
        if client is None or not client.is_connected:
            return
        try:
            await client.write_gatt_char(CHAR_UUID, data, response=False)
        except BleakError as err:
            _LOGGER.debug("%s: write failed: %s", self.address, err)

    async def async_set_fan(self, on: bool) -> None:
        """Fan on/off (fixed variants from the app, aroma 1)."""
        await self._async_write(bytes.fromhex("2a01020" + ("3" if on else "1")))
        self.fan = on  # no push follows (only aa01 ack); next 4A at connect corrects
        self._notify_listeners()

    @property
    def times(self) -> tuple[int, int] | None:
        """(spray s, pause s) from slot 1, only if the device reports custom."""
        if not self.custom or self.slot is None or len(self.slot) < 18:
            return None
        return (
            int.from_bytes(self.slot[14:16], "big"),
            int.from_bytes(self.slot[16:18], "big"),
        )

    async def async_set_times(self, spray: int | None = None, pause: int | None = None) -> None:
        """Read-modify-write slot 1: only bytes 14-17 change."""
        cur = self.times
        if cur is None or not self.connected:
            raise HomeAssistantError("slot 1 not read yet or device has no custom times")
        spray = cur[0] if spray is None else spray
        pause = cur[1] if pause is None else pause
        f = bytearray(self.slot)
        f[0] = 0x2A
        f[3] = (2 if self.fan else 0) | 1  # write layout, differs from push byte3
        f[4] = 0x00
        f[14:16] = spray.to_bytes(2, "big")
        f[16:18] = pause.to_bytes(2, "big")
        await self._async_write(bytes(f[:18]))
        self.slot = bytes(f)  # no 4A push follows the write; keep local copy current
        self._notify_listeners()

    async def _async_time_sync(self) -> None:
        n = dt_util.now()
        await self._async_write(
            bytes([0x21, n.isoweekday() % 7, n.year % 100, n.month, n.day, n.hour, n.minute, n.second])
        )

    @callback
    def _on_disconnect(self, _client) -> None:
        _LOGGER.debug("%s: link dropped", self.address)
        self._connected = False
        self._notify_listeners()

    # ------------------------------------------------------------- main loop
    async def _run(self) -> None:
        """Connect, hold, keepalive, and reconnect for the entry's lifetime."""
        while not self._stop.is_set():
            device = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if device is None:
                _LOGGER.debug(
                    "%s: not currently advertising; waiting for it to appear",
                    self.address,
                )
                await self._async_wait_for_device()
                continue

            try:
                await self._async_connect_and_maintain(device)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep the loop alive
                _LOGGER.debug("%s: connection error: %s", self.address, err)
            finally:
                await self._async_disconnect()

            if not self._stop.is_set():
                await asyncio.sleep(RECONNECT_DELAY)

    async def _async_wait_for_device(self) -> None:
        """Block until the device is seen by any adapter/proxy, or timeout."""
        found = asyncio.Event()

        @callback
        def _on_advert(
            _service_info: bluetooth.BluetoothServiceInfoBleak,
            _change: bluetooth.BluetoothChange,
        ) -> None:
            found.set()

        cancel = bluetooth.async_register_callback(
            self.hass,
            _on_advert,
            bluetooth.BluetoothCallbackMatcher(
                address=self.address, connectable=True
            ),
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
        try:
            await asyncio.wait_for(found.wait(), timeout=DEVICE_WAIT_TIMEOUT)
        except asyncio.TimeoutError:
            pass
        finally:
            cancel()

    async def _async_connect_and_maintain(self, device: BLEDevice) -> None:
        """Open the connection, handshake, then loop sending keepalives."""
        _LOGGER.debug("%s: connecting", self.address)
        client = await establish_connection(
            BleakClientWithServiceCache,
            device,
            self.address,
            disconnected_callback=self._on_disconnect,
        )
        self._client = client
        self.slot = None
        self.reply = None
        self._is_on = None
        try:
            await client.start_notify(CHAR_UUID, self._on_notify)
            await asyncio.sleep(HANDSHAKE_SETTLE)
            await client.write_gatt_char(CHAR_UUID, HANDSHAKE, response=False)
            await asyncio.sleep(KEEPALIVE_SETTLE)
            await client.write_gatt_char(CHAR_UUID, KEEPALIVE, response=False)

            await self._async_time_sync()
            self._connected = True
            self._notify_listeners()
            _LOGGER.info("%s: connected + handshaked", self.address)

            # Re-apply the last requested state across reconnects.
            if self._desired is not None:
                await asyncio.sleep(HANDSHAKE_SETTLE)
                await client.write_gatt_char(
                    CHAR_UUID,
                    CMD_ON if self._desired else CMD_OFF,
                    response=False,
                )

            while client.is_connected and not self._stop.is_set():
                await asyncio.sleep(self.keepalive)
                try:
                    await client.write_gatt_char(
                        CHAR_UUID, KEEPALIVE, response=False
                    )
                except BleakError as err:
                    _LOGGER.debug(
                        "%s: keepalive failed (%s); reconnecting",
                        self.address,
                        err,
                    )
                    break
        finally:
            try:
                await client.stop_notify(CHAR_UUID)
            except Exception as err:  # noqa: BLE001 - best-effort cleanup
                _LOGGER.debug("%s: stop_notify failed: %s", self.address, err)

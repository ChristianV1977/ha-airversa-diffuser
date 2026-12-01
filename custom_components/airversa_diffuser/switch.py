"""Switch platform for the Airversa Scenta Diffuser integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from homeassistant.const import EntityCategory

from .const import CONF_KEEP, CONF_SCHEDULE_WRITE, DOMAIN, SLOTS
from .diffuser import AirversaDiffuser
from .entity import AirversaSlotEntity
from .protocol import is_allday


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the diffuser switch from a config entry."""
    diffuser: AirversaDiffuser = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [AirversaDiffuserSwitch(diffuser, entry), AirversaFanSwitch(diffuser, entry), AirversaBluetoothSwitch(diffuser, entry), AirversaWriteGateSwitch(diffuser, entry)]
        + [AirversaSlotSwitch(diffuser, n, k) for n in range(1, SLOTS + 1) for k in ('active', 'fan')]
        + [AirversaAlldaySwitch(diffuser, n) for n in range(1, SLOTS + 1)]
    )


class AirversaDiffuserSwitch(SwitchEntity):
    """A switch representing one Airversa Scenta diffuser."""

    _attr_has_entity_name = True
    _attr_name = None  # use the device name
    _attr_icon = "mdi:scent"

    def __init__(self, diffuser: AirversaDiffuser, entry: ConfigEntry) -> None:
        """Initialise the switch entity."""
        self._diffuser = diffuser
        self._attr_unique_id = diffuser.address
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, diffuser.address)},
            identifiers={(DOMAIN, diffuser.address)},
            name=entry.title,
            manufacturer="Airversa",
            model="Scenta SP3M",
        )

    @property
    def available(self) -> bool:
        """Available while cached data is younger than 2 h."""
        return self._diffuser.fresh

    @property
    def is_on(self) -> bool | None:
        """Return the last ACK-confirmed state."""
        return self._diffuser.is_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the diffuser on."""
        await self._diffuser.async_turn_on()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the diffuser off."""
        await self._diffuser.async_turn_off()
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Subscribe to connection-state updates."""
        self.async_on_remove(
            self._diffuser.add_listener(self._handle_update)
        )

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()


class AirversaFanSwitch(AirversaDiffuserSwitch):
    """Fan switch (4A byte3 bit1)."""

    _attr_name = "Lüfter"
    _attr_icon = "mdi:fan"

    def __init__(self, diffuser: AirversaDiffuser, entry: ConfigEntry) -> None:
        super().__init__(diffuser, entry)
        self._attr_unique_id = f"{diffuser.address}_fan"

    @property
    def is_on(self) -> bool | None:
        return self._diffuser.fan

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._diffuser.async_set_fan(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._diffuser.async_set_fan(False)


class AirversaBluetoothSwitch(AirversaDiffuserSwitch):
    """'Verbindung halten': on = permanent link, off = on demand (default)."""

    _attr_name = "Verbindung halten"  # entity_id stays (unique_id *_bluetooth)
    _attr_icon = "mdi:bluetooth"

    def __init__(self, diffuser: AirversaDiffuser, entry: ConfigEntry) -> None:
        super().__init__(diffuser, entry)
        self._entry = entry
        self._attr_unique_id = f"{diffuser.address}_bluetooth"

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool:
        return self._diffuser.keep

    async def _set(self, on: bool) -> None:
        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, CONF_KEEP: on}
        )
        await self._diffuser.async_set_keep(on)
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class AirversaWriteGateSwitch(AirversaBluetoothSwitch):
    """Gate: schedule slots may only be written while this is on."""

    _attr_name = "Zeitplan-Schreiben freigeben"
    _attr_icon = "mdi:lock-open-outline"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, diffuser: AirversaDiffuser, entry: ConfigEntry) -> None:
        super().__init__(diffuser, entry)
        self._attr_unique_id = f"{diffuser.address}_schedule_write"

    @property
    def is_on(self) -> bool:
        return self._diffuser.write_enabled

    async def _set(self, on: bool) -> None:
        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, CONF_SCHEDULE_WRITE: on}
        )
        self._diffuser.write_enabled = on
        self.async_write_ha_state()


class AirversaSlotSwitch(AirversaSlotEntity, SwitchEntity):
    """Zeitplan N aktiv / Lüfter."""

    def __init__(self, d: AirversaDiffuser, n: int, key: str) -> None:
        super().__init__(d, n, key, "aktiv" if key == "active" else "Lüfter")
        self._key = key
        self._attr_icon = "mdi:calendar-check" if key == "active" else "mdi:fan-clock"

    @property
    def is_on(self) -> bool | None:
        i = self.info
        return None if i is None else i[self._key]

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._d.async_write_slot(self._n, **{self._key: True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._d.async_write_slot(self._n, **{self._key: False})


class AirversaAlldaySwitch(AirversaSlotEntity, SwitchEntity):
    """Zeitplan N ganztägig (start = end, any time, as the app does it)."""

    _attr_icon = "mdi:calendar-today"

    def __init__(self, d: AirversaDiffuser, n: int) -> None:
        super().__init__(d, n, "allday", "ganztägig")

    @property
    def is_on(self) -> bool | None:
        i = self.info
        return None if i is None else is_allday(i)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._d.async_set_allday(self._n, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._d.async_set_allday(self._n, False)

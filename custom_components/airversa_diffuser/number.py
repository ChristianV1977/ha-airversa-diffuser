"""Number platform: spray duration / pause (slot 1, custom devices only)."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .diffuser import AirversaDiffuser
from .entity import AirversaSlotEntity
from .const import SLOTS


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    d: AirversaDiffuser = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [AirversaTime(d, entry, "Sprühdauer", 0), AirversaTime(d, entry, "Pause", 1)]
        + [AirversaSlotNumber(d, k, key) for k in range(1, SLOTS + 1) for key in ('on', 'off')]
    )


class AirversaTime(NumberEntity):
    """Spray duration (idx 0) or pause (idx 1) in seconds."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_native_min_value = 1
    _attr_native_max_value = 3600
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, d: AirversaDiffuser, entry: ConfigEntry, name: str, idx: int) -> None:
        self._d = d
        self._idx = idx
        self._attr_name = name
        self._attr_unique_id = f"{d.address}_{'spray' if idx == 0 else 'pause'}"
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, d.address)},
            identifiers={(DOMAIN, d.address)},
        )

    @property
    def available(self) -> bool:
        # locked until slot 1 was read (read-modify-write base)
        return self._d.fresh and self._d.times is not None

    @property
    def native_value(self) -> float | None:
        t = self._d.times
        return None if t is None else t[self._idx]

    async def async_set_native_value(self, value: float) -> None:
        v = int(value)
        await self._d.async_set_times(**({"spray": v} if self._idx == 0 else {"pause": v}))

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._d.add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()


class AirversaSlotNumber(AirversaSlotEntity, NumberEntity):
    """Zeitplan N Sprühen / Pause in seconds."""

    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_native_min_value = 1
    _attr_native_max_value = 3600
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, d: AirversaDiffuser, n: int, key: str) -> None:
        super().__init__(d, n, key, "Sprühen" if key == "on" else "Pause")
        self._key = key

    @property
    def available(self) -> bool:
        i = self.info
        return self._d.fresh and i is not None and i["occupied"] and "on" in i

    @property
    def native_value(self) -> float | None:
        i = self.info
        return None if i is None else i.get(self._key)

    async def async_set_native_value(self, value: float) -> None:
        await self._d.async_write_slot(self._n, **{self._key: int(value)})

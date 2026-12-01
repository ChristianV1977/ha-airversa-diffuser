"""Time platform: schedule start / end."""

from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SLOTS
from .diffuser import AirversaDiffuser
from .entity import AirversaSlotEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    d = hass.data[DOMAIN][entry.entry_id]
    add([AirversaSlotTime(d, n, k) for n in range(1, SLOTS + 1) for k in ("start", "end")])


class AirversaSlotTime(AirversaSlotEntity, TimeEntity):
    _attr_icon = "mdi:clock-outline"

    def __init__(self, d: AirversaDiffuser, n: int, key: str) -> None:
        super().__init__(d, n, key, "Start" if key == "start" else "Ende")
        self._key = key

    @property
    def native_value(self) -> time | None:
        i = self.info
        if i is None:
            return None
        h, m = i[self._key]
        return time(h, m) if h < 24 and m < 60 else None

    async def async_set_value(self, value: time) -> None:
        await self._d.async_write_slot(self._n, **{self._key: (value.hour, value.minute)})

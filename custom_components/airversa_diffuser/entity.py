"""Shared base entity."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .diffuser import AirversaDiffuser
from .protocol import parse_slot


class AirversaEntity(Entity):
    _attr_has_entity_name = True

    def __init__(self, d: AirversaDiffuser, suffix: str) -> None:
        self._d = d
        self._attr_unique_id = f"{d.address}_{suffix}"
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, d.address)},
            identifiers={(DOMAIN, d.address)},
        )

    @property
    def available(self) -> bool:
        return self._d.fresh

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._d.add_listener(self._update))

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()


class AirversaSlotEntity(AirversaEntity):
    """Entity bound to schedule slot n (1..5)."""

    def __init__(self, d: AirversaDiffuser, n: int, key: str, name: str) -> None:
        super().__init__(d, f"slot{n}_{key}")
        self._n = n
        self._attr_name = f"Zeitplan {n} {name}"

    @property
    def info(self) -> dict | None:
        raw = self._d.slots.get(self._n)
        return None if raw is None else parse_slot(raw)

    @property
    def available(self) -> bool:
        i = self.info
        return self._d.fresh and i is not None and i["occupied"]  # free slots: unavailable

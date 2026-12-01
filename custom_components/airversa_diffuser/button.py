"""Button platform: check the device status right now."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import AirversaEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    add([AirversaCheckNow(hass.data[DOMAIN][entry.entry_id])])


class AirversaCheckNow(AirversaEntity, ButtonEntity):
    _attr_name = "Jetzt prüfen"
    _attr_icon = "mdi:refresh"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, d) -> None:
        super().__init__(d, "check_now")

    @property
    def available(self) -> bool:
        return True

    async def async_press(self) -> None:
        await self._d.async_status_check(raise_err=True)  # uses the session lock

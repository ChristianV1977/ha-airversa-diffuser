"""Select platform: fragrance oil name stored in the device."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, OIL_CUSTOM, OILS
from .entity import AirversaEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    add([AirversaOilSelect(hass.data[DOMAIN][entry.entry_id])])


class AirversaOilSelect(AirversaEntity, SelectEntity):
    _attr_name = "Duftöl"
    _attr_icon = "mdi:flask"

    def __init__(self, d) -> None:
        super().__init__(d, "oil")

    @property
    def available(self) -> bool:
        return self._d.fresh and self._d.oil_name is not None

    @property
    def options(self) -> list[str]:
        cur = self._d.oil_name
        extra = [cur] if cur and cur not in OILS else []  # stored name not in the list
        return [*OILS, *extra, OIL_CUSTOM]

    @property
    def current_option(self) -> str | None:
        return self._d.oil_name or None

    async def async_select_option(self, option: str) -> None:
        if option == OIL_CUSTOM:
            option = self._d.oil_custom
            if not option:
                raise HomeAssistantError("Erst 'Duftöl eigener Name' setzen")
        await self._d.async_set_oil_name(option)

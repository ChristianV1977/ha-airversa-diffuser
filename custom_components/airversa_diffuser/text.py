"""Text platform: schedule weekdays ("täglich" or e.g. "Mo Mi Fr")."""

from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, NAME_BYTES, SLOTS
from .entity import AirversaEntity, AirversaSlotEntity
from .protocol import days_to_text, text_to_days


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    d = hass.data[DOMAIN][entry.entry_id]
    add([AirversaSlotDays(d, n) for n in range(1, SLOTS + 1)] + [AirversaDeviceName(d), AirversaOilCustom(d)])


class AirversaSlotDays(AirversaSlotEntity, TextEntity):
    _attr_icon = "mdi:calendar-week"
    _attr_native_max = 30

    def __init__(self, d, n: int) -> None:
        super().__init__(d, n, "days", "Wochentage")

    @property
    def native_value(self) -> str | None:
        i = self.info
        return None if i is None else days_to_text(i["days"])

    async def async_set_value(self, value: str) -> None:
        try:
            mask = text_to_days(value)
        except ValueError as err:
            raise HomeAssistantError(f"Ungueltige Wochentage: {err}") from err
        await self._d.async_write_slot(self._n, days=mask)


class AirversaDeviceName(AirversaEntity, TextEntity):
    _attr_name = "Gerätename"
    _attr_icon = "mdi:tag-text"
    _attr_native_max = NAME_BYTES  # chars; bytes are cut at the character boundary on write

    def __init__(self, d) -> None:
        super().__init__(d, "device_name")

    @property
    def available(self) -> bool:
        return self._d.fresh and self._d.device_name is not None

    @property
    def native_value(self) -> str | None:
        return self._d.device_name

    async def async_set_value(self, value: str) -> None:
        await self._d.async_set_device_name(value)


class AirversaOilCustom(AirversaEntity, TextEntity):
    """Own oil name: setting it writes it to the device and remembers it for the select option."""

    _attr_name = "Duftöl eigener Name"
    _attr_icon = "mdi:flask-outline"
    _attr_native_max = NAME_BYTES

    def __init__(self, d) -> None:
        super().__init__(d, "oil_custom")

    @property
    def native_value(self) -> str:
        return self._d.oil_custom

    async def async_set_value(self, value: str) -> None:
        self._d.oil_custom = value
        await self._d.async_set_oil_name(value)

"""Button platform: check the device status right now."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SLOTS
from .entity import AirversaEntity, AirversaSlotEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    d = hass.data[DOMAIN][entry.entry_id]
    add([AirversaCheckNow(d)] + [AirversaSlotButton(d, n, k) for n in range(1, SLOTS + 1) for k in ("delete", "create")])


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


class AirversaSlotButton(AirversaSlotEntity, ButtonEntity):
    """Zeitplan N löschen (only occupied) / anlegen (only free)."""

    def __init__(self, d, n: int, kind: str) -> None:
        super().__init__(d, n, kind, "löschen" if kind == "delete" else "anlegen")
        self._kind = kind
        self._attr_icon = "mdi:calendar-remove" if kind == "delete" else "mdi:calendar-plus"

    @property
    def available(self) -> bool:
        i = self.info
        if self._kind == "delete":
            return super().available
        return self._d.fresh and i is not None and not i["occupied"]

    async def async_press(self) -> None:
        if self._kind == "delete":
            await self._d.async_delete_slot(self._n)
        else:
            await self._d.async_create_slot(self._n)

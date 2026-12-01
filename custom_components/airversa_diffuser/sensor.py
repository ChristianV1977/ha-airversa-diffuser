"""Sensors: last successful status response, schedule overview."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SLOTS
from .entity import AirversaEntity
from .protocol import days_to_text, range_text, slot_summary


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    d = hass.data[DOMAIN][entry.entry_id]
    add([AirversaLastUpdate(d), AirversaSchedules(d), AirversaOil(d, "total", "Öl gesamt"), AirversaOil(d, "rest", "Öl Rest")])


class AirversaLastUpdate(AirversaEntity, SensorEntity):
    _attr_name = "Letztes Update"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, d) -> None:
        super().__init__(d, "last_update")

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self):
        return self._d.last_contact


class AirversaSchedules(AirversaEntity, SensorEntity):
    """State = number of active slots; attributes = all 5 slots as read."""

    _attr_name = "Zeitpläne"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, d) -> None:
        super().__init__(d, "schedules")

    @property
    def native_value(self) -> int:
        return sum(1 for n in range(1, SLOTS + 1) if (s := self._d.slot_info(n)) and s["active"])

    @property
    def extra_state_attributes(self) -> dict:
        out = {"pausiert": self._d.paused, "letzter_vorgang": self._d.last_op}
        for n in range(1, SLOTS + 1):
            s = self._d.slot_info(n)
            if s is None:
                out[f"zeitplan_{n}"] = "nicht gelesen"
                continue
            out[f"zeitplan_{n}"] = {
                "belegt": s["occupied"], "aktiv": s["active"], "luefter": s["fan"],
                "kurz": slot_summary(s), "zeitraum": range_text(s),
                "start": "%02d:%02d" % s["start"], "ende": "%02d:%02d" % s["end"],
                "tage": days_to_text(s["days"]), "work_mode": s["work_mode"],
                "spruehen_s": s.get("on"), "pause_s": s.get("off"),
                "roh": self._d.slots[n].hex(),
            }
        return out


class AirversaOil(AirversaEntity, SensorEntity):
    """Raw 0x4B values. UNCONFIRMED: bytes 2-3 = total, 4-5 = rest; no unit invented."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, d, key: str, name: str) -> None:
        super().__init__(d, f"oil_{key}")
        self._key, self._attr_name = key, name

    @property
    def available(self) -> bool:
        return self._d.fresh and getattr(self._d, f"oil_{self._key}") is not None

    @property
    def native_value(self):
        return getattr(self._d, f"oil_{self._key}")

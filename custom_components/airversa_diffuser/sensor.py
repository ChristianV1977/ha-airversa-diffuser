"""Sensors: last successful status response, schedule overview."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SLOTS
from .entity import AirversaEntity
from .protocol import days_to_text, range_text, slot_summary


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    d = hass.data[DOMAIN][entry.entry_id]
    add([AirversaLastUpdate(d), AirversaSchedules(d), AirversaOil(d, "total", "Öl gesamt"), AirversaOil(d, "rest", "Öl Rest"), AirversaOilEst(d, "ml"), AirversaOilEst(d, "pct"), AirversaOilEst(d, "days"), AirversaCounter(d)]
        + [AirversaFill(d, k) for k in AirversaFill._CFG])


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
    """Raw 0x4B values: bytes 2-3 = capacity (400 mL), 4-5 = rest (app-managed, not measured)."""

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


class AirversaOilEst(AirversaEntity, SensorEntity):
    """Oil level: the device value (0x43 rest) once it counts down, else the schedule model from the refill record."""

    _attr_icon = "mdi:oil"
    _CFG = {
        "ml": ("Ölstand geschätzt", UnitOfVolume.MILLILITERS), "pct": ("Ölstand geschätzt %", PERCENTAGE),
        "days": ("Öl reicht noch", UnitOfTime.DAYS),
    }

    def __init__(self, d, key: str) -> None:
        super().__init__(d, f"oil_est_{key}")
        self._key = key
        self._attr_name, self._attr_native_unit_of_measurement = self._CFG[key]

    @property
    def available(self) -> bool:
        return self._d.oil_level[0] is not None

    @property
    def extra_state_attributes(self) -> dict:
        a = {"quelle": self._d.oil_level[1]}
        if self._key == "days" and self._d.oil_per_day <= 0:
            a["grund"] = "pausiert" if self._d.paused is not None else "kein aktiver Zeitplan"  # why unknown (#1029)
        return a

    @property
    def native_value(self):
        e = self._d.oil_level[0]
        if e is None:
            return None
        if self._key == "ml":
            return round(e, 1)
        if self._key == "pct":
            return round(100 * e / self._d.oil_capacity, 1)
        rate = self._d.oil_per_day
        return round(e / rate, 1) if rate > 0 else None  # no active schedule: no forecast


class AirversaFill(AirversaEntity, SensorEntity):
    """0x43 push: refill record the app wrote into the device (time, amount, rest) and the location label."""

    # key: (name, device class, unit, diagnostic)
    _CFG = {
        "time": ("Nachgefüllt am", SensorDeviceClass.TIMESTAMP, None, False),
        "amount": ("Nachfüllmenge (App)", None, UnitOfVolume.MILLILITERS, False),
        "rest": ("Öl Rest (Gerät)", None, UnitOfVolume.MILLILITERS, True),  # raw/10 = HYPOTHESIS (0.1 mL)
        "label": ("Standort-Label", None, None, True),
    }

    def __init__(self, d, key: str) -> None:
        super().__init__(d, f"fill_{key}")
        self._key = key
        name, self._attr_device_class, self._attr_native_unit_of_measurement, diag = self._CFG[key]
        self._attr_name = name
        if diag:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        return self._d.fill is not None

    @property
    def native_value(self):
        v = self._d.fill[self._key] if self._d.fill else None
        return v / 10 if self._key == "rest" and v is not None else v

    @property
    def extra_state_attributes(self) -> dict:
        return {"roh": self._d.fill_raw.hex() if self._d.fill_raw else None}


class AirversaCounter(AirversaEntity, SensorEntity):
    """Raw 0x4E value (u32): cumulative spray seconds; basis of the oil level."""

    _attr_name = "Betriebszähler"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:counter"

    def __init__(self, d) -> None:
        super().__init__(d, "op_counter")

    @property
    def available(self) -> bool:
        return self._d.fresh and self._d.op_counter is not None  # BLE outage > STALE_AFTER_H -> unavailable (#1029)

    @property
    def native_value(self):
        return self._d.op_counter

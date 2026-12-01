"""The Airversa Scenta Diffuser integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, Platform
from datetime import timedelta

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .const import (
    CONF_KEEP, CONF_KEEPALIVE, CONF_SCHEDULE_WRITE, DEFAULT_KEEPALIVE, DOMAIN, OIL_TICK_MIN, STATUS_INTERVAL_MIN,
)
from .diffuser import AirversaDiffuser

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BUTTON, Platform.SWITCH, Platform.NUMBER, Platform.SENSOR, Platform.TIME, Platform.TEXT, Platform.SELECT]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Airversa Scenta Diffuser from a config entry."""
    address: str = entry.data[CONF_ADDRESS]
    keepalive: float = entry.options.get(CONF_KEEPALIVE, DEFAULT_KEEPALIVE)

    diffuser = AirversaDiffuser(
        hass, address, keepalive,
        entry.options.get(CONF_KEEP, False), entry.options.get(CONF_SCHEDULE_WRITE, False),
    )
    await diffuser.async_start()
    if not hass.services.has_service(DOMAIN, "pause_schedules"):
        # acts on every configured diffuser (normally exactly one)
        # return at once; BLE work (up to ~1-2 min) runs in the background, result in sensor attribute letzter_vorgang
        async def _pause(_: ServiceCall) -> None:
            for d in list(hass.data[DOMAIN].values()):
                d._gate()  # a closed gate fails loudly in the call
                hass.async_create_task(d.async_background("Zeitpläne pausieren", d.async_pause_schedules))

        async def _resume(_: ServiceCall) -> None:
            for d in list(hass.data[DOMAIN].values()):
                d._gate()
                hass.async_create_task(d.async_background("Zeitpläne fortsetzen", d.async_resume_schedules))

        hass.services.async_register(DOMAIN, "pause_schedules", _pause)
        hass.services.async_register(DOMAIN, "resume_schedules", _resume)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = diffuser

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(
        async_track_time_interval(hass, diffuser.async_status_check, timedelta(minutes=STATUS_INTERVAL_MIN))
    )
    entry.async_on_unload(async_track_time_interval(hass, diffuser.oil_advance, timedelta(minutes=OIL_TICK_MIN)))
    entry.async_on_unload(async_call_later(hass, 30, diffuser.async_status_check))
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        diffuser: AirversaDiffuser = hass.data[DOMAIN].pop(entry.entry_id)
        await diffuser.async_stop()
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, "pause_schedules")
            hass.services.async_remove(DOMAIN, "resume_schedules")
    return unload_ok


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options other than the BLE switch change."""
    diffuser = hass.data[DOMAIN].get(entry.entry_id)
    if diffuser and entry.options.get(CONF_KEEPALIVE, DEFAULT_KEEPALIVE) == diffuser.keepalive:
        return
    await hass.config_entries.async_reload(entry.entry_id)

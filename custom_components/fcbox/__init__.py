"""The 丰巢快递柜 integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_change

from .const import DOMAIN
from .coordinator import FcboxCoordinator

PLATFORMS = ["sensor"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up 丰巢快递柜 from a config entry."""
    coordinator = FcboxCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    for hour, minute in ((18, 30), (19, 0), (21, 0)):
        entry.async_on_unload(
            async_track_time_change(
                hass,
                coordinator.async_send_daily_reminder,
                hour=hour,
                minute=minute,
                second=0,
            )
        )
    entry.add_update_listener(_async_reload_entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry after its data changed (e.g. new tokens via options)."""
    await hass.config_entries.async_reload(entry.entry_id)

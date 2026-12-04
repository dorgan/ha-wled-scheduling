"""Schedule holiday and custom lighting on existing WLED controllers."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.discovery import async_load_platform
from homeassistant.helpers.start import async_at_started

from .const import DOMAIN
from .schedule import Schedule, ScheduleValidationError
from .scheduler import Scheduler


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Create the scheduler shared by all schedules in this installation."""
    scheduler = Scheduler(hass)
    await scheduler.async_load()
    hass.data[DOMAIN] = scheduler
    async_at_started(hass, scheduler.async_start)
    hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, scheduler.async_request_refresh)
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, scheduler.async_stop)
    # The calendar belongs to the integration, not to any individual schedule.
    hass.async_create_task(
        async_load_platform(hass, Platform.CALENDAR, DOMAIN, {}, config),
        "Load WLED Schedule calendar",
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Register a schedule and listen for edits made through the config flow."""
    try:
        _register_schedule(hass, entry)
    except ScheduleValidationError as err:
        raise ConfigEntryError(f"Invalid WLED schedule: {err}") from err
    entry.async_on_unload(entry.add_update_listener(_async_update_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove the schedule and reconsider any light it was controlling."""
    scheduler: Scheduler = hass.data[DOMAIN]
    scheduler.async_remove(entry.entry_id)
    return True


async def _async_update_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    _register_schedule(hass, entry)


def _register_schedule(hass: HomeAssistant, entry: ConfigEntry) -> None:
    scheduler: Scheduler = hass.data[DOMAIN]
    schedule = Schedule.from_data(entry.data)
    scheduler.async_set(
        entry.entry_id,
        entry.created_at.timestamp(),
        schedule,
        entry.data.get("light_registry_id") or schedule.light_entity_id,
        entry.data.get("preset_registry_id") or schedule.preset_entity_id,
    )

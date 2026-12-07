"""Schedule holiday, custom, and everyday lighting on WLED controllers."""

from dataclasses import replace
from pathlib import Path

import voluptuous as vol

from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.discovery import async_load_platform
from homeassistant.helpers.start import async_at_started
from homeassistant.setup import async_when_setup

from .const import DOMAIN
from .schedule import LightTarget, Schedule, ScheduleValidationError
from .scheduler import Scheduler
from .wled import entity_registry_id

_SERVICE_ACTIVATE = "activate"
_SERVICE_DEACTIVATE = "deactivate"
_SERVICE_SCHEMA = vol.Schema({vol.Required("entry_id"): cv.string})
_CALENDAR_CARD_FILENAME = "wled-schedule-calendar.js"


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Create the scheduler shared by all schedules in this installation."""
    scheduler = Scheduler(hass)
    await scheduler.async_load()
    hass.data[DOMAIN] = scheduler
    async_at_started(hass, scheduler.async_start)
    hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, scheduler.async_request_refresh)
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, scheduler.async_stop)

    async def async_control_schedule(call: ServiceCall) -> None:
        entry_id = call.data["entry_id"]
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="schedule_entry_invalid",
            )
        if entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="schedule_entry_unavailable",
                translation_placeholders={"schedule": entry.title},
            )
        await scheduler.async_set_automation_state(
            entry_id, call.service == _SERVICE_ACTIVATE
        )

    for service in (_SERVICE_ACTIVATE, _SERVICE_DEACTIVATE):
        hass.services.async_register(
            DOMAIN, service, async_control_schedule, schema=_SERVICE_SCHEMA
        )

    async_when_setup(hass, "http", _async_register_calendar_card)

    # The calendar belongs to the integration, not to any individual schedule.
    hass.async_create_task(
        async_load_platform(hass, Platform.CALENDAR, DOMAIN, {}, config),
        "Load WLED Schedule calendar",
    )
    return True


async def _async_register_calendar_card(hass: HomeAssistant, _component: str) -> None:
    """Serve the bundled Lovelace resource when the HTTP component is available."""
    card_path = Path(__file__).parent / "frontend" / _CALENDAR_CARD_FILENAME
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                f"/{DOMAIN}/frontend/{_CALENDAR_CARD_FILENAME}",
                str(card_path),
                cache_headers=False,
            )
        ]
    )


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
    registry = er.async_get(hass)
    targets = tuple(
        LightTarget(
            entity_registry_id(registry, target.light),
            entity_registry_id(registry, target.preset_select),
            target.preset,
        )
        for target in schedule.targets
    )
    scheduler.async_set(
        entry.entry_id,
        entry.created_at.timestamp(),
        replace(schedule, targets=targets),
    )

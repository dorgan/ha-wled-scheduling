"""A read-only calendar of the presets selected by WLED Schedule."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SIGNAL_SCHEDULES_CHANGED

if TYPE_CHECKING:
    from .scheduler import PlannedPreset, Scheduler


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Add one calendar for every schedule managed by the integration."""
    if discovery_info is not None:
        async_add_entities([WLEDScheduleCalendar(hass.data[DOMAIN])])


class WLEDScheduleCalendar(CalendarEntity):
    """Expose effective lighting windows through Home Assistant's calendar API."""

    _attr_name = "WLED Schedule"
    _attr_unique_id = DOMAIN
    _attr_should_poll = False

    def __init__(self, scheduler: Scheduler) -> None:
        """Keep the scheduler as the calendar's source of truth."""
        self._scheduler = scheduler
        self._event: CalendarEvent | None = None

    @property
    def event(self) -> CalendarEvent | None:
        """Return the current or next scheduled lighting window."""
        return self._event

    async def async_added_to_hass(self) -> None:
        """Refresh the calendar when its schedules or display names change."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_SCHEDULES_CHANGED, self._async_refresh
            )
        )
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, self._async_refresh)
        )
        self.async_on_remove(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._async_entity_changed
            )
        )
        self.async_on_remove(
            self.hass.bus.async_listen(
                dr.EVENT_DEVICE_REGISTRY_UPDATED, self._async_device_changed
            )
        )
        self._event = self._next_event()

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return effective lighting windows that overlap the requested dates."""
        return [
            self._calendar_event(window)
            for window in self._scheduler.planned_windows(start_date, end_date)
        ]

    @callback
    def _async_entity_changed(
        self, event: Event[er.EventEntityRegistryUpdatedData]
    ) -> None:
        if event.data["entity_id"].partition(".")[0] in {Platform.LIGHT, Platform.SELECT}:
            self._async_refresh()

    @callback
    def _async_device_changed(
        self, event: Event[dr.EventDeviceRegistryUpdatedData]
    ) -> None:
        data = event.data
        if data["action"] == "update" and {"name", "name_by_user"} & data["changes"].keys():
            self._async_refresh()

    @callback
    def _async_refresh(self, _event: Event | None = None) -> None:
        self._event = self._next_event()
        self.async_write_ha_state()

    def _next_event(self) -> CalendarEvent | None:
        window = self._scheduler.next_planned_window(dt_util.now())
        return self._calendar_event(window) if window is not None else None

    def _calendar_event(self, window: PlannedPreset) -> CalendarEvent:
        return CalendarEvent(
            start=window.start,
            end=window.end,
            summary=f"{self._controller_name(window)} · {window.preset}",
            description=window.schedule_name,
            uid=f"{window.controller}-{window.start.isoformat()}",
        )

    def _controller_name(self, window: PlannedPreset) -> str:
        registry = er.async_get(self.hass)
        light = registry.async_get(window.light)
        controller = registry.async_get(window.controller) or light
        if light is not None and light.name:
            return light.name
        if controller is not None and controller.device_id is not None:
            device = dr.async_get(self.hass).async_get(controller.device_id)
            if device is not None and (name := device.name_by_user or device.name):
                return name
        if light is not None and (state := self.hass.states.get(light.entity_id)):
            return state.name
        return window.schedule_name

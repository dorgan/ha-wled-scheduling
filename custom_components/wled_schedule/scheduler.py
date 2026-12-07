"""Apply the active schedule for each light through Home Assistant actions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import cache, partial
import logging
from typing import TypedDict
from zoneinfo import ZoneInfo

from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.components.select import (
    ATTR_OPTION,
    ATTR_OPTIONS,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import DOMAIN, EVENT_AUTOMATION, SIGNAL_SCHEDULES_CHANGED
from .schedule import DAY, Schedule, SunEvent, SunTimes, Window
from .wled import controller_light, entity_registry_id

_LOGGER = logging.getLogger(__name__)
_RETRY_INTERVAL = timedelta(minutes=1)
_WINDOW_LOOKBACK = timedelta(days=2)


@dataclass(frozen=True)
class _ScheduleEntry:
    """A configured schedule and its creation timestamp."""

    schedule: Schedule
    created_at: float


@dataclass(frozen=True)
class ActivePreset:
    """A preset to apply during an active schedule occurrence."""

    started_at: float
    created_at: float
    entry_id: str
    light: str
    preset: str
    span_days: int = field(compare=False)
    is_default: bool = field(compare=False)

    @property
    def priority(self) -> tuple[bool, int, float, float, str]:
        """Prefer dated schedules, shorter spans, later starts, and newer entries."""
        return (
            not self.is_default,
            0 if self.is_default else -self.span_days,
            self.started_at,
            self.created_at,
            self.entry_id,
        )


@dataclass(frozen=True)
class PlannedPreset:
    """A calendar interval during which a controller has one winning preset."""

    start: datetime
    end: datetime
    controller: str
    light: str
    preset: str
    schedule_name: str


class _SavedWindow(TypedDict):
    start: str
    end: str
    span_days: int


def _local_sun_times(hass: HomeAssistant, zone: ZoneInfo) -> SunTimes:
    event_on = cache(partial(get_astral_event_date, hass))

    def resolve(event: SunEvent, day: date) -> datetime | None:
        # Around the date line, Astral's calculation date can differ from the
        # Home Assistant local date on which the event occurs.
        for offset in (0, -1, 1):
            try:
                candidate = event_on(event, day + offset * DAY)
            except (OverflowError, ValueError):
                continue
            if candidate is not None:
                local = candidate.astimezone(zone)
                if local.date() == day:
                    return local
        return None

    return resolve


def _plan_at(
    schedules: Mapping[str, _ScheduleEntry],
    automation_windows: Mapping[str, Window],
    now: datetime,
    sun_times: SunTimes,
    *,
    include_defaults: bool = True,
) -> tuple[dict[str, ActivePreset], datetime | None]:
    desired: dict[str, ActivePreset] = {}
    transitions: list[datetime] = []
    instant = now.astimezone(UTC)
    for entry_id, entry in schedules.items():
        schedule = entry.schedule
        if schedule.is_default and not include_defaults:
            continue
        if schedule.start == EVENT_AUTOMATION:
            window = automation_windows.get(entry_id)
            if window is None or instant >= window.end:
                continue
            if instant < window.start:
                transitions.append(window.start)
                continue
            transitions.append(window.end)
        else:
            if (transition := schedule.next_transition(now, sun_times)) is not None:
                transitions.append(transition)
            if (window := schedule.active_window(now, sun_times)) is None:
                continue
        started_at = window.start.timestamp()
        for target in schedule.targets:
            active = ActivePreset(
                started_at,
                entry.created_at,
                entry_id,
                target.light,
                target.preset,
                window.span_days,
                schedule.is_default,
            )
            current = desired.get(target.preset_select)
            if current is None or active.priority > current.priority:
                desired[target.preset_select] = active
    return desired, min(transitions, key=datetime.timestamp, default=None)


def _calendar_windows(
    schedules: Mapping[str, _ScheduleEntry],
    automation_windows: Mapping[str, Window],
    zone: ZoneInfo,
    sun_times: SunTimes,
    start: datetime,
    end: datetime,
) -> Iterator[PlannedPreset]:
    # A nightly window can span midnight. Look back far enough to find the
    # original start of a window overlapping the query, including clock changes.
    cursor = start - _WINDOW_LOOKBACK
    intervals: dict[str, tuple[datetime, ActivePreset]] = {}
    while True:
        desired, next_transition = _plan_at(
            schedules,
            automation_windows,
            cursor.astimezone(zone),
            sun_times,
            include_defaults=False,
        )
        for controller, (interval_start, current) in list(intervals.items()):
            if desired.get(controller) == current:
                continue
            del intervals[controller]
            if cursor > start:
                yield PlannedPreset(
                    interval_start,
                    cursor,
                    controller,
                    current.light,
                    current.preset,
                    schedules[current.entry_id].schedule.name,
                )
        if cursor < end:
            for controller, winner in desired.items():
                intervals.setdefault(controller, (cursor, winner))

        # Only follow intervals already overlapping the query after its end.
        if cursor >= end and not intervals:
            return

        if next_transition is None:
            return
        cursor = next_transition.astimezone(UTC)
        if not intervals and cursor >= end:
            return


class Scheduler:
    """Schedule the next transition and track which lights need to turn off."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._schedules: dict[str, _ScheduleEntry] = {}
        self._applied: dict[str, ActivePreset] = {}
        self._failures: dict[str, str] = {}
        self._store: Store[dict[str, str]] = Store(hass, 1, f"{DOMAIN}.active_lights")
        self._automation_store: Store[dict[str, _SavedWindow]] = Store(
            hass, 1, f"{DOMAIN}.automation_windows", atomic_writes=True
        )
        self._automation_windows: dict[str, Window] = {}
        self._owned: dict[str, str] = {}
        self._timer: Callable[[], None] | None = None
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._refresh_requested = False

    async def async_load(self) -> None:
        """Restore pending shutoffs and the last automation window per schedule."""
        owned = await self._store.async_load() or {}
        registry = er.async_get(self.hass)
        self._owned = {
            entity_registry_id(registry, controller): entity_registry_id(registry, light)
            for controller, light in owned.items()
        }
        saved = await self._automation_store.async_load() or {}
        self._automation_windows = {
            entry_id: Window(
                datetime.fromisoformat(values["start"]),
                datetime.fromisoformat(values["end"]),
                values["span_days"],
            )
            for entry_id, values in saved.items()
        }

    @callback
    def planned_windows(self, start: datetime, end: datetime) -> list[PlannedPreset]:
        """Preview all effective preset intervals overlapping the query."""
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        if end <= start:
            return []
        zone = ZoneInfo(self.hass.config.time_zone)
        return sorted(
            _calendar_windows(
                self._schedules,
                self._automation_windows,
                zone,
                _local_sun_times(self.hass, zone),
                start,
                end,
            ),
            key=lambda window: (window.start, window.controller),
        )

    @callback
    def next_planned_window(self, now: datetime) -> PlannedPreset | None:
        """Return the first active or upcoming calendar interval."""
        zone = ZoneInfo(self.hass.config.time_zone)
        desired, transition = _plan_at(
            self._schedules,
            self._automation_windows,
            now.astimezone(zone),
            _local_sun_times(self.hass, zone),
            include_defaults=False,
        )
        start = now if desired else transition
        if start is None:
            return None
        start = start.astimezone(UTC)
        windows = self.planned_windows(start, start + timedelta(microseconds=1))
        return windows[0] if windows else None

    @callback
    def async_start(self, _hass: HomeAssistant) -> None:
        """Wait until Home Assistant has loaded its configured schedules."""
        self._running = True
        self.async_request_refresh()

    @callback
    def async_stop(self, _event: object) -> None:
        """Cancel the next transition during shutdown."""
        self._running = False
        if self._timer is not None:
            self._timer()
            self._timer = None

    @callback
    def async_set(self, entry_id: str, created_at: float, schedule: Schedule) -> None:
        """Add or edit a schedule."""
        previous = self._schedules.get(entry_id)
        entry = _ScheduleEntry(schedule, created_at)
        self._schedules[entry_id] = entry
        if schedule.start != EVENT_AUTOMATION or (previous is not None and previous != entry):
            self._forget_automation_window(entry_id)
        async_dispatcher_send(self.hass, SIGNAL_SCHEDULES_CHANGED)
        self.async_request_refresh()

    @callback
    def async_remove(self, entry_id: str) -> None:
        """Stop following a disabled or removed schedule."""
        self._schedules.pop(entry_id, None)
        self._forget_automation_window(entry_id)
        async_dispatcher_send(self.hass, SIGNAL_SCHEDULES_CHANGED)
        self.async_request_refresh()

    async def async_set_automation_state(self, entry_id: str, active: bool) -> None:
        """Start an eligible automation schedule or end its current window early."""
        entry = self._schedules.get(entry_id)
        if entry is None or entry.schedule.start != EVENT_AUTOMATION:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="schedule_requires_automation",
            )

        zone = ZoneInfo(self.hass.config.time_zone)
        now = dt_util.now().astimezone(zone)
        instant = now.astimezone(UTC)
        current = self._automation_windows.get(entry_id)
        already_active = current is not None and current.start <= instant < current.end
        if active != already_active:
            if active:
                window = entry.schedule.automation_window(now, _local_sun_times(self.hass, zone))
                if window is None:
                    return
                self._automation_windows[entry_id] = Window(
                    instant, window.end.astimezone(UTC), window.span_days
                )
            elif current is not None:
                self._automation_windows[entry_id] = Window(
                    current.start, instant, current.span_days
                )

            self._save_automation_windows()
            async_dispatcher_send(self.hass, SIGNAL_SCHEDULES_CHANGED)
            self.async_request_refresh()
        if self._task is not None:
            await asyncio.shield(self._task)

    @callback
    def _forget_automation_window(self, entry_id: str) -> None:
        if self._automation_windows.pop(entry_id, None) is not None:
            self._save_automation_windows()

    @callback
    def _save_automation_windows(self) -> None:
        self._automation_store.async_delay_save(
            lambda: {
                entry_id: _SavedWindow(
                    start=window.start.isoformat(),
                    end=window.end.isoformat(),
                    span_days=window.span_days,
                )
                for entry_id, window in self._automation_windows.items()
            },
            0,
        )

    @callback
    def async_request_refresh(self, _event: object = None) -> None:
        """Serialize refreshes so two events cannot send contradictory actions."""
        if not self._running:
            return
        self._refresh_requested = True
        if self._task is None:
            self._task = self.hass.async_create_task(
                self._async_refresh(), f"{DOMAIN} refresh", eager_start=False
            )

    @callback
    def _async_timer_elapsed(self, _now: datetime) -> None:
        self._timer = None
        async_dispatcher_send(self.hass, SIGNAL_SCHEDULES_CHANGED)
        self.async_request_refresh()

    async def _async_refresh(self) -> None:
        try:
            while self._running and self._refresh_requested:
                self._refresh_requested = False
                await self._async_reconcile()
        finally:
            self._task = None

    async def _async_reconcile(self) -> None:
        if self._timer is not None:
            self._timer()
            self._timer = None

        zone = ZoneInfo(self.hass.config.time_zone)
        desired, next_transition = _plan_at(
            self._schedules,
            self._automation_windows,
            dt_util.now().astimezone(zone),
            _local_sun_times(self.hass, zone),
        )
        next_check = [next_transition] if next_transition is not None else []

        controllers = self._owned.keys() | desired.keys()
        for stale in self._failures.keys() - controllers:
            del self._failures[stale]

        for controller in sorted(controllers):
            if not self._running or self._refresh_requested:
                return
            try:
                await self._async_apply(controller, desired.get(controller))
            except (HomeAssistantError, OSError) as err:
                message = str(err)
                if self._failures.get(controller) != message:
                    _LOGGER.warning("WLED schedule could not update controller: %s", message)
                    self._failures[controller] = message
                next_check.append(dt_util.utcnow() + _RETRY_INTERVAL)
            else:
                self._failures.pop(controller, None)

        if self._running and next_check:
            transition = min(next_check, key=datetime.timestamp)
            self._timer = async_track_point_in_utc_time(
                self.hass, self._async_timer_elapsed, dt_util.as_utc(transition)
            )

    async def _async_apply(self, controller: str, desired: ActivePreset | None) -> None:
        if desired is not None and self._applied.get(controller) == desired:
            return

        registry = er.async_get(self.hass)
        light = desired.light if desired is not None else self._owned[controller]
        preset_entry = registry.async_get(controller)
        reference = preset_entry or registry.async_get(light)
        light_id = None
        if reference is not None:
            target = controller_light(self.hass, registry, reference)
            if target is None:
                label = er.async_resolve_entity_id(registry, light) or reference.entity_id
                raise HomeAssistantError(f"Whole-controller light for {label} is unavailable")
            light_id = target.entity_id

        if desired is None:
            self._applied.pop(controller, None)
            # A removed controller can no longer be controlled safely.
            if light_id is not None:
                await self._async_light(SERVICE_TURN_OFF, light_id)
            owned = self._owned.copy()
            del owned[controller]
            await self._store.async_save(owned)
            self._owned = owned
            return

        if light_id is None:
            raise HomeAssistantError("The configured WLED light no longer exists")
        if preset_entry is None:
            raise HomeAssistantError("The configured WLED preset selector no longer exists")

        preset_id = preset_entry.entity_id
        light_state = self._available_state(light_id)
        preset_state = self._available_state(preset_id, allow_unknown=True)
        if desired.preset not in preset_state.attributes.get(ATTR_OPTIONS, ()):
            raise HomeAssistantError(f"Preset {desired.preset!r} is unavailable on {preset_id}")

        # Record the pending shutoff before a command can change the device.
        if self._owned.get(controller) != light:
            owned = self._owned | {controller: light}
            await self._store.async_save(owned)
            self._owned = owned
        self._applied.pop(controller, None)

        if light_state.state != STATE_ON:
            await self._async_light(SERVICE_TURN_ON, light_id)
        await self.hass.services.async_call(
            SELECT_DOMAIN,
            SERVICE_SELECT_OPTION,
            {ATTR_ENTITY_ID: preset_id, ATTR_OPTION: desired.preset},
            blocking=True,
        )
        self._applied[controller] = desired

    def _available_state(self, entity_id: str, *, allow_unknown: bool = False) -> State:
        state = self.hass.states.get(entity_id)
        if state is None or state.state == STATE_UNAVAILABLE or (
            state.state == STATE_UNKNOWN and not allow_unknown
        ):
            raise HomeAssistantError(f"{entity_id} is unavailable")
        return state

    async def _async_light(self, service: str, entity_id: str) -> None:
        await self.hass.services.async_call(
            LIGHT_DOMAIN, service, {ATTR_ENTITY_ID: entity_id}, blocking=True
        )

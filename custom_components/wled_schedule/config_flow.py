"""Configure a WLED schedule using Home Assistant's native selectors."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.components.select import ATTR_OPTIONS, DOMAIN as SELECT_DOMAIN
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigFlow, ConfigFlowResult
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er, selector

from .const import (
    CONF_END_EVENT,
    CONF_START_EVENT,
    DOMAIN,
    EVENT_AUTOMATION,
    EVENT_SUNRISE,
    EVENT_SUNSET,
    EVENT_TIME,
)
from .schedule import HOLIDAYS, MAX_HOLIDAY_OFFSET, Schedule, ScheduleValidationError
from .wled import WLED_DOMAIN, controller_light

_DATE_TYPES = [
    {"value": "holiday", "label": "Holiday (every year)"},
    {"value": "annual", "label": "Custom dates (every year)"},
    {"value": "once", "label": "Custom dates (one time)"},
]
_DROPDOWN = selector.SelectSelectorMode.DROPDOWN
_END_EVENTS = [EVENT_TIME, EVENT_SUNSET, EVENT_SUNRISE]
_START_EVENTS = [*_END_EVENTS, EVENT_AUTOMATION]


class WLEDScheduleConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create or edit one schedule for one WLED controller."""

    def __init__(self) -> None:
        """Keep selections between the controller and timing forms."""
        self._existing: Mapping[str, Any] = {}
        self._target_data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the controller and the recurrence for a new schedule."""
        return await self._async_target(user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit an existing schedule in place."""
        self._existing = self._get_reconfigure_entry().data
        return await self._async_target(user_input)

    async def _async_target(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        registry = er.async_get(self.hass)
        lights = self._controller_lights(registry)
        if not lights:
            return self.async_abort(reason="no_wled_lights")

        if user_input is not None and errors is None:
            name = user_input["name"].strip()
            light = lights.get(user_input["light_entity_id"])
            preset_entry = self._preset_entry(registry, light) if light else None
            start_event = user_input[CONF_START_EVENT]
            end_event = user_input[CONF_END_EVENT]
            if not name:
                errors = {"name": "required"}
            elif light is None:
                errors = {"light_entity_id": "invalid_light"}
            elif preset_entry is None or not self._preset_options(preset_entry):
                errors = {"light_entity_id": "no_presets"}
            elif start_event == end_event and start_event != EVENT_TIME:
                errors = {CONF_END_EVENT: "equal_events"}
            else:
                date_type = user_input["date_type"]
                self._target_data = {
                    "name": name,
                    "light_entity_id": light.entity_id,
                    "light_registry_id": light.id,
                    "preset_entity_id": preset_entry.entity_id,
                    "preset_registry_id": preset_entry.id,
                    "date_type": date_type,
                    CONF_START_EVENT: start_event,
                    CONF_END_EVENT: end_event,
                }
                return await self._async_timing(date_type)

        suggested = dict(self._existing) | (user_input or {})
        if user_input is None and self._existing:
            entity = registry.async_get(
                self._existing.get("preset_registry_id")
                or self._existing["preset_entity_id"]
            )
            if entity is not None and (
                light := controller_light(self.hass, registry, entity)
            ) is not None:
                suggested["light_entity_id"] = light.entity_id
        if suggested.get("light_entity_id") not in lights:
            suggested.pop("light_entity_id", None)

        return self.async_show_form(
            step_id="reconfigure" if self.source == SOURCE_RECONFIGURE else "user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required("name"): selector.TextSelector(),
                        vol.Required("light_entity_id"): selector.EntitySelector(
                            {"include_entities": sorted(lights)}
                        ),
                        vol.Required("date_type", default="holiday"): selector.SelectSelector(
                            {"options": _DATE_TYPES, "mode": _DROPDOWN}
                        ),
                        vol.Required(CONF_START_EVENT, default=EVENT_TIME): selector.SelectSelector(
                            {
                                "options": _START_EVENTS,
                                "mode": _DROPDOWN,
                                "translation_key": "timing_event",
                            }
                        ),
                        vol.Required(CONF_END_EVENT, default=EVENT_TIME): selector.SelectSelector(
                            {
                                "options": _END_EVENTS,
                                "mode": _DROPDOWN,
                                "translation_key": "timing_event",
                            }
                        ),
                    }
                ),
                suggested,
            ),
            errors=errors,
            last_step=False,
        )

    async def async_step_holiday(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose a holiday and the days around it."""
        return await self._async_timing("holiday", user_input)

    async def async_step_annual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the month and day for an annual schedule."""
        return await self._async_timing("annual", user_input)

    async def async_step_once(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the calendar dates for a one-time schedule."""
        return await self._async_timing("once", user_input)

    async def _async_timing(
        self, date_type: str, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        registry = er.async_get(self.hass)
        preset_entry = registry.async_get(self._target_data["preset_registry_id"])
        presets = self._preset_options(preset_entry)
        if not presets:
            return await self._async_target(
                self._target_data, {"light_entity_id": "no_presets"}
            )

        errors: dict[str, str] = {}
        if user_input is not None:
            data = self._target_data | user_input
            if user_input["preset"] not in presets:
                errors["preset"] = "invalid_preset"
            else:
                try:
                    schedule = Schedule.from_data(data)
                except ScheduleValidationError as exc:
                    errors[exc.field] = exc.code
                else:
                    if date_type == "holiday":
                        for field in ("start_offset", "end_offset"):
                            data[field] = int(data.get(field, 0))
                    if self.source == SOURCE_RECONFIGURE:
                        return self.async_update_and_abort(
                            self._get_reconfigure_entry(), title=schedule.name, data=data
                        )
                    return self.async_create_entry(title=schedule.name, data=data)

        fields = {
            vol.Required("preset"): selector.SelectSelector(
                {"options": presets, "mode": _DROPDOWN}
            ),
        }
        if self._target_data[CONF_START_EVENT] == EVENT_TIME:
            fields[vol.Required("on_time", default="18:00:00")] = selector.TimeSelector()
        if self._target_data[CONF_END_EVENT] == EVENT_TIME:
            fields[vol.Required("off_time", default="23:00:00")] = selector.TimeSelector()
        if date_type == "holiday":
            offset = selector.NumberSelector(
                {"min": -MAX_HOLIDAY_OFFSET, "max": MAX_HOLIDAY_OFFSET, "mode": "box"}
            )
            holidays = selector.SelectSelector(
                {
                    "options": [
                        {"value": key, "label": label} for key, label in HOLIDAYS.items()
                    ],
                    "mode": _DROPDOWN,
                }
            )
            fields.update(
                {
                    vol.Required("holiday"): holidays,
                    vol.Optional("start_offset", default=0): offset,
                    vol.Optional("end_holiday"): holidays,
                    vol.Optional("end_offset", default=0): offset,
                }
            )
        else:
            date = selector.DateSelector() if date_type == "once" else selector.TextSelector()
            fields.update(
                {vol.Required("start_date"): date, vol.Optional("end_date"): date}
            )

        suggested = dict(self._existing) | (user_input or {})
        if self._existing.get("date_type") != date_type and user_input is None:
            for key in ("start_date", "end_date"):
                suggested.pop(key, None)
        if suggested.get("preset") not in presets:
            suggested.pop("preset", None)

        return self.async_show_form(
            step_id=date_type,
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), suggested),
            errors=errors,
            last_step=True,
        )

    def _controller_lights(self, registry: er.EntityRegistry) -> dict[str, er.RegistryEntry]:
        """Offer whole-controller lights, including the only segment on a single strip."""
        controllers: dict[tuple[str, str | None], er.RegistryEntry] = {}
        for entity in registry.entities.values():
            if (
                entity.platform == WLED_DOMAIN
                and entity.domain == LIGHT_DOMAIN
                and entity.device_id is not None
            ):
                controllers[(entity.device_id, entity.config_entry_id)] = entity

        return {
            light.entity_id: light
            for entity in controllers.values()
            if (light := controller_light(self.hass, registry, entity)) is not None
        }

    @staticmethod
    def _preset_entry(
        registry: er.EntityRegistry, light: er.RegistryEntry
    ) -> er.RegistryEntry | None:
        """Find the WLED preset selector that belongs to this controller."""
        if light.device_id is None:
            return None
        return next(
            (
                entity
                for entity in er.async_entries_for_device(registry, light.device_id)
                if entity.platform == WLED_DOMAIN
                and entity.domain == SELECT_DOMAIN
                and entity.config_entry_id == light.config_entry_id
                and entity.translation_key == "preset"
            ),
            None,
        )

    def _preset_options(self, preset: er.RegistryEntry | None) -> list[str]:
        """Read the preset names currently reported by the WLED integration."""
        if preset is None or preset.disabled:
            return []
        state = self.hass.states.get(preset.entity_id)
        if state is None or state.state == STATE_UNAVAILABLE:
            return []
        return list(dict.fromkeys(state.attributes.get(ATTR_OPTIONS, ())))

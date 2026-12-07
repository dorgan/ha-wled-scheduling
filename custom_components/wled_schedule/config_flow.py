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
    CONF_TARGETS,
    DATE_DEFAULT,
    DOMAIN,
    EVENT_AUTOMATION,
    EVENT_SUNRISE,
    EVENT_SUNSET,
    EVENT_TIME,
)
from .schedule import (
    HOLIDAYS,
    MAX_HOLIDAY_OFFSET,
    Schedule,
    ScheduleValidationError,
    read_light_targets,
)
from .wled import WLED_DOMAIN, controller_light

_DATE_TYPES = [
    {"value": "holiday", "label": "Holiday (every year)"},
    {"value": "annual", "label": "Custom dates (every year)"},
    {"value": "once", "label": "Custom dates (one time)"},
    {"value": DATE_DEFAULT, "label": "Default (every day)"},
]
_LIGHTS_FIELD = "light_entity_ids"
_DROPDOWN = selector.SelectSelectorMode.DROPDOWN
_END_EVENTS = [EVENT_TIME, EVENT_SUNSET, EVENT_SUNRISE]
_START_EVENTS = [*_END_EVENTS, EVENT_AUTOMATION]


class WLEDScheduleConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create or edit a shared schedule for one or more WLED controllers."""

    def __init__(self) -> None:
        """Keep selections between the controller and timing forms."""
        self._existing: Mapping[str, Any] = {}
        self._existing_presets: dict[str, str] = {}
        self._target_data: dict[str, Any] = {}
        self._targets: list[dict[str, str]] = []
        self._timing_data: dict[str, Any] = {}
        self._chosen_presets: list[str] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the controllers and the recurrence for a new schedule."""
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
        self._existing_presets, missing_targets = self._previous_presets(registry, lights)
        if not lights:
            return self.async_abort(reason="no_wled_lights")

        if user_input is not None and errors is None:
            name = user_input["name"].strip()
            selected = list(dict.fromkeys(user_input[_LIGHTS_FIELD]))
            start_event = user_input[CONF_START_EVENT]
            end_event = user_input[CONF_END_EVENT]
            if not name:
                errors = {"name": "required"}
            elif not selected or any(entity_id not in lights for entity_id in selected):
                errors = {_LIGHTS_FIELD: "invalid_light"}
            elif start_event == end_event and start_event != EVENT_TIME:
                errors = {CONF_END_EVENT: "equal_events"}
            else:
                targets = []
                for entity_id in selected:
                    light = lights[entity_id]
                    preset = self._preset_entry(registry, light)
                    if preset is None or not self._preset_options(preset, light.entity_id):
                        errors = {_LIGHTS_FIELD: "no_presets"}
                        break
                    targets.append(
                        {
                            "light_entity_id": light.entity_id,
                            "light_registry_id": light.id,
                            "preset_entity_id": preset.entity_id,
                            "preset_registry_id": preset.id,
                        }
                    )
                if errors is None:
                    self._target_data = user_input | {"name": name, _LIGHTS_FIELD: selected}
                    self._targets = targets
                    return await self._async_timing(user_input["date_type"])

        suggested = dict(self._existing) | (user_input or {})
        selected = suggested.get(_LIGHTS_FIELD, self._existing_presets.keys())
        if selected := [entity_id for entity_id in selected if entity_id in lights]:
            suggested[_LIGHTS_FIELD] = selected
        else:
            suggested.pop(_LIGHTS_FIELD, None)
        if missing_targets and user_input is None:
            errors = {"base": "missing_targets"}

        return self.async_show_form(
            step_id="reconfigure" if self.source == SOURCE_RECONFIGURE else "user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required("name"): selector.TextSelector(),
                        vol.Required(_LIGHTS_FIELD): selector.EntitySelector(
                            {"include_entities": sorted(lights), "multiple": True}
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

    async def async_step_default(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the timing for a daily fallback schedule."""
        return await self._async_timing(DATE_DEFAULT, user_input)

    async def _async_timing(
        self, date_type: str, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        registry = er.async_get(self.hass)
        options = [
            self._preset_options(
                registry.async_get(target["preset_registry_id"]), target["light_entity_id"]
            )
            for target in self._targets
        ]
        if not all(options):
            return await self._async_target(
                self._target_data, {_LIGHTS_FIELD: "no_presets"}
            )

        single_light = len(self._targets) == 1
        fields: dict[vol.Marker, selector.Selector] = (
            {vol.Required("preset"): self._preset_selector(options[0])}
            if single_light
            else {}
        )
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
        elif date_type != DATE_DEFAULT:
            date = selector.DateSelector() if date_type == "once" else selector.TextSelector()
            fields.update(
                {vol.Required("start_date"): date, vol.Optional("end_date"): date}
            )

        errors: dict[str, str] = {}
        if not fields:
            user_input = {}
        if user_input is not None:
            if single_light and user_input["preset"] not in options[0]:
                errors["preset"] = "invalid_preset"
            else:
                # Validate the timing before asking for the presets on each light.
                presets = (
                    [user_input["preset"]] if single_light else [choices[0] for choices in options]
                )
                data = self._entry_data(user_input, presets)
                try:
                    Schedule.from_data(data)
                except ScheduleValidationError as exc:
                    errors[exc.field] = exc.code
                else:
                    if single_light:
                        return self._finish(data)
                    self._timing_data = user_input
                    self._chosen_presets = []
                    return await self.async_step_preset()

        suggested = dict(self._existing) | (user_input or {})
        if self._existing.get("date_type") != date_type and user_input is None:
            for key in ("start_date", "end_date"):
                suggested.pop(key, None)
        if single_light:
            if user_input is None:
                suggested.pop("preset", None)
                suggested.update(self._suggested_preset(self._targets[0], options[0]))
            elif suggested["preset"] not in options[0]:
                suggested.pop("preset")

        return self.async_show_form(
            step_id=date_type,
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), suggested),
            errors=errors,
            last_step=single_light,
        )

    async def async_step_preset(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the preset for the current controller."""
        registry = er.async_get(self.hass)
        target = self._targets[len(self._chosen_presets)]
        options = self._preset_options(
            registry.async_get(target["preset_registry_id"]), target["light_entity_id"]
        )
        if not options:
            return await self._async_target(
                self._target_data, {_LIGHTS_FIELD: "no_presets"}
            )

        errors = {}
        if user_input is not None:
            if user_input["preset"] not in options:
                errors["preset"] = "invalid_preset"
            else:
                self._chosen_presets.append(user_input["preset"])
                if len(self._chosen_presets) == len(self._targets):
                    return self._finish(
                        self._entry_data(self._timing_data, self._chosen_presets)
                    )
                return await self.async_step_preset()

        light_id = (
            er.async_resolve_entity_id(registry, target["light_registry_id"])
            or target["light_entity_id"]
        )
        state = self.hass.states.get(light_id)
        return self.async_show_form(
            step_id="preset",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required("preset"): self._preset_selector(options)}),
                self._suggested_preset(target, options),
            ),
            description_placeholders={
                "controller": state.name if state is not None else light_id
            },
            errors=errors,
            last_step=len(self._chosen_presets) == len(self._targets) - 1,
        )

    @staticmethod
    def _preset_selector(options: list[str]) -> selector.SelectSelector:
        return selector.SelectSelector({"options": options, "mode": _DROPDOWN})

    def _entry_data(self, timing: dict[str, Any], presets: list[str]) -> dict[str, Any]:
        data = self._target_data | timing
        data.pop(_LIGHTS_FIELD)
        data.pop("preset", None)
        data[CONF_TARGETS] = [
            target | {"preset": preset}
            for target, preset in zip(self._targets, presets, strict=True)
        ]
        return data

    def _finish(self, data: dict[str, Any]) -> ConfigFlowResult:
        if data["date_type"] == "holiday":
            for field in ("start_offset", "end_offset"):
                data[field] = int(data.get(field, 0))
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_and_abort(
                self._get_reconfigure_entry(), title=data["name"], data=data
            )
        return self.async_create_entry(title=data["name"], data=data)

    def _previous_presets(
        self, registry: er.EntityRegistry, lights: dict[str, er.RegistryEntry]
    ) -> tuple[dict[str, str], bool]:
        """Resolve saved presets and keep registered offline lights in the list."""
        if not self._existing:
            return {}, False
        try:
            targets = read_light_targets(self._existing)
        except ScheduleValidationError:
            return {}, True
        presets: dict[str, str] = {}
        missing_targets = False
        for target in targets:
            saved_light = registry.async_get(target.light)
            reference = registry.async_get(target.preset_select) or saved_light
            light = (
                controller_light(self.hass, registry, reference) if reference is not None else None
            ) or saved_light
            if light is not None and light.platform == WLED_DOMAIN and light.domain == LIGHT_DOMAIN:
                lights[light.entity_id] = light
                presets[light.entity_id] = target.preset
            else:
                missing_targets = True
        return presets, missing_targets

    def _suggested_preset(
        self, target: dict[str, str], options: list[str]
    ) -> dict[str, str]:
        preset = self._existing_presets.get(target["light_entity_id"])
        return {"preset": preset} if preset in options else {}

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
                for entity in er.async_entries_for_device(
                    registry, light.device_id, include_disabled_entities=True
                )
                if entity.platform == WLED_DOMAIN
                and entity.domain == SELECT_DOMAIN
                and entity.config_entry_id == light.config_entry_id
                and entity.translation_key == "preset"
            ),
            None,
        )

    def _preset_options(self, preset: er.RegistryEntry | None, light_id: str) -> list[str]:
        """Offer live preset names or the saved preset when the light is offline."""
        if preset is not None and not preset.disabled:
            state = self.hass.states.get(preset.entity_id)
            if state is not None and state.state != STATE_UNAVAILABLE:
                return list(dict.fromkeys(state.attributes.get(ATTR_OPTIONS, ())))
        saved_preset = self._existing_presets.get(light_id)
        return [saved_preset] if saved_preset is not None else []

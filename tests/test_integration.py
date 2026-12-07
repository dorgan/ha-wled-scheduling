"""Run the native config flow and scheduler against Home Assistant Core."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

try:
    from homeassistant import loader
    from wled import WLEDReleases
except ModuleNotFoundError as exc:
    if exc.name not in {"homeassistant", "wled"}:
        raise
    raise unittest.SkipTest("Home Assistant Core and its WLED client are required") from exc

from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components import http
from homeassistant.components.wled import coordinator
from homeassistant.config_entries import (
    ConfigEntries,
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigEntryState,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
)
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.wled_schedule import calendar as schedule_calendar, scheduler
from custom_components.wled_schedule.const import (
    CONF_END_EVENT,
    CONF_START_EVENT,
    DOMAIN,
    EVENT_AUTOMATION,
    EVENT_SUNSET,
    EVENT_TIME,
)

LIGHT = "light.roof_main"
PRESET = "select.roof_preset"
MAC = "001122334455"
CALENDAR = "calendar.wled_schedule"
PRESET_NAMES = ("Candy Cane", "Fireworks")


class FakeWLEDResponse:
    status = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, payload):
        self.payload = payload

    def __await__(self):
        return self.__aenter__().__await__()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def read(self):
        return (await self.text()).encode()

    async def text(self):
        return json.dumps(self.payload)


class FakeWLED:
    """Simulate WLED at its HTTP boundary, underneath the real WLED client."""

    def __init__(self, *, name="Roof", mac=MAC, presets=PRESET_NAMES):
        self.name = name
        self.mac = mac
        self.presets = presets
        self.on = False
        self.preset = -1
        self.segments = 2
        self.preset_expands_segments = False
        self.writes = []

    def state(self):
        return {
            "on": self.on,
            "ps": self.preset,
            "bri": 125,
            "nl": {},
            "lor": 0,
            "udpn": {},
            "seg": [
                {"id": index, "start": 50 * index, "stop": 50 * (index + 1), "on": True}
                for index in range(self.segments)
            ],
        }

    def request(self, method, url, *, data=None, **kwargs):
        if method == "GET" and url.path in {"/json", "/json/si"}:
            return FakeWLEDResponse(
                {
                    "info": {
                        "mac": self.mac,
                        "ver": "0.15.0",
                        "name": self.name,
                        "fs": {},
                        "leds": {"count": 100, "seglc": [1, 1]},
                    },
                    "state": self.state(),
                    "effects": ["Solid"],
                    "palettes": ["Default"],
                }
            )
        if method == "GET" and url.path == "/presets.json":
            return FakeWLEDResponse(
                {str(index): {"n": name} for index, name in enumerate(self.presets, 1)}
            )
        if method == "GET" and url.path in {"/json/cfg", "/json/fxdata"}:
            return FakeWLEDResponse({})
        if method == "GET" and url.path == "/json/effects":
            return FakeWLEDResponse(["Solid"])
        if method == "GET" and url.path == "/json/palettes":
            return FakeWLEDResponse(["Default"])
        if method == "POST" and url.path == "/json/state":
            body = json.loads(data) if data is not None else kwargs["json"]
            self.writes.append({key: value for key, value in body.items() if key != "v"})
            if "on" in body:
                self.on = body["on"]
                self.preset = -1
            if "ps" in body:
                self.preset = body["ps"]
                if self.preset_expands_segments:
                    self.segments = 2
            return FakeWLEDResponse(self.state())
        raise AssertionError(f"Unexpected WLED request {method} {url}")


class HomeAssistantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config_dir = self.enterContext(TemporaryDirectory())
        self.controller = FakeWLED()
        self.controllers = {"roof.invalid": self.controller}
        self.hass = None
        self.enterContext(
            patch.object(
                coordinator,
                "async_get_clientsession",
                return_value=SimpleNamespace(request=self.wled_request),
            )
        )
        self.enterContext(
            patch.object(
                WLEDReleases,
                "releases",
                return_value=SimpleNamespace(stable=None, beta=None, nightly=None),
            )
        )

    async def asyncTearDown(self):
        if self.hass is not None:
            await self.hass.async_stop(force=True)

    def wled_request(self, method, url, **kwargs):
        return self.controllers[url.host].request(method, url, **kwargs)

    async def add_controller(self, host, controller):
        self.controllers[host] = controller
        await self.hass.config_entries.async_add(
            ConfigEntry(
                domain="wled",
                unique_id=controller.mac,
                data={"host": host},
                options={},
                title=controller.name,
                version=1,
                minor_version=2,
                source=SOURCE_USER,
                discovery_keys={},
                subentries_data=(),
            )
        )

    async def start_home_assistant(self):
        hass = self.hass = HomeAssistant(self.config_dir)
        hass.config.skip_pip = True
        # Register the real calendar views without binding a network listener.
        self.http_views = {}
        hass.http = SimpleNamespace(
            register_view=lambda view: self.http_views.__setitem__(view.name, view),
            async_register_static_paths=AsyncMock(),
        )
        hass.config.components.add("http")
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await async_load_base_functionality(hass)
        if not hass.config_entries.async_entries("wled"):
            await self.add_controller("roof.invalid", self.controller)
        else:
            self.assertTrue(await async_setup_component(hass, DOMAIN, {}))
        await hass.async_start()
        await hass.async_block_till_done()
        self.wled_entry = hass.config_entries.async_entries("wled")[0]
        self.assertEqual(self.wled_entry.state, ConfigEntryState.LOADED)

    def use_test_clock(self, value):
        self.now = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
        self.enterContext(
            patch.object(
                scheduler,
                "dt_util",
                SimpleNamespace(
                    now=lambda: self.now,
                    utcnow=lambda: self.now,
                    as_utc=dt_util.as_utc,
                ),
            )
        )

    async def advance(self, value):
        self.now = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
        self.hass.bus.async_fire(EVENT_CORE_CONFIG_UPDATE)
        await self.hass.async_block_till_done()

    async def configure(
        self,
        timing,
        *,
        name="Holiday roof",
        light=LIGHT,
        date_type="holiday",
        entry=None,
        presets=PRESET_NAMES,
        events=None,
        controller_presets=None,
    ):
        context = {"source": SOURCE_USER}
        if entry is not None:
            context = {"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        manager = self.hass.config_entries.flow
        result = await manager.async_init(DOMAIN, context=context)
        self.assertEqual(result["step_id"], context["source"])
        events = events or {}
        lights = list(controller_presets) if controller_presets else [light]
        self.assertTrue(result["data_schema"].schema["light_entity_ids"].config["multiple"])
        result = await manager.async_configure(
            result["flow_id"],
            {"name": name, "light_entity_ids": lights, "date_type": date_type} | events,
        )
        self.assertEqual(result["step_id"], date_type)
        fields = result["data_schema"].schema
        self.assertEqual(
            "on_time" in fields, events.get(CONF_START_EVENT, EVENT_TIME) == EVENT_TIME
        )
        self.assertEqual(
            "off_time" in fields, events.get(CONF_END_EVENT, EVENT_TIME) == EVENT_TIME
        )
        if date_type == "default":
            self.assertTrue({"holiday", "start_date", "end_date"}.isdisjoint(fields))
        if controller_presets:
            self.assertNotIn("preset", fields)
        else:
            self.assertCountEqual(fields["preset"].config["options"], presets)
        result = await manager.async_configure(result["flow_id"], timing)
        if controller_presets:
            for controller, preset in controller_presets.values():
                self.assertEqual(result["step_id"], "preset")
                self.assertIn(controller.name, result["description_placeholders"]["controller"])
                self.assertCountEqual(
                    result["data_schema"].schema["preset"].config["options"], controller.presets
                )
                result = await manager.async_configure(result["flow_id"], {"preset": preset})
        await self.hass.async_block_till_done()
        if entry is not None:
            self.assertEqual(result["type"], FlowResultType.ABORT)
            self.assertEqual(result["reason"], "reconfigure_successful")
            return self.hass.config_entries.async_get_entry(entry.entry_id)
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(result["result"].state, ConfigEntryState.LOADED)
        return result["result"]

    async def calendar_events(self, start, end):
        result = await self.hass.services.async_call(
            "calendar",
            "get_events",
            {"entity_id": CALENDAR, "start_date_time": start, "end_date_time": end},
            blocking=True,
            return_response=True,
        )
        return result[CALENDAR]["events"]

    async def test_sunset_reconfiguration_updates_calendar_and_nested_presets(self):
        self.use_test_clock("2030-12-20T22:00:00")
        tracker = self.enterContext(
            patch.object(
                scheduler,
                "async_track_point_in_utc_time",
                wraps=scheduler.async_track_point_in_utc_time,
            )
        )
        await self.start_home_assistant()
        zone = ZoneInfo("America/Los_Angeles")
        self.addCleanup(dt_util.set_default_time_zone, dt_util.DEFAULT_TIME_ZONE)
        await self.hass.config.async_update(
            latitude=34.05, longitude=-118.25, time_zone=zone.key
        )
        local_day = datetime(2030, 12, 20, tzinfo=zone)
        sunset = get_astral_event_date(self.hass, EVENT_SUNSET, local_day.date())
        self.assertIsNotNone(sunset)
        self.assertNotEqual(sunset.date(), local_day.date())
        start = self.now.isoformat()
        end = (local_day + timedelta(days=1)).astimezone(timezone.utc).isoformat()
        winter = {
            "holiday": "thanksgiving",
            "start_offset": 1,
            "end_holiday": "new_years_eve",
            "preset": "Candy Cane",
            "off_time": "23:00:00",
        }
        # Older entries stored a single controller at the top level and fixed times.
        registry = er.async_get(self.hass)
        entry = ConfigEntry(
            domain=DOMAIN,
            unique_id=None,
            data=winter
            | {
                "name": "Winter",
                "date_type": "holiday",
                "on_time": "16:00:00",
                "light_entity_id": LIGHT,
                "light_registry_id": registry.async_get(LIGHT).id,
                "preset_entity_id": PRESET,
                "preset_registry_id": registry.async_get(PRESET).id,
            },
            options={},
            title="Winter",
            version=1,
            minor_version=1,
            source=SOURCE_USER,
            discovery_keys={},
            subentries_data=(),
        )
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        events = await self.calendar_events(start, end)
        fixed_start = local_day.replace(hour=16).astimezone(timezone.utc)
        self.assertEqual(events[0]["start"], fixed_start.isoformat())

        updated = await self.configure(
            winter, entry=entry, name="Winter", events={CONF_START_EVENT: EVENT_SUNSET}
        )
        self.assertEqual(updated.entry_id, entry.entry_id)
        self.assertEqual(updated.data[CONF_START_EVENT], EVENT_SUNSET)
        self.assertNotIn("on_time", updated.data)
        self.assertEqual(
            [(target["light_entity_id"], target["preset"]) for target in updated.data["targets"]],
            [(LIGHT, "Candy Cane")],
        )
        await self.configure(
            {
                "start_date": local_day.date().isoformat(),
                "preset": "Fireworks",
                "on_time": "19:00:00",
                "off_time": "21:00:00",
            },
            date_type="once",
            name="Evening overlay",
        )
        overlay_start, overlay_end, winter_end = (
            local_day.replace(hour=hour).astimezone(timezone.utc)
            for hour in (19, 21, 23)
        )
        events = await self.calendar_events(start, end)
        self.assertEqual(
            [(event["summary"], event["start"], event["end"]) for event in events],
            [
                ("Roof · Candy Cane", sunset.isoformat(), overlay_start.isoformat()),
                ("Roof · Fireworks", overlay_start.isoformat(), overlay_end.isoformat()),
                ("Roof · Candy Cane", overlay_end.isoformat(), winter_end.isoformat()),
            ],
        )
        await self.advance((sunset - timedelta(seconds=1)).isoformat())
        self.assertEqual(self.controller.writes, [])
        for transition in (sunset, overlay_start, overlay_end, winter_end):
            self.assertEqual(tracker.call_args.args[-1], transition)
            await self.advance(transition.isoformat())
        self.assertEqual(
            self.controller.writes, [{"on": True}, {"ps": 1}, {"ps": 2}, {"ps": 1}, {"on": False}]
        )

    async def test_home_assistant_automation_controls_a_date_limited_schedule(self):
        self.use_test_clock("2030-12-24T18:00:00")
        await self.start_home_assistant()
        entry = await self.configure(
            {"start_date": "2030-12-25", "preset": "Fireworks", "off_time": "23:00:00"},
            date_type="once",
            name="Event lights",
            events={CONF_START_EVENT: EVENT_AUTOMATION},
        )
        self.assertNotIn("on_time", entry.data)
        data = {"entry_id": entry.entry_id}
        event_type = "test_wled_lights_event"
        self.assertTrue(
            await async_setup_component(
                self.hass,
                "automation",
                {
                    "automation": [
                        {
                            "id": "test_wled_event",
                            "alias": "Start event lights",
                            "triggers": [{"trigger": "event", "event_type": event_type}],
                            "actions": [{"action": f"{DOMAIN}.activate", "data": data}],
                        }
                    ]
                },
            )
        )
        await self.hass.async_block_till_done()
        await self.hass.services.async_call(DOMAIN, "activate", data, blocking=True)
        await self.hass.async_block_till_done()
        self.assertEqual(self.controller.writes, [])
        start = "2030-12-25T00:00:00+00:00"
        end = "2030-12-26T00:00:00+00:00"
        self.assertEqual(await self.calendar_events(start, end), [])

        await self.advance("2030-12-25T18:00:00")
        self.hass.bus.async_fire(event_type)
        await self.hass.async_block_till_done()
        self.assertEqual(self.controller.writes, [{"on": True}, {"ps": 2}])
        events = await self.calendar_events(start, end)
        self.assertEqual(
            [(event["summary"], event["start"], event["end"]) for event in events],
            [("Roof · Fireworks", "2030-12-25T18:00:00+00:00", "2030-12-25T23:00:00+00:00")],
        )

        await self.advance("2030-12-25T19:00:00")
        await self.hass.async_stop()
        self.hass = None
        await self.start_home_assistant()
        self.assertTrue(self.controller.on)
        self.assertNotIn({"on": False}, self.controller.writes)
        self.assertEqual(await self.calendar_events(start, end), events)
        writes_after_restart = len(self.controller.writes)

        await self.hass.services.async_call(DOMAIN, "deactivate", data, blocking=True)
        await self.hass.async_block_till_done()
        self.assertEqual(self.controller.writes[-1], {"on": False})

        await self.advance("2030-12-25T20:00:00")
        await self.hass.services.async_call(DOMAIN, "activate", data, blocking=True)
        await self.hass.async_block_till_done()
        await self.advance("2030-12-25T23:00:00")
        self.assertEqual(
            self.controller.writes[writes_after_restart:],
            [{"on": False}, {"on": True}, {"ps": 2}, {"on": False}],
        )

    async def test_dashboard_calendar_shows_effective_presets_for_each_controller(self):
        self.use_test_clock("2030-12-20T17:00:00")
        self.controller.presets = ("Winter", "Hanukkah")
        await self.start_home_assistant()
        patio = FakeWLED(name="Patio", mac="001122334466")
        await self.add_controller("patio.invalid", patio)
        await self.hass.async_block_till_done()
        await self.configure(
            {
                "holiday": "hanukkah",
                "preset": "Hanukkah",
                "on_time": "19:00:00",
                "off_time": "21:00:00",
            },
            name="Hanukkah lights",
            presets=self.controller.presets,
        )
        await self.configure(
            {
                "holiday": "thanksgiving",
                "start_offset": 1,
                "end_holiday": "new_years_eve",
                "preset": "Winter",
                "on_time": "17:30:00",
                "off_time": "01:00:00",
            },
            name="Winter lights",
            presets=self.controller.presets,
        )
        await self.configure(
            {
                "start_date": "2030-12-20",
                "preset": "Candy Cane",
                "on_time": "20:00:00",
                "off_time": "21:30:00",
            },
            name="Patio schedule",
            light="light.patio_main",
            date_type="once",
        )

        start = "2030-12-20T18:00:00+00:00"
        end = "2030-12-21T00:00:00+00:00"
        events = await self.calendar_events(start, end)
        self.assertEqual(
            [(event["summary"], event["start"], event["end"]) for event in events],
            [
                (
                    "Roof · Winter",
                    "2030-12-20T17:30:00+00:00",
                    "2030-12-20T19:00:00+00:00",
                ),
                (
                    "Roof · Hanukkah",
                    "2030-12-20T19:00:00+00:00",
                    "2030-12-20T21:00:00+00:00",
                ),
                (
                    "Patio · Candy Cane",
                    "2030-12-20T20:00:00+00:00",
                    "2030-12-20T21:30:00+00:00",
                ),
                (
                    "Roof · Winter",
                    "2030-12-20T21:00:00+00:00",
                    "2030-12-21T01:00:00+00:00",
                ),
            ],
        )
        self.assertEqual(
            [event["description"] for event in events],
            ["Winter lights", "Hanukkah lights", "Patio schedule", "Winter lights"],
        )

        request = MagicMock(query={"start": start, "end": end}, app={http.KEY_HASS: self.hass})
        request.__getitem__.side_effect = {
            http.KEY_HASS_USER: SimpleNamespace(
                permissions=SimpleNamespace(
                    check_entity=lambda entity_id, _: entity_id == CALENDAR
                )
            )
        }.__getitem__
        response = await self.http_views["api:calendars:calendar"].get(request, CALENDAR)
        self.assertEqual(response.status, 200)
        dashboard_events = json.loads(response.text)
        self.assertEqual(
            [(e["summary"], e["start"]["dateTime"], e["end"]["dateTime"]) for e in dashboard_events],
            [(e["summary"], e["start"], e["end"]) for e in events],
        )
        self.assertEqual(self.controller.writes, [])
        self.assertEqual(patio.writes, [])

        for time in (
            "2030-12-20T17:30:00",
            "2030-12-20T19:00:00",
            "2030-12-20T20:00:00",
            "2030-12-20T21:00:00",
            "2030-12-20T21:30:00",
            "2030-12-21T01:00:00",
        ):
            await self.advance(time)
        self.assertEqual(
            self.controller.writes, [{"on": True}, {"ps": 1}, {"ps": 2}, {"ps": 1}, {"on": False}]
        )
        self.assertEqual(patio.writes, [{"on": True}, {"ps": 1}, {"on": False}])

    async def test_holiday_uses_each_controllers_preset_and_then_resumes_daily_defaults(self):
        self.use_test_clock("2030-12-24T17:00:00")
        self.enterContext(
            patch.object(schedule_calendar, "dt_util", SimpleNamespace(now=lambda: self.now))
        )
        tracker = self.enterContext(
            patch.object(scheduler, "async_track_point_in_utc_time", return_value=lambda: None)
        )
        roof = self.controller
        roof.presets = ("Warm White", "Candy Cane")
        patio = FakeWLED(name="Patio", mac="001122334466", presets=("Icy Blue", "Soft White"))
        patio_light = "light.patio_main"
        await self.start_home_assistant()
        await self.add_controller("patio.invalid", patio)
        await self.hass.async_block_till_done()

        await self.configure(
            {"on_time": "19:30:00", "off_time": "22:00:00"},
            date_type="default",
            name="Everyday lights",
            controller_presets={LIGHT: (roof, "Warm White"), patio_light: (patio, "Soft White")},
        )
        self.assertNotIn("message", self.hass.states.get(CALENDAR).attributes)
        holiday = {"on_time": "19:00:00", "off_time": "21:00:00"}
        await self.configure(
            holiday | {"holiday": "christmas_eve", "preset": "Candy Cane", "on_time": "20:00:00"},
            name="Christmas Eve roof",
            presets=roof.presets,
        )
        entry = await self.configure(
            holiday | {"holiday": "christmas"},
            name="Christmas",
            controller_presets={LIGHT: (roof, "Candy Cane"), patio_light: (patio, "Icy Blue")},
        )
        self.assertEqual(
            [(target["light_entity_id"], target["preset"]) for target in entry.data["targets"]],
            [(LIGHT, "Candy Cane"), (patio_light, "Icy Blue")],
        )

        events = await self.calendar_events("2030-12-24T00:00:00+00:00", "2030-12-27T00:00:00+00:00")
        self.assertCountEqual(
            [(event["summary"], event["start"], event["end"]) for event in events],
            [
                ("Roof · Candy Cane", "2030-12-24T20:00:00+00:00", "2030-12-24T21:00:00+00:00"),
                ("Roof · Candy Cane", "2030-12-25T19:00:00+00:00", "2030-12-25T21:00:00+00:00"),
                ("Patio · Icy Blue", "2030-12-25T19:00:00+00:00", "2030-12-25T21:00:00+00:00"),
            ],
        )

        for value, roof_preset, patio_preset in (
            ("2030-12-24T19:30:00", 1, 2),
            ("2030-12-24T20:00:00", 2, 2),
            ("2030-12-24T21:00:00", 1, 2),
            ("2030-12-24T22:00:00", None, None),
            ("2030-12-25T19:00:00", 2, 1),
            ("2030-12-25T19:30:00", 2, 1),
            ("2030-12-25T21:00:00", 1, 2),
            ("2030-12-25T22:00:00", None, None),
            ("2030-12-26T19:30:00", 1, 2),
            ("2030-12-26T22:00:00", None, None),
        ):
            with self.subTest(transition=value):
                self.now = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
                _, callback, scheduled = tracker.call_args.args
                self.assertEqual(scheduled, self.now)
                callback(scheduled)
                await self.hass.async_block_till_done()
                self.assertEqual(roof.preset if roof.on else None, roof_preset)
                self.assertEqual(patio.preset if patio.on else None, patio_preset)
                if value == "2030-12-24T19:30:00":
                    self.assertEqual(
                        self.hass.states.get(CALENDAR).attributes["message"], "Roof · Candy Cane"
                    )

    async def test_calendar_reflects_schedule_edits_and_disabled_entries(self):
        self.use_test_clock("2030-12-25T17:00:00")
        await self.start_home_assistant()
        timing = {
            "holiday": "christmas",
            "preset": "Candy Cane",
            "on_time": "18:00:00",
            "off_time": "23:00:00",
        }
        entry = await self.configure(timing)
        start = "2030-12-25T17:00:00+00:00"
        end = "2030-12-26T00:00:00+00:00"
        self.assertEqual(
            [event["summary"] for event in await self.calendar_events(start, end)],
            ["Roof · Candy Cane"],
        )

        await self.configure(
            timing | {"preset": "Fireworks"}, name="Updated schedule", entry=entry
        )
        self.assertEqual(
            [event["summary"] for event in await self.calendar_events(start, end)],
            ["Roof · Fireworks"],
        )

        await self.hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
        await self.hass.async_block_till_done()
        self.assertEqual(await self.calendar_events(start, end), [])

        await self.hass.config_entries.async_set_disabled_by(entry.entry_id, None)
        await self.hass.async_block_till_done()
        self.assertEqual(
            [event["summary"] for event in await self.calendar_events(start, end)],
            ["Roof · Fireworks"],
        )

        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertEqual(await self.calendar_events(start, end), [])
        self.assertEqual(self.controller.writes, [])

    async def test_lovelace_calendar_resource_is_served_once_for_all_schedules(self):
        self.use_test_clock("2030-12-24T17:00:00")
        await self.start_home_assistant()
        timing = {"preset": "Candy Cane", "on_time": "18:00:00", "off_time": "23:00:00"}
        await self.configure(timing | {"holiday": "christmas"}, name="Christmas")
        await self.configure(timing | {"holiday": "christmas_eve"}, name="Christmas Eve")

        register = self.hass.http.async_register_static_paths
        register.assert_awaited_once()
        (resource,) = register.await_args.args[0]
        self.assertEqual(resource.url_path, "/wled_schedule/frontend/wled-schedule-calendar.js")
        self.assertTrue(Path(resource.path).is_file())

    async def test_calendar_subscription_pushes_schedule_edits(self):
        self.use_test_clock("2030-12-25T17:00:00")
        await self.start_home_assistant()
        timing = {
            "holiday": "christmas",
            "preset": "Candy Cane",
            "on_time": "18:00:00",
            "off_time": "23:00:00",
        }
        entry = await self.configure(timing)
        subscription = self.hass.data["websocket_api"].get("calendar/event/subscribe")
        if subscription is None:
            self.skipTest("This Core version reads dashboard events over HTTP")

        messages = asyncio.Queue()
        connection = SimpleNamespace(
            user=SimpleNamespace(
                permissions=SimpleNamespace(check_entity=lambda entity_id, _: entity_id == CALENDAR)
            ),
            subscriptions={},
            send_result=lambda _: None,
            send_message=messages.put_nowait,
        )
        subscribe, _ = subscription
        subscribe(
            self.hass,
            connection,
            {
                "id": 1,
                "entity_id": CALENDAR,
                "start": datetime(2030, 12, 25, 17, tzinfo=timezone.utc),
                "end": datetime(2030, 12, 26, tzinfo=timezone.utc),
            },
        )
        try:
            initial = await asyncio.wait_for(messages.get(), 2)
            self.assertEqual(initial["event"]["events"][0]["summary"], "Roof · Candy Cane")
            await self.configure(timing | {"preset": "Fireworks"}, entry=entry)
            updated = await asyncio.wait_for(messages.get(), 2)
            self.assertEqual(updated["event"]["events"][0]["summary"], "Roof · Fireworks")
        finally:
            if unsubscribe := connection.subscriptions.get(1):
                unsubscribe()

    async def test_overlap_reconfigure_and_manual_control(self):
        self.use_test_clock("2030-12-25T17:00:00")
        await self.start_home_assistant()
        timing = {
            "holiday": "christmas",
            "preset": "Candy Cane",
            "on_time": "18:00:00",
            "off_time": "23:00:00",
        }
        entry = await self.configure(timing)
        self.assertEqual(self.controller.writes, [])
        await self.advance("2030-12-25T18:00:00")
        self.assertEqual(self.controller.writes, [{"on": True}, {"ps": 1}])
        self.assertEqual(self.hass.states.get(PRESET).state, "Candy Cane")
        await self.configure(
            {
                "start_date": "12-25",
                "preset": "Fireworks",
                "on_time": "19:00:00",
                "off_time": "21:00:00",
            },
            date_type="annual",
            name="Evening overlay",
        )
        await self.advance("2030-12-25T19:00:00")
        await self.advance("2030-12-25T21:00:00")
        self.assertEqual(
            self.controller.writes, [{"on": True}, {"ps": 1}, {"ps": 2}, {"ps": 1}]
        )

        updated = await self.configure(
            timing | {"preset": "Fireworks"}, name="New title", entry=entry
        )
        self.assertEqual(updated.entry_id, entry.entry_id)
        self.assertEqual(updated.title, "New title")
        self.assertEqual(self.controller.writes[-1], {"ps": 2})
        self.assertEqual(len(self.controller.writes), 5)

        await self.hass.services.async_call(
            "light", "turn_off", {"entity_id": LIGHT}, blocking=True
        )
        await self.advance("2030-12-25T22:00:00")
        self.assertEqual(len(self.controller.writes), 6)
        self.assertFalse(self.controller.on)
        await self.advance("2030-12-25T23:00:00")
        self.assertFalse(self.controller.on)
        await self.hass.services.async_call(
            "light", "turn_on", {"entity_id": LIGHT}, blocking=True
        )
        await self.advance("2030-12-26T01:00:00")
        self.assertEqual(self.controller.writes[-1], {"on": True})

    async def test_hanukkah_config_flow_schedules_eight_nights_across_new_year(self):
        self.use_test_clock("2035-12-24T18:00:00")
        await self.start_home_assistant()
        entry = await self.configure(
            {
                "holiday": "hanukkah",
                "preset": "Fireworks",
                "on_time": "18:00:00",
                "off_time": "01:00:00",
            }
        )
        self.assertEqual(entry.data["start_offset"], 0)
        self.assertEqual(entry.data["end_offset"], 0)
        self.assertEqual(self.controller.writes, [])

        # https://www.hebcal.com/holidays/chanukah-2035
        first_night = datetime(2035, 12, 25, 18, tzinfo=timezone.utc)
        for day in range(8):
            on_time = first_night + timedelta(days=day)
            await self.advance(on_time.isoformat())
            self.assertEqual(self.hass.states.get(PRESET).state, "Fireworks")
            await self.advance((on_time + timedelta(hours=7)).isoformat())
            self.assertFalse(self.controller.on)

        await self.advance((first_night + timedelta(days=8)).isoformat())
        self.assertEqual(
            self.controller.writes, [{"on": True}, {"ps": 2}, {"on": False}] * 8
        )

    async def test_hanukkah_overrides_a_christmas_season_on_the_same_controller(self):
        self.use_test_clock("2030-11-28T18:00:00")
        await self.start_home_assistant()
        await self.configure(
            {
                "holiday": "hanukkah",
                "preset": "Fireworks",
                "on_time": "17:30:00",
                "off_time": "22:00:00",
            },
            name="Hanukkah",
        )
        season = await self.configure(
            {
                "holiday": "thanksgiving",
                "start_offset": 1,
                "end_holiday": "new_years_eve",
                "preset": "Candy Cane",
                "on_time": "18:00:00",
                "off_time": "23:30:00",
            },
            name="Christmas season",
        )
        self.assertEqual(season.data["end_holiday"], "new_years_eve")
        self.assertEqual(self.controller.writes, [])

        await self.advance("2030-11-29T18:00:00")
        await self.advance("2030-11-29T23:30:00")
        self.assertEqual(self.controller.writes, [{"on": True}, {"ps": 1}, {"on": False}])

        for day in (20, 21, 27):
            start = len(self.controller.writes)
            await self.advance(f"2030-12-{day}T17:30:00")
            await self.advance(f"2030-12-{day}T18:00:00")
            self.assertEqual(self.controller.writes[start:], [{"on": True}, {"ps": 2}])

            await self.advance(f"2030-12-{day}T22:00:00")
            self.assertEqual(self.hass.states.get(PRESET).state, "Candy Cane")
            self.assertTrue(self.controller.on)
            self.assertEqual(self.controller.writes[start + 2 :], [{"ps": 1}])
            await self.advance(f"2030-12-{day}T23:30:00")
            self.assertFalse(self.controller.on)

        for day in (28, 31):
            await self.advance(f"2030-12-{day}T18:00:00")
            self.assertEqual(self.hass.states.get(PRESET).state, "Candy Cane")
            await self.advance(f"2030-12-{day}T23:30:00")
            self.assertFalse(self.controller.on)

        start = len(self.controller.writes)
        await self.advance("2031-01-01T18:00:00")
        self.assertEqual(len(self.controller.writes), start)

    async def test_restart_shuts_off_after_a_missed_transition_and_entity_rename(self):
        self.use_test_clock("2030-12-25T19:00:00")
        await self.start_home_assistant()
        await self.configure(
            {
                "holiday": "christmas",
                "preset": "Candy Cane",
                "on_time": "18:00:00",
                "off_time": "23:00:00",
            }
        )
        self.assertTrue(self.controller.on)
        er.async_get(self.hass).async_update_entity(LIGHT, new_entity_id="light.renamed_roof")
        await self.hass.async_block_till_done()
        await self.hass.async_stop()
        self.hass = None
        self.assertTrue(self.controller.on)

        self.now = datetime(2030, 12, 26, tzinfo=timezone.utc)
        await self.start_home_assistant()
        self.assertEqual(self.hass.states.get("light.renamed_roof").state, "off")
        self.assertEqual(self.controller.writes, [{"on": True}, {"ps": 1}, {"on": False}])

    async def test_timers_retry_unavailable_light_and_then_turn_it_off(self):
        await self.start_home_assistant()
        self.enterContext(
            patch.object(scheduler, "_RETRY_INTERVAL", timedelta(milliseconds=80))
        )
        starts = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=3)
        ends = starts + timedelta(seconds=2)
        await self.configure(
            {
                "start_date": starts.date().isoformat(),
                "preset": "Fireworks",
                "on_time": starts.time().isoformat(),
                "off_time": ends.time().isoformat(),
            },
            date_type="once",
        )
        self.hass.states.async_set(LIGHT, STATE_UNAVAILABLE)
        with self.assertLogs(scheduler.__name__, "WARNING") as logs:
            async with asyncio.timeout(8):
                while not logs.records:
                    await asyncio.sleep(0.02)
        self.assertIn("unavailable", logs.output[0])
        self.assertEqual(self.controller.writes, [])
        await self.wled_entry.runtime_data.async_refresh()
        async with asyncio.timeout(8):
            while len(self.controller.writes) < 3:
                await asyncio.sleep(0.02)
        self.assertEqual(self.controller.writes, [{"on": True}, {"ps": 2}, {"on": False}])
        self.assertFalse(self.controller.on)

    async def test_preset_can_add_segments_before_controller_shutdown(self):
        self.use_test_clock("2030-12-25T19:00:00")
        self.controller.segments = 1
        self.controller.preset_expands_segments = True
        await self.start_home_assistant()
        self.assertIsNone(self.hass.states.get(LIGHT))
        await self.configure(
            {
                "holiday": "christmas",
                "preset": "Candy Cane",
                "on_time": "18:00:00",
                "off_time": "23:00:00",
            },
            light="light.roof",
        )
        self.assertTrue(self.controller.on)
        self.assertEqual(self.hass.states.get(LIGHT).state, "on")
        await self.advance("2030-12-25T23:00:00")
        self.assertEqual(
            self.controller.writes,
            [{"seg": [{"id": 0, "on": True}]}, {"on": True}, {"ps": 1}, {"on": False}],
        )
        self.assertFalse(self.controller.on)

    async def test_disabled_master_does_not_fall_back_to_one_enabled_segment(self):
        self.use_test_clock("2030-12-25T17:00:00")
        await self.start_home_assistant()
        await self.configure(
            {
                "holiday": "christmas",
                "preset": "Candy Cane",
                "on_time": "18:00:00",
                "off_time": "23:00:00",
            }
        )
        registry = er.async_get(self.hass)
        for entity_id in (LIGHT, "light.roof_segment_1"):
            registry.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get("light.roof").state, "on")
        self.assertIsNone(self.hass.states.get(LIGHT))
        with self.assertLogs(scheduler.__name__, "WARNING"):
            await self.advance("2030-12-25T18:00:00")
        self.assertEqual(self.controller.writes, [])
        result = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "no_wled_lights")

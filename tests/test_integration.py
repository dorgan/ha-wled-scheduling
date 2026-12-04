"""Run the native config flow and scheduler against Home Assistant Core."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    from homeassistant import loader
    from wled import WLEDReleases
except ModuleNotFoundError as exc:
    if exc.name not in {"homeassistant", "wled"}:
        raise
    raise unittest.SkipTest("Home Assistant Core and its WLED client are required") from exc

from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components.wled import coordinator
from homeassistant.config_entries import (
    ConfigEntries,
    ConfigEntry,
    ConfigEntryState,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
)
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.wled_schedule import scheduler
from custom_components.wled_schedule.const import DOMAIN

LIGHT = "light.roof_main"
PRESET = "select.roof_preset"
MAC = "001122334455"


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

    def __init__(self):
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
                        "mac": MAC,
                        "ver": "0.15.0",
                        "name": "Roof",
                        "fs": {},
                        "leds": {"count": 100, "seglc": [1, 1]},
                    },
                    "state": self.state(),
                    "effects": ["Solid"],
                    "palettes": ["Default"],
                }
            )
        if method == "GET" and url.path == "/presets.json":
            return FakeWLEDResponse({"1": {"n": "Candy Cane"}, "2": {"n": "Fireworks"}})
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
        self.hass = None
        self.enterContext(
            patch.object(
                coordinator,
                "async_get_clientsession",
                return_value=SimpleNamespace(request=self.controller.request),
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

    async def start_home_assistant(self):
        hass = self.hass = HomeAssistant(self.config_dir)
        hass.config.skip_pip = True
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await async_load_base_functionality(hass)
        if not hass.config_entries.async_entries("wled"):
            await hass.config_entries.async_add(
                ConfigEntry(
                    domain="wled",
                    unique_id=MAC,
                    data={"host": "roof.invalid"},
                    options={},
                    title="Roof",
                    version=1,
                    minor_version=2,
                    source=SOURCE_USER,
                    discovery_keys={},
                    subentries_data=(),
                )
            )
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
        self, timing, *, name="Holiday roof", light=LIGHT, date_type="holiday", entry=None
    ):
        context = {"source": SOURCE_USER}
        if entry is not None:
            context = {"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        manager = self.hass.config_entries.flow
        result = await manager.async_init(DOMAIN, context=context)
        self.assertEqual(result["step_id"], context["source"])
        result = await manager.async_configure(
            result["flow_id"], {"name": name, "light_entity_id": light, "date_type": date_type}
        )
        self.assertEqual(result["step_id"], date_type)
        preset_options = result["data_schema"].schema["preset"].config["options"]
        self.assertEqual(preset_options, ["Candy Cane", "Fireworks"])
        result = await manager.async_configure(result["flow_id"], timing)
        await self.hass.async_block_till_done()
        if entry is not None:
            self.assertEqual(result["type"], FlowResultType.ABORT)
            self.assertEqual(result["reason"], "reconfigure_successful")
            return self.hass.config_entries.async_get_entry(entry.entry_id)
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(result["result"].state, ConfigEntryState.LOADED)
        return result["result"]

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

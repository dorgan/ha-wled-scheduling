"""Exercise the scheduler's calendar and timezone rules without devices."""

import unittest
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from custom_components.wled_schedule.schedule import LightTarget, Schedule, ScheduleValidationError

ZONE = ZoneInfo("America/New_York")


def local(value):
    return datetime.fromisoformat(value).replace(tzinfo=ZONE)


def schedule(**values):
    data = {
        "name": "Roof lights",
        "light_entity_id": "light.roof",
        "preset_entity_id": "select.roof_preset",
        "preset": "Holiday Chase",
        "date_type": "holiday",
        "holiday": "christmas",
        "on_time": "17:30",
        "off_time": "22:15:30",
    }
    return Schedule.from_data({**data, **values})


class ScheduleTests(unittest.TestCase):
    def test_default_schedule_runs_every_day_across_the_new_year(self):
        rule = schedule(date_type="default", off_time="01:30")
        self.assertTrue(rule.is_default)
        self.assertFalse(schedule().is_default)
        window = rule.active_window(local("2027-01-01T01:00"))
        self.assertEqual(window.start, local("2026-12-31T17:30"))
        self.assertEqual(window.end, local("2027-01-01T01:30"))
        self.assertEqual(
            rule.next_transition(local("2027-01-01T01:30")), local("2027-01-01T17:30")
        )

    def test_schedule_reads_distinct_controller_presets_with_stable_registry_ids(self):
        roof = {
            "light_entity_id": "light.roof",
            "light_registry_id": "roof-light",
            "preset_entity_id": "select.roof_preset",
            "preset_registry_id": "roof-select",
            "preset": " Winter chase ",
        }
        garden = {
            "light_entity_id": "light.garden",
            "preset_entity_id": "select.garden_preset",
            "preset": "Winter twinkle",
        }
        rule = schedule(targets=[roof, garden])
        self.assertEqual(
            rule.targets,
            (
                LightTarget("roof-light", "roof-select", " Winter chase "),
                LightTarget("light.garden", "select.garden_preset", "Winter twinkle"),
            ),
        )
        with self.assertRaises(ScheduleValidationError):
            schedule(targets=[roof, roof])
        with self.assertRaises(ScheduleValidationError):
            schedule(targets=[])

    def test_fixed_holidays_and_weekday_rules(self):
        holidays = {
            "valentines_day": "2027-02-14",
            "memorial_day": "2027-05-31",
            "independence_day": "2027-07-04",
            "labor_day": "2027-09-06",
            "thanksgiving": "2027-11-25",
            "christmas": "2027-12-25",
            "new_years_eve": "2027-12-31",
        }
        for holiday, day in holidays.items():
            with self.subTest(holiday=holiday):
                rule = schedule(holiday=holiday)
                self.assertIsNotNone(rule.active_window(local(f"{day}T17:30")))
                self.assertIsNone(rule.active_window(local(f"{day}T22:15:30")))
        memorial_day = schedule(holiday="memorial_day")
        self.assertIsNotNone(memorial_day.active_window(local("2028-05-29T19:00")))
        self.assertIsNone(memorial_day.active_window(local("2028-05-31T19:00")))

    def test_holiday_offsets_cross_the_year_and_use_daily_windows(self):
        rule = schedule(start_offset=-1.0, end_offset=7.0)
        self.assertIsNotNone(rule.active_window(local("2026-12-24T19:00")))
        self.assertIsNone(rule.active_window(local("2026-12-25T12:00")))
        self.assertIsNotNone(rule.active_window(local("2027-01-01T19:00")))
        self.assertIsNone(rule.active_window(local("2027-01-02T19:00")))

    def test_hanukkah_follows_the_first_candle_and_lasts_eight_nights(self):
        rule = schedule(holiday="hanukkah")
        # First candle dates from https://www.hebcal.com/holidays/chanukah.
        for date in ("2024-12-25", "2025-12-14", "2026-12-04", "2027-12-24"):
            with self.subTest(date=date):
                first = local(f"{date}T17:30")
                self.assertEqual(rule.next_transition(first - timedelta(days=1)), first)
                for night in range(8):
                    start = first + timedelta(days=night)
                    window = rule.active_window(start)
                    self.assertIsNotNone(window)
                    self.assertEqual(window.start, start)
                    self.assertEqual(window.span_days, 8)
                self.assertIsNone(rule.active_window(first + timedelta(days=8)))

    def test_hanukkah_offsets_trim_the_first_and_last_nights(self):
        rule = schedule(holiday="hanukkah", start_offset=2, end_offset=-2)
        self.assertIsNone(rule.active_window(local("2026-12-05T18:00")))
        self.assertEqual(rule.active_window(local("2026-12-06T18:00")).span_days, 4)
        self.assertIsNotNone(rule.active_window(local("2026-12-09T18:00")))
        self.assertIsNone(rule.active_window(local("2026-12-10T18:00")))

    def test_thanksgiving_to_new_years_eve_moves_each_year(self):
        rule = schedule(holiday="thanksgiving", start_offset=1, end_holiday="new_years_eve")
        for year, first, days in ((2026, 27, 35), (2027, 26, 36)):
            with self.subTest(year=year):
                start = local(f"{year}-11-{first}T17:30")
                self.assertEqual(rule.next_transition(start - timedelta(days=1)), start)
                self.assertEqual(rule.active_window(start).span_days, days)
                self.assertIsNotNone(rule.active_window(local(f"{year}-12-31T19:00")))
                self.assertIsNone(rule.active_window(local(f"{year + 1}-01-01T19:00")))

    def test_holiday_range_finds_end_holiday_in_the_following_year(self):
        rule = schedule(holiday="christmas", end_holiday="new_years_day", end_offset=1)
        window = rule.active_window(local("2027-01-02T19:00"))
        self.assertIsNotNone(window)
        self.assertEqual(window.span_days, 9)
        self.assertIsNone(rule.active_window(local("2027-01-03T19:00")))

    def test_one_time_range_turns_off_after_midnight_on_its_last_day(self):
        rule = schedule(
            date_type="once",
            start_date="2026-12-30",
            end_date="2026-12-31",
            off_time="01:30",
        )
        self.assertIsNone(rule.active_window(local("2026-12-30T01:00")))
        window = rule.active_window(local("2027-01-01T01:00"))
        self.assertIsNotNone(window)
        self.assertEqual(window.start, local("2026-12-31T17:30"))
        self.assertEqual(window.end, local("2027-01-01T01:30"))
        self.assertIsNone(rule.active_window(local("2027-01-01T01:30")))
        self.assertIsNone(rule.next_transition(local("2027-01-01T01:30")))

    def test_annual_range_wraps_and_recurs(self):
        rule = schedule(date_type="annual", start_date="12-27", end_date="01-02")
        for day in ("2026-12-27", "2027-01-02", "2027-12-27", "2028-01-02"):
            self.assertIsNotNone(rule.active_window(local(f"{day}T20:00")))
        self.assertIsNone(rule.active_window(local("2028-01-03T20:00")))

    def test_leap_day_skips_non_leap_years_and_finds_next_occurrence(self):
        rule = schedule(date_type="annual", start_date="02-29")
        self.assertIsNone(rule.active_window(local("2027-02-28T19:00")))
        self.assertIsNotNone(rule.active_window(local("2028-02-29T19:00")))
        self.assertEqual(
            rule.next_transition(local("2096-02-29T23:00")),
            local("2104-02-29T17:30"),
        )

    def test_next_transition_returns_exact_time_and_excludes_now(self):
        rule = schedule(date_type="once", start_date="2026-12-25", on_time="17:30:22")
        self.assertEqual(
            rule.next_transition(local("2026-12-25T17:30:21")),
            local("2026-12-25T17:30:22"),
        )
        self.assertEqual(
            rule.next_transition(local("2026-12-25T17:30:22")),
            local("2026-12-25T22:15:30"),
        )

    def test_spring_clock_change_moves_nonexistent_times_forward(self):
        rule = schedule(
            date_type="once", start_date="2027-03-14", on_time="02:30", off_time="04:00"
        )
        self.assertEqual(
            rule.next_transition(local("2027-03-14T01:50")),
            local("2027-03-14T03:30"),
        )
        self.assertIsNone(rule.active_window(local("2027-03-14T03:29")))
        self.assertIsNotNone(rule.active_window(local("2027-03-14T03:30")))

    def test_spring_clock_change_can_collapse_a_window(self):
        rule = schedule(
            date_type="once",
            start_date="2027-03-14",
            end_date="2027-03-15",
            on_time="02:30",
            off_time="03:15",
        )
        self.assertIsNone(rule.active_window(local("2027-03-14T03:30")))
        self.assertEqual(
            rule.next_transition(local("2027-03-14T01:50")),
            local("2027-03-15T02:30"),
        )

    def test_fall_clock_change_runs_repeated_wall_time_once(self):
        rule = schedule(
            date_type="once", start_date="2027-11-07", on_time="01:15", off_time="01:45"
        )
        end = rule.next_transition(local("2027-11-07T01:25"))
        self.assertEqual(
            end.astimezone(timezone.utc), datetime(2027, 11, 7, 5, 45, tzinfo=timezone.utc)
        )
        repeated_hour = local("2027-11-07T01:25").replace(fold=1)
        self.assertIsNone(rule.active_window(repeated_hour))
        self.assertIsNone(rule.next_transition(repeated_hour))

    def test_sunset_uses_each_local_date_and_the_last_night_ends_after_midnight(self):
        rule = schedule(
            date_type="once",
            start_date="2027-11-06",
            end_date="2027-11-07",
            start_event="sunset",
            on_time=None,
            off_time="01:30",
        )
        sunsets = {
            date(2027, 11, 6): local("2027-11-06T17:44"),
            date(2027, 11, 7): local("2027-11-07T16:43"),
        }

        def sun_times(event, day):
            self.assertEqual(event, "sunset")
            return sunsets.get(day)

        self.assertEqual(
            rule.next_transition(local("2027-11-06T17:43"), sun_times), sunsets[date(2027, 11, 6)]
        )
        end = rule.next_transition(local("2027-11-06T20:00"), sun_times)
        self.assertEqual(end.astimezone(timezone.utc), datetime(2027, 11, 7, 5, 30, tzinfo=timezone.utc))
        self.assertEqual(
            rule.next_transition(local("2027-11-07T15:00"), sun_times), sunsets[date(2027, 11, 7)]
        )
        self.assertEqual(
            rule.active_window(local("2027-11-08T01:00"), sun_times).end,
            local("2027-11-08T01:30"),
        )

    def test_unavailable_solar_boundary_skips_the_window(self):
        rule = schedule(
            date_type="once",
            start_date="2027-12-23",
            end_date="2027-12-25",
            start_event="sunset",
            end_event="sunrise",
            on_time=None,
            off_time=None,
        )

        def sun_times(event, day):
            if event == "sunrise" and day == date(2027, 12, 24):
                return None
            clock = time(17) if event == "sunset" else time(7)
            return datetime.combine(day, clock, ZONE)

        self.assertIsNone(rule.active_window(local("2027-12-23T20:00"), sun_times))
        self.assertEqual(
            rule.next_transition(local("2027-12-24T16:00"), sun_times),
            local("2027-12-25T17:00"),
        )
        self.assertEqual(
            rule.next_transition(local("2027-12-25T19:00"), sun_times),
            local("2027-12-26T07:00"),
        )

    def test_automation_window_uses_the_trigger_date_and_resolves_the_shutoff(self):
        rule = schedule(
            date_type="once",
            start_date="2026-12-24",
            end_date="2026-12-25",
            start_event="automation",
            on_time=None,
            off_time="01:30",
        )

        def sun_times(event, day):
            raise AssertionError("Fixed shutoff should need no solar event")

        start = local("2026-12-25T20:00")
        self.assertIsNone(rule.next_transition(start))
        self.assertIsNone(rule.active_window(start))
        window = rule.automation_window(start, sun_times)
        self.assertEqual(window.start, start)
        self.assertEqual(window.end, local("2026-12-26T01:30"))
        self.assertEqual(window.span_days, 2)
        self.assertIsNone(rule.automation_window(local("2026-12-26T20:00"), sun_times))

    def test_next_transition_reports_daily_boundaries_in_overlapping_occurrences(self):
        rule = schedule(start_offset=-366, end_offset=366)
        self.assertEqual(
            rule.next_transition(local("2026-12-24T22:15:30")),
            local("2026-12-25T17:30"),
        )
        self.assertEqual(
            rule.next_transition(local("2026-12-25T17:30")),
            local("2026-12-25T22:15:30"),
        )

    def test_config_validation_identifies_the_field(self):
        cases = (
            ({"off_time": "17:30:00"}, "off_time", "equal_times"),
            ({"on_time": "17:30+01:00"}, "on_time", "invalid_time"),
            ({"start_event": "dusk"}, "start_event", "invalid_event"),
            ({"end_event": "automation"}, "end_event", "invalid_event"),
            ({"start_event": "sunset", "end_event": "sunset"}, "end_event", "equal_events"),
            (
                {"date_type": "annual", "start_date": "02-30"},
                "start_date",
                "invalid_annual_date",
            ),
            (
                {"date_type": "once", "start_date": "2026-02-29"},
                "start_date",
                "invalid_date",
            ),
            (
                {"date_type": "once", "start_date": "2026-12-25", "end_date": "2026-12-24"},
                "end_date",
                "reversed_dates",
            ),
            ({"start_offset": 1}, "end_offset", "reversed_offsets"),
            ({"start_offset": -367}, "start_offset", "invalid_offset"),
            ({"end_offset": 2.5}, "end_offset", "invalid_offset"),
            ({"holiday": "unknown"}, "holiday", "invalid_holiday"),
            ({"end_holiday": "unknown"}, "end_holiday", "invalid_holiday"),
        )
        for values, field, code in cases:
            with self.subTest(values=values):
                with self.assertRaises(ScheduleValidationError) as error:
                    schedule(**values)
                self.assertEqual(
                    (error.exception.field, error.exception.code), (field, code)
                )

    def test_preset_name_keeps_device_whitespace(self):
        rule = schedule(name="  Roof lights  ", preset=" Holiday Chase ")
        self.assertEqual(rule.name, "Roof lights")
        self.assertEqual(
            rule.targets, (LightTarget("light.roof", "select.roof_preset", " Holiday Chase "),)
        )

"""Recurring dates and local lighting windows."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from functools import partial

from pyluach.dates import GregorianDate, HebrewDate

DAY = timedelta(days=1)
MAX_HOLIDAY_OFFSET = 366
DateRange = tuple[date, date]


def _weekday_in_month(
    year: int, month: int, day: int, weekday: int, *, backward: bool = False
) -> date:
    anchor = date(year, month, day)
    if backward:
        return anchor - timedelta(days=(anchor.weekday() - weekday) % 7)
    return anchor + timedelta(days=(weekday - anchor.weekday()) % 7)


def _hanukkah_first_night(year: int) -> date:
    hebrew_year = GregorianDate(year, 12, 31).to_heb().year
    # The first night starts on the civil date before the daylight of 25 Kislev.
    return (HebrewDate(hebrew_year, 9, 25) - 1).to_pydate()


@dataclass(frozen=True)
class _HolidayRule:
    label: str
    first_day: Callable[[int], date]
    additional_days: int = 0

    def shifted_date(self, year: int, offset: int) -> date | None:
        try:
            return self.first_day(year) + timedelta(days=offset)
        except (OverflowError, ValueError):
            return None


_HOLIDAY_RULES = {
    "new_years_day": _HolidayRule("New Year's Day", lambda year: date(year, 1, 1)),
    "valentines_day": _HolidayRule("Valentine's Day", lambda year: date(year, 2, 14)),
    "st_patricks_day": _HolidayRule("St. Patrick's Day", lambda year: date(year, 3, 17)),
    "memorial_day": _HolidayRule(
        "Memorial Day (US)",
        partial(_weekday_in_month, month=5, day=31, weekday=0, backward=True),
    ),
    "juneteenth": _HolidayRule("Juneteenth (US)", lambda year: date(year, 6, 19)),
    "independence_day": _HolidayRule("Independence Day (July 4)", lambda year: date(year, 7, 4)),
    "labor_day": _HolidayRule(
        "Labor Day (US)",
        partial(_weekday_in_month, month=9, day=1, weekday=0),
    ),
    "halloween": _HolidayRule("Halloween", lambda year: date(year, 10, 31)),
    "veterans_day": _HolidayRule("Veterans Day (US)", lambda year: date(year, 11, 11)),
    "thanksgiving": _HolidayRule(
        "Thanksgiving (US)",
        partial(_weekday_in_month, month=11, day=22, weekday=3),
    ),
    "hanukkah": _HolidayRule("Hanukkah", _hanukkah_first_night, additional_days=7),
    "christmas_eve": _HolidayRule("Christmas Eve", lambda year: date(year, 12, 24)),
    "christmas": _HolidayRule("Christmas", lambda year: date(year, 12, 25)),
    "new_years_eve": _HolidayRule("New Year's Eve", lambda year: date(year, 12, 31)),
}
HOLIDAYS = {key: rule.label for key, rule in _HOLIDAY_RULES.items()}


class ScheduleValidationError(ValueError):
    """Identify an invalid schedule field and its user-facing error code."""

    def __init__(self, field: str, code: str) -> None:
        self.field = field
        self.code = code
        super().__init__(f"{field}: {code}")


@dataclass(frozen=True)
class _OnceDates:
    start: date
    end: date

    def ranges(self, year: int, future: bool) -> Iterator[DateRange]:
        yield self.start, self.end


@dataclass(frozen=True)
class _AnnualDates:
    start: tuple[int, int]
    end: tuple[int, int]

    def ranges(self, year: int, future: bool) -> Iterator[DateRange]:
        # Leap day can recur eight years later when a century is skipped.
        last_year = min(date.max.year, year + 8) if future else year
        for first_year in range(max(date.min.year, year - 1), last_year + 1):
            end_year = first_year + (self.end < self.start)
            try:
                yield date(first_year, *self.start), date(end_year, *self.end)
            except ValueError:
                continue


@dataclass(frozen=True)
class _HolidayDates:
    rule: _HolidayRule
    start_offset: int
    end_offset: int
    end_rule: _HolidayRule | None

    def ranges(self, year: int, future: bool) -> Iterator[DateRange]:
        # A shifted start can be two calendar years from its anchor. A range
        # between holidays can also still be active from the previous year.
        radius = 3 if self.end_rule is not None else 2
        for anchor_year in range(
            max(date.min.year, year - radius), min(date.max.year, year + radius) + 1
        ):
            first = self.rule.shifted_date(anchor_year, self.start_offset)
            if first is None:
                continue
            if self.end_rule is None:
                last = self.rule.shifted_date(
                    anchor_year, self.end_offset + self.rule.additional_days
                )
            else:
                last = self._next_end(first, self.end_rule)
            if last is not None:
                yield first, last

    def _next_end(self, first: date, rule: _HolidayRule) -> date | None:
        """Find the first adjusted end holiday on or after the adjusted start."""
        offset = self.end_offset + rule.additional_days
        for anchor_year in range(
            max(date.min.year, first.year - 2), min(date.max.year, first.year + 2) + 1
        ):
            last = rule.shifted_date(anchor_year, offset)
            if last is not None and last >= first:
                return last
        return None


@dataclass(frozen=True)
class Window:
    """One half-open interval with timezone-aware endpoints."""

    start: datetime
    end: datetime
    span_days: int


@dataclass(frozen=True)
class Schedule:
    """A light and preset with a daily window on the configured dates."""

    name: str
    light_entity_id: str
    preset_entity_id: str
    preset: str
    dates: _OnceDates | _AnnualDates | _HolidayDates
    on_time: time
    off_time: time

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> Schedule:
        """Parse and validate values saved by the config flow."""
        on_time = _read_time(data.get("on_time"), "on_time")
        off_time = _read_time(data.get("off_time"), "off_time")
        if on_time == off_time:
            raise ScheduleValidationError("off_time", "equal_times")
        return cls(
            name=_required_text(data, "name"),
            light_entity_id=_required_text(data, "light_entity_id"),
            preset_entity_id=_required_text(data, "preset_entity_id"),
            preset=_required_text(data, "preset", preserve_whitespace=True),
            dates=_read_dates(data),
            on_time=on_time,
            off_time=off_time,
        )

    def active_window(self, now: datetime) -> Window | None:
        """Return the latest active window in the timezone of now."""
        instant = now.astimezone(timezone.utc)
        return max(
            (
                window
                for window in self._candidate_windows(now, future=False)
                if window.start.astimezone(timezone.utc) <= instant
                < window.end.astimezone(timezone.utc)
            ),
            key=lambda window: window.start.astimezone(timezone.utc),
            default=None,
        )

    def next_transition(self, now: datetime) -> datetime | None:
        """Return the earliest start or end strictly after now."""
        instant = now.astimezone(timezone.utc)
        return min(
            (
                endpoint
                for window in self._candidate_windows(now, future=True)
                for endpoint in (window.start, window.end)
                if endpoint.astimezone(timezone.utc) > instant
            ),
            key=lambda endpoint: endpoint.astimezone(timezone.utc),
            default=None,
        )

    def _candidate_windows(self, now: datetime, future: bool) -> Iterator[Window]:
        zone = now.tzinfo
        if zone is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")

        today = now.date()
        yesterday = today - DAY if today > date.min else today
        instant = now.astimezone(timezone.utc)
        overnight = self.off_time < self.on_time
        for first, last in self.dates.ranges(today.year, future):
            span_days = (last - first).days + 1
            day = max(first, yesterday)
            if not future:
                last = min(last, today)

            while day <= last:
                if overnight and day == date.max:
                    break
                end_day = day + DAY if overnight else day
                start = _local_datetime(day, self.on_time, zone)
                end = _local_datetime(end_day, self.off_time, zone)
                start_utc = start.astimezone(timezone.utc)
                end_utc = end.astimezone(timezone.utc)

                # Shifting a time across a spring gap can collapse the window.
                if start_utc < end_utc and instant < end_utc:
                    yield Window(start, end, span_days)
                    if instant < start_utc:
                        break
                if day == last:
                    break
                day += DAY


def _local_datetime(day: date, clock: time, zone: tzinfo) -> datetime:
    # The default fold chooses the first repeated time. The UTC round trip
    # moves a nonexistent time forward by the size of the clock change.
    return datetime.combine(day, clock, zone).astimezone(timezone.utc).astimezone(zone)


def _required_text(
    data: Mapping[str, object], field: str, *, preserve_whitespace: bool = False
) -> str:
    value = data.get(field)
    if isinstance(value, str):
        value = value if preserve_whitespace else value.strip()
        if value:
            return value
    raise ScheduleValidationError(field, "required")


def _read_time(value: object, field: str) -> time:
    if isinstance(value, str):
        try:
            parsed = time.fromisoformat(value)
            if parsed.tzinfo is None and value in (
                parsed.isoformat(timespec="seconds"),
                parsed.isoformat(timespec="minutes"),
            ):
                return parsed
        except ValueError:
            pass
    raise ScheduleValidationError(field, "invalid_time")


def _read_date(value: object, field: str, annual: bool) -> date:
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(f"2000-{value}" if annual else value)
            expected = parsed.isoformat()[5:] if annual else parsed.isoformat()
            if value == expected:
                return parsed
        except ValueError:
            pass
    code = "invalid_annual_date" if annual else "invalid_date"
    raise ScheduleValidationError(field, code)


def _read_offset(data: Mapping[str, object], field: str) -> int:
    value = data.get(field, 0)
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and -MAX_HOLIDAY_OFFSET <= value <= MAX_HOLIDAY_OFFSET
        and value == int(value)
    ):
        return int(value)
    raise ScheduleValidationError(field, "invalid_offset")


def _read_dates(data: Mapping[str, object]) -> _OnceDates | _AnnualDates | _HolidayDates:
    date_type = data.get("date_type")
    if date_type == "holiday":
        holiday = data.get("holiday")
        if not isinstance(holiday, str) or holiday not in _HOLIDAY_RULES:
            raise ScheduleValidationError("holiday", "invalid_holiday")
        rule = _HOLIDAY_RULES[holiday]
        end_holiday = data.get("end_holiday")
        end_rule = None
        if end_holiday not in (None, "", holiday):
            if not isinstance(end_holiday, str) or end_holiday not in _HOLIDAY_RULES:
                raise ScheduleValidationError("end_holiday", "invalid_holiday")
            end_rule = _HOLIDAY_RULES[end_holiday]
        start_offset = _read_offset(data, "start_offset")
        end_offset = _read_offset(data, "end_offset")
        if end_rule is None and end_offset + rule.additional_days < start_offset:
            raise ScheduleValidationError("end_offset", "reversed_offsets")
        return _HolidayDates(rule, start_offset, end_offset, end_rule)

    if date_type not in ("once", "annual"):
        raise ScheduleValidationError("date_type", "invalid_date_type")
    annual = date_type == "annual"
    start = _read_date(data.get("start_date"), "start_date", annual)
    end_value = data.get("end_date")
    end = start if end_value in (None, "") else _read_date(end_value, "end_date", annual)
    if annual:
        return _AnnualDates((start.month, start.day), (end.month, end.day))
    if end < start:
        raise ScheduleValidationError("end_date", "reversed_dates")
    return _OnceDates(start, end)

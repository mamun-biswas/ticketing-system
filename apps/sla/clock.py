"""Working-time arithmetic for SLA clocks.

A `WorkClock` counts only working time: the calendar's working weekdays, between opening and closing time, minus
holidays (all in the project's time zone). A clock without a calendar counts every second (24x7).
"""
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta

from django.utils import timezone

MAX_DAYS = 3660  # safety limit when searching forward for working time


class WorkClock:
    def __init__(self, weekdays=None, start=None, end=None, holidays=(), tz=None):
        self.always = weekdays is None
        self.weekdays = frozenset(weekdays or ())
        self.start, self.end = start, end
        self.holidays = frozenset(holidays)
        self.tz = tz or timezone.get_current_timezone()
        if not self.always and (not self.weekdays or start is None or end is None or end <= start):
            raise ValueError("A business clock needs working days and an opening time before the closing time.")
        if not self.always:
            # Every full working day counts the same length (wall-clock times in one time zone, as in `_window`), so
            # whole days between two moments are counted, not walked one by one (technical audit PERF-004, Dec 2026).
            self._day_length = datetime.combine(date(2000, 1, 3), end) - datetime.combine(date(2000, 1, 3), start)
            self._working_holidays = sorted(d for d in self.holidays if d.weekday() in self.weekdays)

    @classmethod
    def for_calendar(cls, calendar):
        if calendar is None:
            return cls()
        holidays = set(calendar.holidays.values_list("date", flat=True))
        return cls(calendar.weekdays, calendar.start_time, calendar.end_time, holidays)

    # -- helpers
    def _is_working(self, day):
        return day.weekday() in self.weekdays and day not in self.holidays

    def _window(self, day):
        return (datetime.combine(day, self.start, tzinfo=self.tz), datetime.combine(day, self.end, tzinfo=self.tz))

    def _part(self, day, a_local, b_local):
        """Working time on `day` that lies between the two moments (a timedelta)."""
        if self._is_working(day):
            opens, closes = self._window(day)
            begin, finish = max(a_local, opens), min(b_local, closes)
            if finish > begin:
                return finish - begin
        return timedelta(0)

    def _working_days(self, first, last):
        """Number of working days from `first` to `last`, both included (0 when last < first)."""
        if last < first:
            return 0
        weeks, rest = divmod((last - first).days + 1, 7)
        start_weekday = first.weekday()
        count = weeks * len(self.weekdays) + sum(1 for i in range(rest) if (start_weekday + i) % 7 in self.weekdays)
        return count - (bisect_right(self._working_holidays, last) - bisect_left(self._working_holidays, first))

    # -- public API
    def seconds_between(self, a, b):
        """Working seconds between two moments (0 when b <= a), rounded down to whole seconds."""
        if b <= a:
            return 0
        if self.always:
            return int((b - a).total_seconds())
        a_local, b_local = a.astimezone(self.tz), b.astimezone(self.tz)
        first, last = a_local.date(), b_local.date()
        total = self._part(first, a_local, b_local)
        if last > first:
            total += self._part(last, a_local, b_local)
            total += self._day_length * self._working_days(first + timedelta(days=1), last - timedelta(days=1))
        return int(total.total_seconds())

    def add_seconds(self, start, seconds):
        """The moment at which `seconds` of working time have passed since `start`."""
        if seconds <= 0:
            return start
        if self.always:
            return start + timedelta(seconds=seconds)
        cursor, remaining, day = start.astimezone(self.tz), float(seconds), start.astimezone(self.tz).date()
        for _ in range(MAX_DAYS):
            if self._is_working(day):
                opens, closes = self._window(day)
                begin = max(cursor, opens)
                if closes > begin:
                    available = (closes - begin).total_seconds()
                    if available >= remaining:
                        return begin + timedelta(seconds=remaining)
                    remaining -= available
            day += timedelta(days=1)
        raise OverflowError("No working time found within ten years.")


def effective_elapsed(clock, start, pauses, at):
    """Working seconds that counted against the SLA between `start` and `at`, ignoring paused periods.

    `pauses` is a list of objects with `started_at` / `ended_at` (None = still paused), sorted by start.
    """
    total, cursor = 0, start
    for pause in pauses:
        if pause.started_at >= at:
            break
        if pause.started_at > cursor:
            total += clock.seconds_between(cursor, pause.started_at)
        if pause.ended_at is None or pause.ended_at >= at:
            return total  # still paused at `at`
        cursor = max(cursor, pause.ended_at)
    return total + clock.seconds_between(cursor, at)


def compute_due(clock, start, target_seconds, pauses):
    """When the target will be used up, given pauses. None while the clock is paused with time left."""
    remaining, cursor = target_seconds, start
    for pause in pauses:
        if pause.started_at > cursor:
            run = clock.seconds_between(cursor, pause.started_at)
            if run >= remaining:
                return clock.add_seconds(cursor, remaining)
            remaining -= run
        if pause.ended_at is None:
            return None
        cursor = max(cursor, pause.ended_at)
    return clock.add_seconds(cursor, remaining)

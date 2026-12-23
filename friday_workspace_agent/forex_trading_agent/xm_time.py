"""XM raw tick semantics require independent, bounded Evidence per interval."""
import calendar
from datetime import date, timedelta
from dataclasses import replace

if __package__:
    from .time_manager import TimeManager, utc
else:
    from time_manager import TimeManager, utc


def review_dates(year):
    """Published XMTrading dates, not verified XMGlobal UTC cutovers."""
    def sunday(month):
        end = date(year, month, calendar.monthrange(year, month)[1])
        return end - timedelta(days=(end.weekday() + 1) % 7)
    return sunday(3), sunday(10)


class XMClock(TimeManager):
    def __init__(self, server, windows=(), **kwargs):
        super().__init__(server, **kwargs)
        self.windows = tuple(windows)

    def observe(self, symbol, seconds, milliseconds, received, *, session_open=None):
        now = utc(received)
        matches = [w for w in self.windows if w.server == self.server
                   and utc(w.start) <= now < utc(w.expires)]
        # Zero is allowed only for independently verified native UTC feeds.
        self.evidence = (matches[0] if len(matches) == 1
                         and matches[0].offset_seconds in (0, 7200, 10800) else None)
        q = super().observe(symbol, seconds, milliseconds, now, session_open=session_open)
        if q.normalized is None:
            return q
        # Reject missing spring times, repeated autumn times and cross-window ticks.
        possible = []
        for w in self.windows:
            if w.server == self.server and w.offset_seconds in (0, 7200, 10800):
                candidate = q.raw - timedelta(seconds=w.offset_seconds)
                if utc(w.start) <= candidate < utc(w.expires):
                    possible.append(w)
        if possible != matches:
            return replace(q, normalized=None, expires=None,
                           flags=q.flags + ("ambiguous_or_outside_window",))
        return q

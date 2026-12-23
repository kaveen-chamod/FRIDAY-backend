"""UTC at storage boundaries. Only an independent, time-bounded attestation
can authorize a broker offset. Observations never create an attestation.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import math
import time

UTC = timezone.utc
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
COLOMBO = ZoneInfo("Asia/Colombo")


def utc(at):
    if not isinstance(at, datetime) or at.utcoffset() is None:
        raise ValueError("Timezone-aware timestamp required")
    return at.astimezone(UTC)


def telegram_utc(at):
    return utc(at)


def local_time(at):
    return utc(at).astimezone(COLOMBO)


def broker_time(at, zone):
    return utc(at).astimezone(ZoneInfo(zone))


def next_report(at):
    local = local_time(at)
    scheduled = local.replace(hour=23, minute=0, second=0, microsecond=0)
    if scheduled < local:
        scheduled += timedelta(days=1)
    return utc(scheduled)


@dataclass(frozen=True)
class Evidence:
    # Supply only from independent verification for this server and session.
    server: str
    offset_seconds: int
    start: datetime
    expires: datetime
    clock_error_seconds: float
    source: str


@dataclass(frozen=True)
class QuoteTime:
    symbol: str
    seconds: int
    milliseconds: int
    received: datetime
    raw: datetime | None
    normalized: datetime | None
    flags: tuple[str, ...]
    expires: datetime | None

    def valid_at(self, at):
        return (not self.flags and self.normalized is not None and self.expires is not None
                and utc(at) < self.expires and
                self.received <= utc(at) and
                -0.25 <= (utc(at)-self.normalized).total_seconds() <= 5)

    def audit(self):
        return dict(symbol=self.symbol, time=self.seconds, time_msc=self.milliseconds,
                    received_utc=self.received.isoformat(),
                    raw_as_utc=self.raw.isoformat() if self.raw else None,
                    normalized_utc=self.normalized.isoformat() if self.normalized else None,
                    diagnostics=self.flags)


class TimeManager:
    def __init__(self, server, evidence=None, monotonic=time.monotonic):
        self.server = server
        self.evidence = evidence
        self.monotonic = monotonic
        self.anchor = None
        self.fault = None

    def observe(self, symbol, seconds, milliseconds, received, *, session_open=None):
        now, mono = utc(received), self.monotonic()
        if self.anchor is None:
            self.anchor = now, mono
        wall, start = self.anchor
        if mono < start or abs((now-wall).total_seconds() - (mono-start)) > 0.5:
            self.fault = "clock_drift"
        flags = []
        raw = normalized = None
        ev = self.evidence
        if type(milliseconds) is not int or not 0 < milliseconds < 253402300800000:
            flags.append("invalid_tick")
        else:
            raw = EPOCH + timedelta(milliseconds=milliseconds)
            if type(seconds) is not int or milliseconds // 1000 != seconds:
                flags.append("inconsistent_tick")
            if (not ev or not ev.source or ev.server != self.server or
                    type(ev.offset_seconds) is not int or abs(ev.offset_seconds) > 14*3600 or
                    not utc(ev.start) <= now < utc(ev.expires)):
                flags.append("unverified_time")
                if raw > now + timedelta(milliseconds=250):
                    flags.append("raw_future")
            elif not math.isfinite(ev.clock_error_seconds) or abs(ev.clock_error_seconds) > 0.5:
                flags.append("clock_unsynchronized")
            elif not flags:
                candidate = raw - timedelta(seconds=ev.offset_seconds)
                age = (now-candidate).total_seconds()
                if age < -0.25:
                    flags.append("future")
                if age > 5:
                    flags.append("stale")
                if abs(age) >= 60 and session_open is True:
                    self.fault = "possible_offset_change"
                if not self.fault:
                    normalized = candidate
        if self.fault:
            flags.append(self.fault)
            normalized = None
        if session_open is not True:
            flags.append("session_closed" if session_open is False else "session_unknown")
        return QuoteTime(symbol, seconds, milliseconds, now, raw, normalized, tuple(flags),
                         utc(ev.expires) if normalized else None)


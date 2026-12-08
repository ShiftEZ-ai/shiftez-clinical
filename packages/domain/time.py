"""All intervals are start-inclusive, end-exclusive. Dates end at local midnight."""
from datetime import date, datetime, time, timedelta, timezone
from functools import cached_property, lru_cache
from zoneinfo import ZoneInfo

UTC = timezone.utc
LOCAL_TIME_UNRESOLVED = "Ambiguous or nonexistent local wall time; use an explicit dated instant"
LOCAL_TIME_CHOICE_MISMATCH = "The chosen time does not belong to this local time. Choose one of the times offered."
_offset = timedelta(0)


def now() -> datetime:
    """The current instant (UTC): the one clock the app reads (tests/test_clock_guard.py keeps it that way). Tests pin
    it (tests/conftest.py) so fixtures with fixed dates keep their place relative to "today" however many days pass."""
    return datetime.now(UTC) + _offset


def pin_clock(instant: datetime | str) -> None:
    """Tests only: from this moment now() reads `instant`, and time still flows."""
    global _offset
    _offset = aware(instant) - datetime.now(UTC)


def aware(value: datetime | str) -> datetime:
    if isinstance(value, str):
        return _parsed(value)
    if value.tzinfo is UTC:
        return value  # already normalised (datetimes are immutable)
    # SQLite strips stored timezone metadata; all persisted instants are UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@lru_cache(maxsize=65536)
def _parsed(value: str) -> datetime:
    # Snapshots repeat the same few thousand instants; parse each once.
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def overlaps(a: datetime, b: datetime, c: datetime, d: datetime) -> bool:
    return aware(a) < aware(d) and aware(c) < aware(b)


@lru_cache(maxsize=4096)
def local_midnight(day: date, zone: str) -> datetime:
    return datetime.combine(day, time(), ZoneInfo(zone)).astimezone(UTC)


def _local_candidates(local: datetime, zone: ZoneInfo) -> list[datetime]:
    first = local.replace(tzinfo=zone)
    second = first.replace(fold=1)
    stamps = (first,) if first.utcoffset() == second.utcoffset() else (first, second)
    instants = [stamp.astimezone(UTC) for stamp in stamps]
    return sorted(stamp for stamp in instants if stamp.astimezone(zone).replace(tzinfo=None) == local)


def local_minute_instants(day: date, zone: ZoneInfo):
    midnight = datetime.combine(day, time())
    for minute in range(24 * 60):
        yield from _local_candidates(midnight + timedelta(minutes=minute), zone)


def _time_option(instant: datetime, zone: ZoneInfo) -> dict:
    local = instant.astimezone(zone)
    offset = local.isoformat()[len(local.replace(tzinfo=None).isoformat()):]
    return {'instant': instant.isoformat(), 'utc_offset': offset}


class LocalTimeUnresolved(ValueError):
    def __init__(self, local: datetime, zone: ZoneInfo, candidates: list[datetime]):
        super().__init__(LOCAL_TIME_UNRESOLVED)
        self.wall, self.zone, self.candidates = local, zone, candidates

    @cached_property
    def replacement(self) -> datetime:
        # Each UTC offset is less than a day, so a forward transition skips at most two days.
        minute = self.wall.replace(second=0, microsecond=0)
        for _ in range(2 * 24 * 60):
            minute += timedelta(minutes=1)
            if candidates := _local_candidates(minute, self.zone):
                return candidates[0]
        raise ValueError(LOCAL_TIME_UNRESOLVED)

    def accepts(self, choice: datetime) -> bool:
        if self.candidates:
            return choice in self.candidates
        local = choice.astimezone(self.zone)
        return not (local.second or local.microsecond) and (
            local.date() == self.wall.date() or local.date() == self.replacement.astimezone(self.zone).date())

    def details(self) -> dict:
        result = {'date': self.wall.date().isoformat(), 'time': self.wall.strftime('%H:%M')}
        if self.candidates:
            return {**result, 'kind': 'ambiguous',
                    'choices': [_time_option(stamp, self.zone) for stamp in self.candidates]}
        replacement = self.replacement
        local = replacement.astimezone(self.zone)
        return {**result, 'kind': 'nonexistent', 'replacement': {
            'date': local.date().isoformat(), 'time': local.strftime('%H:%M'),
            **_time_option(replacement, self.zone)}}


class LocalTimeChoiceMismatch(ValueError):
    def __init__(self, unresolved=None):
        super().__init__(LOCAL_TIME_CHOICE_MISMATCH)
        self.unresolved = unresolved


@lru_cache(maxsize=4096)
def local_stamp(day: date, clock: str, zone: str, choice: datetime | None = None) -> datetime:
    """Resolve a wall time to UTC, requiring an explicit choice at a clock change."""
    if clock == "24:00":
        day, clock = day + timedelta(days=1), "00:00"
    local = datetime.combine(day, time.fromisoformat(clock))
    z = ZoneInfo(zone)
    candidates = _local_candidates(local, z)
    choice = aware(choice) if choice is not None else None
    if len(candidates) == 1:
        if choice is not None and choice != candidates[0]:
            raise LocalTimeChoiceMismatch()
        return candidates[0]
    error = LocalTimeUnresolved(local, z, candidates)
    if choice is None:
        raise error
    if not error.accepts(choice):
        raise LocalTimeChoiceMismatch(error)
    return choice


def effective(record, start: datetime, end: datetime, zone: str) -> bool:
    return (getattr(record, "active", True)
            and local_midnight(record.starts_on, zone) <= aware(start)
            and (record.ends_on is None or aware(end) <= local_midnight(record.ends_on, zone)))


def duration_hours(start: datetime, end: datetime) -> float:
    return (aware(end) - aware(start)).total_seconds() / 3600


def merge_intervals(intervals):
    """The exact union of overlapping or adjacent half-open intervals."""
    merged = []
    for start, end in sorted((aware(a), aware(b)) for a, b in intervals if aware(a) < aware(b)):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def union_hours(intervals: list[tuple[datetime, datetime]]) -> float:
    return sum(duration_hours(a, b) for a, b in merge_intervals(intervals))


def configured_wall_duration(definition: dict) -> timedelta | None:
    timing = definition.get('default_timing')
    if not timing:
        return None
    a, b = (int(t[:2]) * 60 + int(t[3:]) for t in (timing['start_time'], timing['end_time']))
    return timedelta(minutes=(b - a) % 1440 or 1440)


def configured_duration_matches(definition: dict, start: datetime, end: datetime, zone: str) -> bool:
    """Configured clocks define a complete duty; elapsed hours still govern rest/workload."""
    duration = configured_wall_duration(definition)
    if duration is None:
        return True
    local = ZoneInfo(zone)
    span = aware(end).astimezone(local).replace(tzinfo=None) - aware(start).astimezone(local).replace(tzinfo=None)
    return span == duration

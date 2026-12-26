"""All intervals are start-inclusive, end-exclusive. Dates end at local midnight."""
from datetime import date, datetime, time, timedelta, timezone
from functools import cached_property, lru_cache
from zoneinfo import ZoneInfo

UTC = timezone.utc
DEFAULT_TIME_ZONE = 'UTC'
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


@lru_cache(maxsize=256)
def zone_info(zone: str | ZoneInfo) -> ZoneInfo:
    return zone if isinstance(zone, ZoneInfo) else ZoneInfo(zone)


@lru_cache(maxsize=16384)
def parse_date(value: str) -> date:
    return date.fromisoformat(value)


def aware(value: datetime | str) -> datetime:
    t = type(value)
    if t is datetime:
        if value.tzinfo is UTC:
            return value  # already normalised (datetimes are immutable)
        # SQLite strips stored timezone metadata; all persisted instants are UTC.
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if t is str:
        return _parsed(value)
    if isinstance(value, str):
        return _parsed(value)
    if value.tzinfo is UTC:
        return value
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@lru_cache(maxsize=65536)
def _parsed(value: str) -> datetime:
    # Snapshots repeat the same few thousand instants; parse each once.
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def overlaps(a: datetime, b: datetime, c: datetime, d: datetime) -> bool:
    a = a if type(a) is datetime and a.tzinfo is UTC else aware(a)
    d = d if type(d) is datetime and d.tzinfo is UTC else aware(d)
    if not a < d:
        return False
    c = c if type(c) is datetime and c.tzinfo is UTC else aware(c)
    b = b if type(b) is datetime and b.tzinfo is UTC else aware(b)
    return c < b


@lru_cache(maxsize=4096)
def local_midnight(day: date | str, zone: str) -> datetime:
    """The first moment of a whole local day: where a clock change skips midnight, the first time that exists; where it
    repeats midnight, the first of the two. An exact time a person typed goes through local_stamp, which refuses both."""
    if type(day) is str or isinstance(day, str):
        day = parse_date(day)
    return datetime.combine(day, time(), zone_info(zone)).astimezone(UTC)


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


def day_words(day: date) -> str:
    """A date in a sentence of the server: Sat 30 Oct 2027."""
    return f'{day:%a} {day.day} {day:%b %Y}'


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

    def words(self) -> str:
        """What is wrong with the time a person typed, naming its day and time, and what to do."""
        day = day_words
        clock = f'{self.wall:%H:%M}'
        if self.candidates:
            return f'Clocks go back on {day(self.wall)}, so {clock} happens twice. Enter another time.'
        local = self.replacement.astimezone(self.zone)
        other = '' if local.date() == self.wall.date() else f'{day(local)} '
        return f'Clocks go forward on {day(self.wall)}, so {clock} doesn’t exist. Enter {other}{local:%H:%M} or another time.'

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


def local_stamp(day: date, clock: str, zone: str, choice: datetime | None = None) -> datetime:
    """Resolve a wall time to UTC, requiring an explicit choice at a clock change."""
    # Two folds with the same ZoneInfo compare equal in Python. Key the cache by instant.
    return _local_stamp(day, clock, zone, aware(choice) if choice is not None else None)


@lru_cache(maxsize=4096)
def _local_stamp(day: date, clock: str, zone: str, choice: datetime | None) -> datetime:
    if clock == "24:00":
        day, clock = day + timedelta(days=1), "00:00"
    local = datetime.combine(day, time.fromisoformat(clock))
    z = zone_info(zone)
    candidates = _local_candidates(local, z)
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


@lru_cache(maxsize=4096)
def local_clock(day: date, clock: str, zone: str, *, end: bool = False) -> datetime:
    """A time of day from a rule, on one day, read as local_midnight reads a whole day: a time the clocks skip is the
    first that exists after it, a time that comes twice is the first of the two. An exact time a person typed goes
    through local_stamp, which refuses both.

    `end`: the end of the hours is the second of the two, so that the repeated hour stays protected; midnight stays the
    end of its day."""
    try:
        return local_stamp(day, clock, zone)
    except LocalTimeUnresolved as unresolved:
        if not unresolved.candidates:
            return unresolved.replacement
        return unresolved.candidates[-1 if end and clock not in ('00:00', '24:00') else 0]


def effective(record, start: datetime, end: datetime, zone: str) -> bool:
    return (getattr(record, "active", True)
            and local_midnight(record.starts_on, zone) <= aware(start)
            and (record.ends_on is None or aware(end) <= local_midnight(record.ends_on, zone)))


def duration_hours(start: datetime, end: datetime) -> float:
    a = start if type(start) is datetime and start.tzinfo is UTC else aware(start)
    b = end if type(end) is datetime and end.tzinfo is UTC else aware(end)
    return (b - a).total_seconds() / 3600


def merge_intervals(intervals):
    """The exact union of overlapping or adjacent half-open intervals."""
    merged = []
    parsed = []
    for a, b in intervals:
        sa = a if type(a) is datetime and a.tzinfo is UTC else aware(a)
        sb = b if type(b) is datetime and b.tzinfo is UTC else aware(b)
        if sa < sb:
            parsed.append((sa, sb))
    for start, end in sorted(parsed):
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


def repeated_time(start: datetime, end: datetime, zone: str) -> timedelta:
    """How much longer a duty really lasts than its times on the wall say: the hour that comes twice when the clocks go
    back during it, else nothing."""
    # Two folds with the same ZoneInfo compare equal in Python. Key the cache by instant.
    return _repeated_time(aware(start), aware(end), zone)


@lru_cache(maxsize=16384)
def _repeated_time(start: datetime, end: datetime, zone: str) -> timedelta:
    local = zone_info(zone)
    return max(timedelta(0), start.astimezone(local).utcoffset() - end.astimezone(local).utcoffset())


def duty_minutes(rows: list[dict], start: datetime, end: datetime, zone: str, maximum_minutes: int) -> list[dict]:
    """Staffing and reserved rooms or equipment count minutes from the start of the duty. When the clocks go back during
    it, those minutes are times on the wall: a row that reaches the end on the wall lasts until the end, and later
    boundaries move with the clock. A time that comes twice means the first of its two moments, for the end of one row and
    the start of the next alike. Returns the rows with real minutes; any other duty gets its own rows back. Apply it once.
    `maximum_minutes` is the maximum of the definition that holds these rows."""
    if all(row.get('to_minute') is None and not row.get('from_minute') for row in rows):
        return rows
    if not zone:
        raise ValueError('Minutes of a duty need the time zone they are read in')
    repeated = repeated_time(start, end, zone)
    if not repeated:
        return rows
    minute, local, start, end = timedelta(minutes=1), zone_info(zone), aware(start), aware(end)
    first, last = start.astimezone(local), end.astimezone(local)
    clock, real = first.replace(tzinfo=None), (end - start) // minute
    wall = real - repeated // minute
    # Two kinds keep their stored minutes, but only while the maximum covers the real length, so that rows can reach the
    # real end: a duty that begins and ends inside the hour that comes twice, where the wall says nothing useful, and rows
    # of which one begins after the end on the wall, so written for the real length.
    if real <= maximum_minutes and (
            all(t.replace(fold=0).utcoffset() != t.replace(fold=1).utcoffset() for t in (first, last))
            or any(row.get('from_minute', 0) >= wall for row in rows)):
        return rows

    def moment(value):
        return ((clock + value * minute).replace(tzinfo=local, fold=0).astimezone(UTC) - start) // minute

    def begin(value):  # from the end on the wall onwards it is outside the session, as on any other date
        return 0 if not value else real if value >= wall else moment(value)

    def last(value):  # beyond the real end it stays, so that the check reports it as outside the session
        return value if value is None or value > real else None if value >= wall else moment(value)
    return [{**row, 'from_minute': begin(row.get('from_minute', 0)), 'to_minute': last(row.get('to_minute'))} for row in rows]


def within_duty_duration_limit(start: datetime, end: datetime, maximum_minutes: int, zone: str) -> bool:
    """Whether a duty is within its type's maximum: by its times on the wall or by its real length. A 12-hour night
    therefore stays a 12-hour night when the clocks change. Hours worked, rest and pay always count the real length."""
    return aware(end) - aware(start) <= timedelta(minutes=maximum_minutes) + repeated_time(start, end, zone)


def duration_refusal(name: str, start: datetime, end: datetime, maximum_minutes: int, zone: str) -> str:
    """The limit that a duty breaks, where it is set, and why this date differs from others."""
    hours = lambda span: f'{span.total_seconds() / 3600:.2f}'.rstrip('0').rstrip('.')
    longer = ', because the clocks go back during it' if repeated_time(start, end, zone) else ''
    return (f'This session lasts {hours(aware(end) - aware(start))} hours{longer}. The duty type {name} allows '
            f'{hours(timedelta(minutes=maximum_minutes))} (Configuration › Duty types).')


def configured_duration_refusal(name: str, definition: dict) -> str:
    timing = definition['default_timing']
    return f'These are not the full hours of the duty type {name}, {timing["start_time"]}–{timing["end_time"]} (Configuration › Duty types).'


def configured_duration_matches(definition: dict, start: datetime, end: datetime, zone: str) -> bool:
    """Configured clocks define a complete duty; elapsed hours still govern rest/workload."""
    duration = configured_wall_duration(definition)
    if duration is None:
        return True
    local = zone_info(zone)
    span = aware(end).astimezone(local).replace(tzinfo=None) - aware(start).astimezone(local).replace(tzinfo=None)
    return span == duration

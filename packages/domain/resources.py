"""Opening-window and fungible-resource evaluation, shared by every planner path.

No holiday, equipment quantity or clinical entitlement is inferred from a label.
Calendars use explicit local day windows; resource reservations use elapsed instants, resolved by `time.duty_minutes`.
"""

from .recurrence import inactive
from calendar import day_name
from collections import defaultdict
from datetime import date, timedelta
from zoneinfo import ZoneInfo
from .time import aware, duty_minutes, local_midnight, local_stamp, overlaps, duration_hours
from .date_sets import DateSetRangeError, matching_date_sets, prepare_date_sets


def date_set_rule(calendar, day, date_sets=None, *, data=None):
    """The first matching set rule wins; opening evaluation applies dated overrides first."""
    definition = calendar['definition']
    if any(override['on'] == day.isoformat() for override in definition.get('overrides', [])):
        return None
    rules = definition.get('date_set_rules', [])
    if not rules:
        return None
    source = data if data is not None else {'date_sets': date_sets or {}}
    for rule in rules:
        if matching_date_sets(source, day, [rule['date_set_id']], rule.get('entry_names')):
            return rule
    return None


def date_set_closes(calendar, start, end, date_sets=None, *, data=None):
    """Skip only closed days; partial opening conflicts remain for validation."""
    if not calendar['definition'].get('date_set_rules'):
        return False
    zone = ZoneInfo(calendar['definition']['timezone'])
    first, last = start.astimezone(zone).date(), (end - timedelta(microseconds=1)).astimezone(zone).date()
    overrides = {override['on']: override for override in calendar['definition'].get('overrides', [])}
    for n in range((last - first).days + 1):
        day = first + timedelta(days=n)
        opening = overrides.get(day.isoformat()) or date_set_rule(calendar, day, date_sets, data=data)
        if opening is not None and not opening['windows']:
            return True
    return False


def _opening_time(day, clock, zone):
    """00:00 and 24:00 are the edges of the local day, also where the clocks change at midnight."""
    if clock in ("00:00", "24:00"):
        return local_midnight(day + timedelta(days=clock == "24:00"), zone)
    return local_stamp(day, clock, zone)


def closed_intervals(calendar: dict, start, end, date_sets=None, *, data=None):
    """Return exact uncovered instants; a date override replaces that entire weekday.

    00:00 and 24:00 are the edges of the local day. Any other ambiguous/nonexistent local boundary
    raises ValueError, to be presented as an unresolved blocking finding instead of guessing an
    offset or approving cover.
    """
    return _calendar_gaps(calendar, start, end, date_sets, data=data)[0]


def _calendar_gaps(calendar, start, end, date_sets=None, *, data=None, explain_closures=False):
    """Evaluate the same windows for validation and any closed-day evidence."""
    definition = calendar["definition"]
    zone = definition["timezone"]
    first = start.astimezone(ZoneInfo(zone)).date()
    last = (end - timedelta(microseconds=1)).astimezone(ZoneInfo(zone)).date()
    if data is None:
        data = {'date_sets': date_sets or {}}
        data['_date_set_cache'] = prepare_date_sets(data, first, last)
    weekly = {d["weekday"]: d["windows"] for d in definition["week"]}
    overrides = {d["on"]: d for d in definition["overrides"]}
    windows = []
    closed_days = []
    for n in range((last - first).days + 1):
        day = first + timedelta(days=n)
        if not calendar.get("active", True) or day < date.fromisoformat(calendar["starts_on"]):
            continue
        if calendar.get("ends_on") and day >= date.fromisoformat(calendar["ends_on"]):
            continue
        override = overrides.get(day.isoformat())
        rule = date_set_rule(calendar, day, date_sets, data=data) if override is None else None
        replacement = override if override is not None else rule
        opening = replacement['windows'] if replacement is not None else weekly.get(day.weekday(), [])
        if explain_closures and not opening and (replacement is not None or weekly):
            if replacement is not None:
                label = (override.get('label') if override is not None else
                         data.get('date_sets', {}).get(rule['date_set_id'], {}).get('name'))
                reason = f'for “{label}”' if label else f'on {day.isoformat()}'
            else:
                reason = f'on {day_name[day.weekday()]}s'
            a = start if day == first else local_midnight(day, zone)
            b = end if day == last else local_midnight(day + timedelta(days=1), zone)
            if a < b:
                closed_days.append((day, a, b, reason))
        for window in opening:
            a = _opening_time(day, window["start_time"], zone)
            b = _opening_time(day, window["end_time"], zone)
            if a < b and overlaps(a, b, start, end):
                windows.append((max(a, start), min(b, end)))
    gaps, cursor = [], start
    for a, b in sorted(windows):
        if a > cursor:
            gaps.append((cursor, a))
        cursor = max(cursor, b)
    if cursor < end:
        gaps.append((cursor, end))
    return gaps, closed_days


def check_calendar(data, calendar_id, start, end, shift_id, add, owner):
    calendar = data.get("operating_calendars", {}).get(calendar_id)
    if calendar is None:
        add("CALENDAR_UNKNOWN", "A referenced opening calendar is unavailable; opening is unresolved",
            shift_id, a=start, b=end, extra=owner)
        return
    location_name = data.get('locations', {}).get(owner.get('location_id'), {}).get('name')
    try:
        gaps, closed_days = _calendar_gaps(calendar, start, end, data=data, explain_closures=bool(location_name))
    except DateSetRangeError:
        add("CALENDAR_DATE_SET_UNRESOLVED", "An opening date set is outside the supported calendar range; review this calendar",
            shift_id, a=start, b=end, extra={**owner, "calendar_id": calendar_id})
        return
    except (ValueError, KeyError):
        add("CALENDAR_TIME_UNRESOLVED", "Opening boundaries require an unambiguous local time; review this calendar",
            shift_id, a=start, b=end, extra={**owner, "calendar_id": calendar_id})
        return
    for a, b in gaps:
        message = "The required interval is outside configured opening windows"
        explanation = None
        closures = {day: reason for day, lo, hi, reason in closed_days if overlaps(a, b, lo, hi)}
        if closures:
            message = ' '.join(f'“{location_name}” is closed {reason}.' for reason in dict.fromkeys(closures.values()))
            # The display evidence names the closure while the finding's constraint identity stays the same.
            explanation = {'display': {'closed_days': [day.isoformat() for day in closures]}}
        add("CALENDAR_CLOSED", message, shift_id, a=a, b=b,
            extra={**owner, "calendar_id": calendar_id}, explanation=explanation)


def resource_intervals(shift, definition, zone):
    demands = definition.get("resources", [])
    if not demands:
        return
    from .validation import maximum_duration_minutes
    start, end = aware(shift["start"]), aware(shift["end"])
    for demand in duty_minutes(demands, start, end, zone, maximum_duration_minutes(definition)):
        a = start + timedelta(minutes=demand["from_minute"])
        b = start + timedelta(minutes=demand["to_minute"]) if demand.get("to_minute") is not None else end
        yield demand, a, b, min(b, end)


def resource_timeline(entries):
    """Sweep half-open reservations; repeated demands share one live session key."""
    events = defaultdict(list)
    for sid, start, end, units in entries:
        events[start].append((sid, units))
        events[end].append((sid, -units))
    bounds = sorted(events)
    live, total = {}, 0
    for start, end in zip(bounds, bounds[1:]):
        for sid, change in events[start]:
            total += change
            live[sid] = live.get(sid, 0) + change
            if not live[sid]:
                del live[sid]
        yield start, end, total, live


def evaluate_resources(data, definitions, shifts, focus, add, ancestor_ids, valid_dates, may_reserve=lambda shift: True,
                       replay=None):
    """`may_reserve` can rule a duty out without resolving its definition.

    Without pools, each duty's checks read only its own envelope, definition and the fixed catalogue: `replay`, private
    to trials on one immutable snapshot, keeps them by duty object so an unchanged duty repeats them without work."""
    from .validation import duty_room
    report = add
    preview = data.get("_preview_openings")
    current = preview if preview is not None else data.get("_current_openings")
    opening_sources = (data,)
    if current is not None:
        live = {**current, "organisation": data["organisation"], "workspace": data.get("workspace"), "shifts": shifts}
        opening_sources = (live,) if preview is not None else (data, live)

    def opening(source, kind, ident, start, end, sid, owner):
        if calendar_id := source[kind].get(ident, {}).get("calendar_id"):
            check_calendar(source, calendar_id, start, end, sid, report, owner)

    pools = data.get("resource_pools", {})
    reservations = defaultdict(list)
    for shift in shifts:
        sid = shift["id"]
        # Other duties only add pooled reservations, which matter only when a pool is configured.
        if sid not in focus and not pools:
            continue
        if replay is not None and not pools:
            # The same duty object, envelope and opening sources: an in-place edit or new openings check afresh.
            envelope = (shift["start"], shift["end"], shift["location_id"], tuple(shift["service_ids"]))
            kept = replay.get(sid)
            if (kept is not None and kept[0] is shift and kept[1] == envelope
                    and kept[2] is preview and kept[3] is current):
                for args, kwargs in kept[4]:
                    add(*args, **kwargs)
                continue
            calls = []
            replay[sid] = (shift, envelope, preview, current, calls)

            def report(*args, calls=calls, **kwargs):
                calls.append((args, kwargs))
                add(*args, **kwargs)
        reserves = may_reserve(shift) and bool(definitions[sid].get("resources"))
        if sid not in focus and not reserves:
            continue
        start, end = aware(shift["start"]), aware(shift["end"])
        if sid in focus:
            for service_id in shift["service_ids"]:
                owner = {"service_id": service_id}
                for source in opening_sources:
                    opening(source, "services", service_id, start, end, sid, owner)
            for source in opening_sources:
                for location_id in ancestor_ids(source, shift["location_id"]):
                    opening(source, "locations", location_id, start, end, sid, {"location_id": location_id})
        for demand, a, requested_end, b in resource_intervals(shift, definitions[sid], data["organisation"]["timezone"]) if reserves else ():
            pool_id = demand["resource_pool_id"]
            pool = pools.get(pool_id)
            if sid in focus and (a >= end or requested_end > end):
                report("RESOURCE_INTERVAL_OUTSIDE_SHIFT", "A configured resource interval extends outside this session",
                    sid, extra={"resource_pool_id": pool_id})
            if a >= b:
                continue
            reservations[pool_id].append((sid, a, b, demand["units"]))
            if sid not in focus:
                continue
            if pool is None:
                report("RESOURCE_UNKNOWN", "Required resource pool is unavailable; capacity is unresolved", sid,
                    a=a, b=b, extra={"resource_pool_id": pool_id})
                continue
            if not valid_dates(pool, a, b, data["organisation"]["timezone"]):
                report("RESOURCE_INACTIVE", "Required resource pool is inactive or outside its effective interval", sid,
                    a=a, b=b, extra={"resource_pool_id": pool_id})
            area = (data.get("_duty_places") or {}).get("pools", {}).get(pool_id, pool.get("location_id"))
            if area and area not in duty_room(data, shift["location_id"])[1]:
                report("RESOURCE_LOCATION", "This pool is limited to a different location subtree", sid,
                    a=a, b=b, extra={"resource_pool_id": pool_id})
            for source in opening_sources:
                opening(source, "resource_pools", pool_id, a, b, sid, {"resource_pool_id": pool_id})
    for pool_id, entries in reservations.items():
        pool = pools.get(pool_id)
        if not pool or not any(sid in focus for sid, *_ in entries):
            continue
        for a, b, units, live in resource_timeline(entries):
            if units > pool["capacity"]:
                for sid in sorted(live.keys() & focus):
                    add("POOLED_RESOURCE_CAPACITY", "Concurrent required units exceed the resource pool capacity",
                        sid, a=a, b=b, extra={"resource_pool_id": pool_id, "required_units": units,
                                              "capacity": pool["capacity"]})


def resource_report(snapshot, zone):
    """Frozen configured reservations in the publication's time zone, never inventory availability or consumption."""
    pools = snapshot.get("resource_pools", {})
    rows = {}
    for shift in snapshot["shifts"]:
        if inactive(shift):
            continue
        for demand, start, _, end in resource_intervals(shift, shift["type_snapshot"]["definition"], zone):
            if start >= end:
                continue
            pid = demand["resource_pool_id"]
            pool = pools.get(pid, {})
            row = rows.setdefault(pid, {"resource_pool_id": pid, "name": pool.get("name", "Unresolved resource"),
                "capacity_at_publication": pool.get("capacity"), "unit_hours": 0.0, "peak_required_units": 0,
                "_intervals": [], "_shifts": set()})
            row["unit_hours"] += duration_hours(start, end) * demand["units"]
            row["_intervals"].append((shift["id"], start, end, demand["units"]))
            row["_shifts"].add(shift["id"])
    for row in rows.values():
        intervals = row.pop("_intervals")
        row["peak_required_units"] = max((units for _, _, units, _ in resource_timeline(intervals)), default=0)
        row["unit_hours"] = round(row["unit_hours"], 4)
        row["sessions"] = len(row.pop("_shifts"))
    return {"metric_version": "resource-reservations-v1", "basis": "Frozen configured reservations, not actual equipment use or availability",
            "rows": sorted(rows.values(), key=lambda r: (r["name"], r["resource_pool_id"]))}

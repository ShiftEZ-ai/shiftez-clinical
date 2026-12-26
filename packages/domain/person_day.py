"""Which rule lines hold for one person on one day: the rota check's own answer for the sessions that day could have.

Quotas ask a different question (conditions.scope_has_duty_witness): whether a person belongs to a line at all. That
answer leaves a line's days and hours out on purpose, so it cannot say what holds on a Monday.
"""
from datetime import datetime, time, timedelta
from itertools import combinations

from .conditions import (ScopeContextLimit, SubjectContextBudgetExhausted, _requirements, absolute_values, scope_applies,
                         selector_scopes)
from .time import LocalTimeUnresolved, aware, zone_info
from .validation import (ancestor_ids, applicable_restriction_intervals, duty_room, person_rows, policy_applies, scope_intervals,
                         within_dates)

CLOCK_FIELDS = ('weekdays', 'start_time', 'end_time')
# What a commitment's count reads from the duty type, by what it counts.
COUNTED_FIELDS = {'session_units': ('session_units', 'session_unit_basis'), 'workload_credit': ('workload_credit_per_hour',),
                  'training_credit': ('training_credit_per_hour',)}
SETUP_FIELDS = ('service_ids', 'location_ids', 'assignment_type_ids')
MAX_CLINICS = 12  # ShiftInput.service_ids
MAX_SESSIONS = 4096


def _condition_lines(scopes):
    nodes = [line for scope in scopes for line in _requirements(scope)]
    while nodes:
        node = nodes.pop()
        if 'conditions' in node:
            nodes.extend(node['conditions'] or ())
        else:
            yield node


def _possible_sessions(data, scope, person_id, department_id, a, b, kind=None, commitment=None):
    """One session for every combination of duty type (or only `kind`), place and clinics this scope can tell apart,
    fewest clinics first; for a duty commitment's rule also those that its count can tell apart."""
    commitment = commitment or {}
    named, reads_skills = {field: [] for field in SETUP_FIELDS}, bool(commitment.get('participation'))
    counted = COUNTED_FIELDS.get(commitment.get('metric'), ()) + ('supervision',) * reads_skills
    if commitment.get('assignment_type_ids'):
        named['assignment_type_ids'].append(set(commitment['assignment_type_ids']))
    for line in _condition_lines(selector_scopes(data.get('policies', []), [scope], data.get('_line_index_cache'))):
        if line['field'] in named:
            values = absolute_values(line) or ()
            # "All of" needs each value; every other operator only asks whether one of them is there.
            named[line['field']] += [{v} for v in values] if line.get('op') == 'all' else [set(values)]
        reads_skills |= line['field'] == 'capability_ids'
    skills = {}
    for grant in person_rows(data, 'grants', person_id) if reads_skills else ():
        if grant.get('service_id') and not grant.get('revoked'):
            skills.setdefault(grant['service_id'], set()).add(
                (grant['capability_id'], str(grant.get('starts_on')), str(grant.get('ends_on'))))

    def distinct(rows, field, more, held=lambda rid: {rid}):
        found = {}
        for rid, row in sorted(data.get(rows, {}).items()):
            if row.get('department_id') == department_id:
                found.setdefault((tuple(bool(held(rid) & names) for names in named[field]), more(rid, row)), rid)
        return list(found.values())

    def setup(row):
        definition = row.get('definition') or {}
        return (definition.get('purpose', 'staffed'), bool(definition.get('allow_shared_services')),
                tuple(sorted(definition.get('allowed_location_type_ids') or ())), str([definition.get(field) for field in counted]))
    types = [(tid, *setup(data['types'][tid])) for tid in [kind] * bool(kind) or distinct('types', 'assignment_type_ids', lambda _, row: setup(row))]
    places = distinct('locations', 'location_ids', lambda lid, _: duty_room(data, lid)[0], lambda lid: set(ancestor_ids(data, lid)))
    clinics = distinct('services', 'service_ids', lambda sid, _: frozenset(skills.get(sid, ())))
    for size in range(min(MAX_CLINICS, len(clinics)) + 1):
        for tid, purpose, shared, permitted, _ in types:
            if size == 0 and purpose == 'staffed' or size > 1 and not shared:
                continue
            for lid in places:
                if permitted and duty_room(data, lid)[0] not in permitted:
                    continue
                for service_ids in combinations(clinics, size):
                    # Nobody is known yet as the usual person of a session that does not exist.
                    yield {'id': 'possible-session', '_quota_subject_context': True, 'assignment_type_id': tid,
                           'location_id': lid, 'service_ids': service_ids, 'start': a, 'end': b}


def _sessions_to_try(data, *of):
    """The possible sessions, each paid from the budget that all lines of one request share with the quota reader."""
    budget = data.get('_quota_subject_context_budget')
    for tried, session in enumerate(_possible_sessions(data, *of)):
        spent = budget is not None and budget[0] <= 0
        if tried >= MAX_SESSIONS or spent:
            raise (SubjectContextBudgetExhausted if spent else ScopeContextLimit)(
                'These clinic-scoped quota conditions need a narrower scope or separate reconciliation')
        if budget is not None:
            budget[0] -= 1
        yield session


def _in_period(rule, a, b, zone):
    return rule['kind'] not in ('block_quota', 'balance_goal') or within_dates(
        {field: rule.get(field) for field in ('starts_on', 'ends_on')}, a, b, zone)


def _without_leave(copy):
    definition = copy['definition']
    return {**copy, 'definition': {**definition, 'rule': {**definition['rule'], 'leave_buffer_days': None}}}


def _commitment(copy):
    rule = copy['definition']['rule']
    return rule if rule['kind'] == 'block_quota' else None


def holds_on_day(data, copy, person_id, a, b):
    """Whether a rule copy (conditions.active_rules) applies to this person in some session within the local day [a, b).
    A session that runs past midnight is asked about on its own (`night_duty`).

    A line that depends on the person's leave is included without reading their leave, which not every reader may see.
    Raises ScopeContextLimit when too many kinds of session would have to be tried: then neither answer is known."""
    from .quotas import counted_periods, session_contributes
    zone, rule, scope = data['organisation']['timezone'], copy['definition']['rule'], copy['definition']['scope']
    if not within_dates(copy, a, b, zone) or not _in_period(rule, a, b, zone):
        return False
    # What depends on the session counts as met here, so "no" is final whatever the session is.
    if not scope_applies({**data, '_project_clinic_skills': {person_id}}, scope, person_id, None, a, b):
        return False
    clocks = [{field: scope[field] for field in CLOCK_FIELDS if field in scope}]
    if rule['kind'] == 'restriction':  # "no duties" can have days and hours of its own
        clocks.append({field: rule[field] for field in CLOCK_FIELDS})
    try:
        windows = [(a, b)]
        for clock in clocks:
            windows = [found for lo, hi in windows for found in scope_intervals(data, clock, None, lo, hi)]
        if not windows:
            return False
        commitment = _commitment(copy)
        periods = counted_periods(data, copy, person_id, a, b) if commitment else ()
        if commitment and not periods:
            return False
        return any(scope_applies(data, scope, person_id, shift, *windows[0]) and (
                       not commitment or any(session_contributes(data, periods, person_id, shift, *window) for window in windows))
                   for shift in _sessions_to_try(data, scope, person_id, copy['department_id'], a, b, None, commitment))
    except LocalTimeUnresolved:  # its hours begin or end at a time that the clocks skip or repeat
        day = a.astimezone(zone_info(zone)).weekday()
        return all(day in clock.get('weekdays', range(7)) for clock in clocks)


def night_duties(data, sessions, day, a, b):
    """The duties the department really has that begin on this local day [a, b) and run past its end, the earliest end
    first: these sessions, and duty types whose usual times cross midnight.

    A duty belongs to the day it begins on, as in the check. One that began the evening before is therefore part of the
    day before, also for the lines that it only meets after midnight."""
    zone = zone_info(data['organisation']['timezone'])
    found = [{**row, 'start': aware(row['start']), 'end': aware(row['end'])} for row in sessions]
    for tid, row in sorted(data['types'].items()):
        timing = (row.get('definition') or {}).get('default_timing') if row.get('active', True) else None
        if timing and timing['end_time'] <= timing['start_time']:
            start, end = (aware(datetime.combine(at, time.fromisoformat(timing[field]), zone)) for at, field in (
                (day, 'start_time'), (day + timedelta(days=1), 'end_time')))
            found.append({'assignment_type_id': tid, 'start': start, 'end': end})
    return sorted((duty for duty in found if a <= duty['start'] < b < duty['end']),
                  key=lambda duty: (duty['end'], duty['start'], duty['assignment_type_id']))


def night_duty(data, copy, person_id, duties):
    """The first of these `night_duties` that the rota check applies this copy to, or counts for it, else None. Raises
    ScopeContextLimit as `holds_on_day` does."""
    from .quotas import counted_periods, session_contributes
    zone = data['organisation']['timezone']
    commitment = _commitment(copy)
    restriction = _without_leave(copy) if copy['definition']['rule']['kind'] == 'restriction' else None
    counted = {}  # the periods by the days that a duty touches: many duties of one night touch the same
    for duty in duties:
        start, end = duty['start'], duty['end']
        if not _in_period(copy['definition']['rule'], start, end, zone) or commitment and not within_dates(copy, start, end, zone):
            continue
        sessions = [duty] if 'service_ids' in duty else _sessions_to_try(
            data, copy['definition']['scope'], person_id, copy['department_id'], start, end,
            duty['assignment_type_id'], commitment)
        try:
            days = tuple(at.astimezone(zone_info(zone)).date() for at in (start, end - timedelta(microseconds=1)))
            if commitment and days not in counted:
                counted[days] = counted_periods(data, copy, person_id, start, end)
            periods = counted.get(days, ())
            for session in sessions if periods or not commitment else ():
                # Whom a commitment counts a duty for is the count's own question: a maximum also takes what they are when it starts.
                if session_contributes(data, periods, person_id, session, start, end) if commitment else (
                        policy_applies(data, copy, person_id, session, start, end) and (restriction is None or next(
                            applicable_restriction_intervals(data, restriction, person_id, session, start, end), None))):
                    return duty
        except LocalTimeUnresolved:
            return duty  # rather one line too many than one left out
    return None

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, timedelta
from zoneinfo import ZoneInfo
from packages.contracts.schemas import DutySeriesDefinition, SeriesDefinition
from packages.domain.time import (LocalTimeChoiceMismatch, LocalTimeUnresolved, aware, local_stamp, local_midnight,
                                  merge_intervals, overlaps)

SERIES_STATE_FIELDS = ('closed', 'closure_reason', 'usual_assignee_unavailability')


def series_edit_defaults(definition):
    # Older clients omit these fields. An explicitly supplied empty override map clears it.
    return {'usual_assignees_fixed': definition.get('usual_assignees_fixed', False),
            'time_overrides': definition.get('time_overrides', {})}


def stored_series_definition(definition):
    return DutySeriesDefinition.model_validate({**series_edit_defaults(definition), **definition})


def series_definition(shift):
    return (shift.get('series_snapshot') or {}).get('definition') or {}


def usual_assignee_ids(shift):
    return frozenset(series_definition(shift).get('default_person_ids', []))


def inactive(shift):
    return shift.get('cancelled', False) or shift.get('closed', False)


def usual_assignee_fixed(shift, person_id):
    return series_definition(shift).get('usual_assignees_fixed', False) and person_id in usual_assignee_ids(shift)


def series_candidate_allowed(data, shift, person_id):
    cache = data.get('_series_candidate_cache')
    key = (shift['id'], person_id)
    if cache is not None and key in cache:
        return cache[key]
    if not series_definition(shift).get('usual_assignees_fixed', False) or person_id in usual_assignee_ids(shift):
        result = True
    else:
        from .validation import participation_for
        result = participation_for(data, person_id, shift, aware(shift['start']), aware(shift['end'])) == 'trainee'
    if cache is not None:
        cache[key] = result
    return result


def _recorded_absences(data, pid):
    from .validation import person_rows
    zone = data['organisation']['timezone']
    for row in person_rows(data, 'availability', pid):
        yield aware(row['start']), aware(row['end']), ('UNAVAILABLE', row.get('id'))
    for row in person_rows(data, 'rotations', pid):
        if not row.get('department_available', True):
            lo = local_midnight(date.fromisoformat(row['starts_on']), zone)
            hi = local_midnight(date.fromisoformat(row['ends_on']), zone) if row.get('ends_on') else None
            yield lo, hi, ('EXTERNAL_ROTATION', None)


def series_placement_allowed(data, shift, person_id, *, existing_people=None):
    """Apply the recurring pool to new placements on this duty."""
    if existing_people is not None and person_id in existing_people:
        return True
    return series_candidate_allowed(data, shift, person_id) or (
        existing_people is None and any(p['person_id'] == person_id for p in shift.get('participants', ())))


def usual_assignee_unavailability(data, shift):
    """Recorded absence of configured usual people, independent of closure and assignment choices."""
    a, b = aware(shift['start']), aware(shift['end'])
    absent = []
    for pid in sorted(usual_assignee_ids(shift)):
        intervals, codes = [], set()
        for lo, hi, (code, _) in _recorded_absences(data, pid):
            hi = hi or b
            if overlaps(a, b, lo, hi):
                intervals.append((max(a, lo), min(b, hi)))
                codes.add(code)
        if intervals:
            absent.append({'person_id': pid, 'codes': sorted(codes),
                           'fully_unavailable': merge_intervals(intervals) == [(a, b)]})
    return absent


def series_state(data, shift):
    definition = series_definition(shift)
    usual = usual_assignee_ids(shift)
    if not usual or not (definition.get('usual_assignees_fixed') or definition.get('close_when_all_usual_unavailable')):
        return {'closed': False, 'closure_reason': None, 'usual_assignee_unavailability': []}
    absent = usual_assignee_unavailability(data, shift)
    # shortcut: `close_when_all_usual_unavailable` remains in versioned definitions for
    # compatibility, but an absence never removes a required place. Closing is an
    # explicit coordinator action (`shift.action`/`publication.change`), so this
    # derived state is informational only and must stay open.
    return {'closed': False, 'closure_reason': None, 'usual_assignee_unavailability': absent}


def _overlap_lookup(rows):
    rows = sorted(rows, key=lambda row: row[0])
    starts, latest_ends = [], []
    for lo, hi, _ in rows:
        starts.append(lo)
        latest_ends.append(max(hi, latest_ends[-1]) if latest_ends else hi)

    def lookup(a, b):
        return [row for row in rows[bisect_right(latest_ends, a):bisect_left(starts, b)] if a < row[1]]

    return lookup


def _proposal_absences(data, people, start, end):
    from .rule_lines import named_people

    events = defaultdict(set)
    for fact in data.get('scheduling_facts', ()):
        if fact.get('event_occurrence_id') and fact['kind'] == 'protected_time' and fact['status'] == 'active' and fact['on']:
            detail = fact['data']
            lo, hi = (aware(detail['interval'][key]) for key in ('start', 'end'))
            for pid in named_people(detail['line']):
                events[pid].add((lo, hi, ('TRAINING', None)))
    return {pid: _overlap_lookup((a, b or end, reason)
            for a, b, reason in [*_recorded_absences(data, pid), *events[pid]]
            if a < end and start < (b or end)) for pid in people}


def _proposal_away(shift, absences, a, b):
    rows = []
    for pid in sorted(usual_assignee_ids(shift)):
        evidence = absences[pid](a, b)
        if merge_intervals((max(a, lo), min(b, hi)) for lo, hi, _ in evidence) != [(a, b)]:
            return []
        codes = {code for _, _, (code, _) in evidence}
        reason_ids = sorted({ident for _, _, (_, ident) in evidence}) if (
            codes == {'UNAVAILABLE'} and all(ident for _, _, (_, ident) in evidence)) else []
        rows.append({'person_id': pid, 'code': 'EXTERNAL_ROTATION' if codes == {'EXTERNAL_ROTATION'} else 'UNAVAILABLE',
                     'start': shift['start'], 'end': shift['end'], '_availability_ids': reason_ids})
    return rows


def _cover_index(data, policies, start, end):
    from .conditions import counting_views
    from .validation import ancestor_ids, session_scope, within_dates

    zone = data['organisation']['timezone']
    groups = defaultdict(list)
    for policy in counting_views(data, policies):
        scope = session_scope(policy['definition']['scope'])
        department = policy['department_id']
        if not within_dates(policy, start, end, zone):
            continue
        if scope.get('assignment_type_id'):
            keys = [('type', scope['assignment_type_id'])]
        elif services := scope.get('service_ids') or ([scope['service_id']] if scope.get('service_id') else []):
            keys = [('service', service) for service in services]
        elif scope.get('location_id'):
            keys = [('location', scope['location_id'])]
        else:
            keys = [('all', None)]
        lo = local_midnight(date.fromisoformat(policy['starts_on']), zone) if policy.get('starts_on') else start
        hi = local_midnight(date.fromisoformat(policy['ends_on']), zone) if policy.get('ends_on') else end
        for key in keys:
            groups[department, key].append((lo, hi, (policy, scope)))
    groups = {key: _overlap_lookup(rows) for key, rows in groups.items()}
    live_locations = (data.get('_current_safety_scope_inputs') or {}).get('locations')

    def rules_for(shift, a, b):
        typ = shift['assignment_type_id']
        department = data['types'][typ]['department_id']
        location = shift['location_id']
        ancestors = ancestor_ids(data, location)
        if live_locations:
            ancestors.extend(ancestor_ids({'locations': live_locations}, location))
        keys = [('all', None), ('type', typ), *[('service', sid) for sid in shift['service_ids']],
                *[('location', lid) for lid in dict.fromkeys(ancestors)]]
        return {id(policy): (policy, scope) for key in keys if (lookup := groups.get((department, key)))
                for _, _, (policy, scope) in lookup(a, b)}.values()

    return rules_for


def _proposal_requirements(data, shift, start, end, rules, overlapping_shifts, cuts_for, presence):
    from . import leadership
    from .conditions import reported_rule_id
    from .validation import (duty_requirements, effective_type_definition, is_open_extra_cover, is_trainee,
                             required_supervisors, rule_coverage_people, staffing_applies, staffing_counts,
                             staffing_peers, trainee_cap)

    lines = {}

    def add(kind, name, minimum, policy=None, pooled=False, key=None):
        if minimum <= 0:
            return
        rule_id = reported_rule_id(policy) if policy else None
        line = (policy.get('template_line') or {}).get('line') if policy else None
        key = kind, rule_id, line, key
        if key not in lines or lines[key]['minimum'] < minimum:
            lines[key] = {'kind': kind, 'rule_id': rule_id, 'name': name, 'line': line,
                          'minimum': minimum, 'pooled': pooled}

    definition = effective_type_definition(data, shift)
    capabilities = data.get('_duty_capabilities') or data['capabilities']
    empty_extra = is_open_extra_cover(definition) and not shift['participants']
    own_bounds = sorted({start, end, *(t for t in cuts_for(shift) if start < t < end)})
    for a, b in zip(own_bounds, own_bounds[1:]):
        for req in duty_requirements(definition, start, end, a, b):
            if not is_open_extra_cover(definition):
                add('staffing', 'Session staffing', req['minimum'])
            if not empty_extra:
                for clause in req['capabilities']:
                    ident = clause['capability_id']
                    add('capability', capabilities.get(ident, {}).get('name') or 'Required skill',
                        clause['minimum'], key=ident)
                if req['distinct_capability_seats']:
                    add('capability', 'Distinct qualified people', sum(c['minimum'] for c in req['capabilities']))
        if supervision := definition.get('supervision'):
            trainees = sum(is_trainee(data, supervision, p, a, b) for p in
                           rule_coverage_people(data, shift, a, b, presence=presence, definition=definition))
            capacity = trainee_cap(supervision['trainees_per_supervisor'], trainees)
            add('supervision', 'Qualified supervision', required_supervisors(trainees, capacity))
        elif any((p['participation'] == 'trainee' or p.get('supervisor_person_id'))
                 and any(lo <= a and b <= hi for lo, hi in presence[shift['id'], p['person_id']])
                 for p in shift['participants']):
            add('supervision', 'Qualified supervision', 1)
    if not empty_extra:
        for req in leadership.requirements(data, shift, start, end):
            if req.get('minimum'):
                policy = req.get('policy')
                add('leadership', policy['name'] if policy else 'Team leadership', req['minimum'], policy)

    for policy, scope in rules(shift, start, end):
        rule = policy['definition']['rule']
        pooled = rule.get('aggregation') == 'service_group'
        pooled_trigger = pooled and (rule.get('when_person_ids') or rule.get('when_conditions'))
        peers = staffing_peers(data, policy, start, end, shifts=overlapping_shifts) if pooled_trigger else [shift]
        bounds = sorted({*own_bounds, *(t for peer in peers if peer is not shift
                                        for t in cuts_for(peer) if start < t < end)})
        for a, b in zip(bounds, bounds[1:]):
            if not staffing_applies(data, policy, shift, a, b, scope=scope):
                continue
            active_peers = staffing_peers(data, policy, a, b, shifts=peers) if pooled_trigger else peers
            for detail in staffing_counts(data, policy, shift, a, b, peers=active_peers, presence=presence, include_credit=False):
                add('cover', policy.get('name') or 'Cover rule', detail['required'], policy, pooled)
    return list(lines.values())


def closure_proposal(data, start, end):
    """Offer editable sessions whose usual people are away for the entire duty."""
    from . import leadership
    from .conditions import COVER_AUTHORITY_KEYS, active_rules
    from .date_sets import prepare_date_sets
    from .validation import (TrialPresence, coverage_boundaries, coverage_boundary_inputs, effective_type_definition,
                             index_person_rows, supervision_commitments)

    focus = set(data['focus_ids'])
    candidates = [row for row in data['shifts'] if row['id'] in focus
                  and not inactive(row) and not row.get('locked') and start <= aware(row['start']) < end
                  and usual_assignee_ids(row)]
    if not candidates:
        return []
    # Prepared callers may carry mutable evaluation caches. This read owns its own.
    context = {key: value for key, value in data.items() if not key.startswith('_')
               or key in (*COVER_AUTHORITY_KEYS, '_draft_type_safety', '_catalogue_v2_materialized')}
    finish = max(aware(row['end']) for row in candidates)
    zone = ZoneInfo(context['organisation']['timezone'])
    days = start.astimezone(zone).date(), (finish - timedelta(microseconds=1)).astimezone(zone).date()
    context.update(_person_rows=index_person_rows(context), _line_index_cache={}, _scope_interval_cache={},
                   _restriction_interval_cache={}, _date_set_cache=prepare_date_sets({**context, 'workspace': None}, *days))
    context['policies'] = context['_active_policies'] = active_rules(data['policies'], context=context)
    context['_supervision_commitments'] = supervision_commitments(context)
    leadership.prepare(context)
    absences = _proposal_absences(context, set().union(*(usual_assignee_ids(row) for row in candidates)), start, finish)
    cover = [p for p in context['policies'] if p['definition']['rule']['kind'] == 'minimum_cover'
             and p['definition']['severity'] == 'mandatory']
    rules = _cover_index(context, cover, start, finish)
    lookup = _overlap_lookup((aware(row['start']), aware(row['end']), row) for row in context['shifts'] if not inactive(row))
    inputs, bounds = coverage_boundary_inputs(context), {}
    presence = TrialPresence({row['id']: row for row in context['shifts']})

    def boundaries(row):
        if row['id'] not in bounds:
            a, b = aware(row['start']), aware(row['end'])
            points = coverage_boundaries(context, row, a, b, inputs=inputs, presence=presence)
            if effective_type_definition(context, row).get('supervision'):
                for person in row['participants']:
                    for other, lo, hi in context['_supervision_commitments'].get(person['person_id'], ()):
                        if other != row['id'] and overlaps(a, b, lo, hi):
                            points.update(t for t in (lo, hi) if a < t < b)
            bounds[row['id']] = points
        return bounds[row['id']]

    proposal = []
    for shift in sorted(candidates, key=lambda row: (aware(row['start']), row['id'])):
        a, b = aware(shift['start']), aware(shift['end'])
        if away := _proposal_away(shift, absences, a, b):
            lines = _proposal_requirements(context, shift, a, b, rules, [row for _, _, row in lookup(a, b)],
                                           boundaries, presence)
            proposal.append({'shift_id': shift['id'], 'start': shift['start'], 'end': shift['end'],
                             'service_ids': list(shift['service_ids']), 'location_id': shift['location_id'],
                             'assignment_type_id': shift['assignment_type_id'], 'away': away,
                             'required_by': lines, 'selected': not lines})
    return proposal


def with_series_state(data, *, cache=False):
    from .validation import PERSON_ROWS, index_person_rows
    def dynamic(shift):
        definition = series_definition(shift)
        return not shift.get('series_state_frozen') and (definition.get('usual_assignees_fixed')
                or definition.get('close_when_all_usual_unavailable')
                or shift.get('usual_assignee_unavailability') or shift.get('closure_reason') == 'usual_assignees_unavailable')
    previous = data.get('_series_state_cache')
    reuse = cache or previous is not None
    if previous is None and not any(dynamic(shift) for shift in data['shifts']):
        return data
    # Index rows retain their dictionaries; only membership/rekeying needs a new index, while absence edits need new states.
    row_key = tuple(tuple((id(row), row['person_id']) for row in data.get(name, ())) for name in PERSON_ROWS) if reuse else None
    absence_key = (data['organisation']['timezone'],
                   tuple((row['person_id'], row['start'], row['end']) for row in data.get('availability', ())),
                   tuple((row['person_id'], row.get('department_available', True), row['starts_on'], row.get('ends_on'))
                         for row in data.get('rotations', ()))) if reuse else None
    indexed = (previous['person_rows'] if previous is not None and previous['row_key'] == row_key
               else index_person_rows(data))
    states = (previous['states'] if previous is not None and previous['absence_key'] == absence_key else {})
    context = {**data, '_person_rows': indexed}
    additions, shifts = {}, []
    for shift in data['shifts']:
        if not dynamic(shift):
            shifts.append(shift)
            continue
        definition = series_definition(shift)
        key = (shift['start'], shift['end'], shift.get('cancelled', False), tuple(definition.get('default_person_ids', ())),
               bool(definition.get('usual_assignees_fixed')), bool(definition.get('close_when_all_usual_unavailable')))
        state = states.get(key)
        if state is None:
            if key not in additions:
                additions[key] = series_state(context, shift)
            state = additions[key]
        shifts.append({**shift, **state} if any(shift.get(field) != state[field] for field in SERIES_STATE_FIELDS) else shift)
    result = {**data, 'shifts': shifts}
    if not reuse:
        return result
    return {**result, '_person_rows': indexed, '_series_state_cache': {
        'row_key': row_key, 'absence_key': absence_key, 'person_rows': indexed,
        'states': {**states, **additions} if additions else states}}

MAX_PREVIEW_DAYS = 366

def expand(definition: SeriesDefinition, starts_on: date, ends_on: date | None) -> list[dict]:
    return [{'start': row['start'], 'end': row['end']} for row in expand_dated(definition, starts_on, ends_on)]


def occurrence_timing(definition, day, by_day=None, excluded=None):
    if by_day is None:
        by_day = {timing.weekday: timing for timing in definition.days}
    if excluded is None:
        excluded = definition.excluded_dates
    timing = by_day.get(day.weekday())
    # Anchor is explicit, independent of today and the requested viewport.
    week = (day - definition.anchor).days // 7
    if timing is None or day in excluded or week % definition.interval_weeks:
        return None
    occurrence = definition.month_occurrence
    if occurrence == -1 and (day + timedelta(days=7)).month == day.month:
        return None
    if occurrence is not None and occurrence != -1 and (day.day - 1) // 7 + 1 != occurrence:
        return None
    return timing


def occurrence_endpoints(day, timing):
    overnight = timing.end_time != '24:00' and timing.end_time < timing.start_time
    return (('start', day, timing.start_time),
            ('end', day + timedelta(days=overnight), timing.end_time))


def expand_dated(definition: SeriesDefinition, starts_on: date, ends_on: date | None, time_issues=None,
                 *, invalid_choice_dates=None) -> list[dict]:
    # An ongoing template has a bounded one-year preview; drafts pass their own end.
    ends_on = ends_on or starts_on + timedelta(days=MAX_PREVIEW_DAYS)
    if not 0 < (ends_on - starts_on).days <= MAX_PREVIEW_DAYS:
        raise ValueError(f"Recurrence preview is bounded to {MAX_PREVIEW_DAYS} days")
    by_day = {d.weekday: d for d in definition.days}
    excluded = set(definition.excluded_dates)
    overrides = definition.time_overrides if isinstance(definition, DutySeriesDefinition) else {}
    results = []
    for offset in range((ends_on - starts_on).days):
        day = starts_on + timedelta(days=offset)
        timing = occurrence_timing(definition, day, by_day, excluded)
        if timing is None:
            continue
        prior_issues = len(time_issues) if invalid_choice_dates is not None and time_issues is not None else None
        try:
            stamps = _occurrence_times(day, timing, definition.timezone, overrides.get(day.isoformat()), time_issues)
        except LocalTimeChoiceMismatch:
            if invalid_choice_dates is None:
                raise
            if prior_issues is not None:
                del time_issues[prior_issues:]
            invalid_choice_dates.add(day.isoformat())
            continue
        if stamps is not None:
            results.append({**stamps, 'occurrence_on': day})
    return results


def _occurrence_times(day, timing, zone, override, time_issues):
    stamps, unresolved, adjusted = {}, [], False
    for field, local_day, clock in occurrence_endpoints(day, timing):
        choice = getattr(override, field, None)
        try:
            stamps[field] = local_stamp(local_day, clock, zone)
        except LocalTimeUnresolved as error:
            unresolved.append((field, error))
            if choice is not None:
                stamps[field] = local_stamp(local_day, clock, zone, choice)
            elif time_issues is None:
                raise
            else:
                time_issues.append({'occurrence_on': day.isoformat(), 'field': field, 'time': error.details()})
        else:
            if choice is not None and choice != stamps[field]:
                # The other endpoint can move on the same local date to keep the configured duty duration.
                local = choice.astimezone(ZoneInfo(zone))
                expected_day = local_day + timedelta(days=clock == '24:00')
                if local.date() != expected_day or local.second or local.microsecond:
                    raise LocalTimeChoiceMismatch()
                stamps[field], adjusted = choice, True
    if adjusted and not unresolved:
        raise LocalTimeChoiceMismatch()
    if len(stamps) != 2:
        return None
    if stamps['end'] <= stamps['start']:
        if unresolved and time_issues is not None:
            time_issues.extend({'occurrence_on': day.isoformat(), 'field': field, 'time': error.details()}
                               for field, error in unresolved)
            return None
        raise ValueError('End must follow start; intervals are start-inclusive/end-exclusive')
    return stamps

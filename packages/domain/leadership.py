"""One dated interpretation of the named leader role, including frozen legacy inputs."""
from datetime import date
import json

from .conditions import active_rules, change_points, safety_scope_inputs, scope_matches_throughout, scope_segments
from .staffing_selection import first_tier
from .time import aware, local_midnight
from .participation import presence_intervals


LEAD_QUALIFICATION_MESSAGE = 'This team lead does not meet who may lead this duty'
LEAD_CONTINUITY_MESSAGE = 'This team lead must cover every required interval of the duty'
LEAD_ORDER_MESSAGE = 'This team lead is outside the first eligible group on this duty'


def department_id(data, shift):
    return (shift.get('department_id') or data.get('types', {}).get(shift['assignment_type_id'], {}).get('department_id')
            or data.get('department', {}).get('id'))


def source(requirement):
    policy = requirement.get('policy')
    if policy:
        line = policy.get('template_line') or {}
        return {'policy_id': policy['id'], 'revision': policy.get('revision', 1),
                'line_id': line.get('id'), 'line_index': line.get('line'), 'slot': line.get('slot'),
                **requirement.get('origin', {})}
    return requirement['origin']


def requirement_key(requirement):
    """Stable source identity for one catalogue line across matching duties."""
    policy = requirement.get('policy')
    if policy:
        line = policy.get('template_line') or {}
        return ('policy', policy.get('id'), policy.get('revision', 1), line.get('id'),
                line.get('line'), line.get('slot'))
    legacy = requirement.get('origin') or {}
    return ('legacy', legacy.get('legacy_type_id'), legacy.get('legacy_type_revision'))


def _concurrent(requirement):
    return requirement.get('count_scope', 'duty') == 'concurrent_duties'


def concurrent_groups(data, shift, a=None, b=None):
    """Return shared line obligations as ``{start, end, requirement, duties}`` rows.

    A group is formed only from the same policy line and matching duty scope. Its
    bounds are swept from all duty and requirement boundaries, so staggered and
    partial overlaps are evaluated independently. The current duty is always in
    its own group; callers deduplicate rows by ``key/start/end``.
    """
    a, b = aware(a or shift['start']), aware(b or shift['end'])
    base = [r for r in requirements(data, shift, a, b) if _concurrent(r)]
    if not base:
        return []
    all_shifts = [s for s in data.get('shifts', ()) if s.get('id')]
    from .validation import coverage_boundaries, coverage_boundary_inputs
    boundary_inputs = coverage_boundary_inputs(data)
    rows = []
    seen = set()
    for requirement in base:
        key = requirement_key(requirement)
        matches = []
        for other in all_shifts:
            oa, ob = aware(other['start']), aware(other['end'])
            lo, hi = max(a, oa), min(b, ob)
            if lo >= hi:
                continue
            other_req = next((r for r in requirements(data, other, lo, hi)
                              if _concurrent(r) and requirement_key(r) == key), None)
            if other_req is not None:
                matches.append((other, other_req, max(lo, other_req['start']), min(hi, other_req['end'])))
        if not matches:
            continue
        points = {a, b}
        for other, req, lo, hi in matches:
            points.update((lo, hi, aware(other['start']), aware(other['end'])))
            points.update(coverage_boundaries(data, other, a, b, inputs=boundary_inputs))
            for participant in other.get('participants', ()):
                points.update(t for t in (aware(participant['start']), aware(participant['end'])) if a < t < b)
        points = sorted(t for t in points if a <= t <= b)
        for lo, hi in zip(points, points[1:]):
            duties = [(other, req) for other, req, x, y in matches if x <= lo and hi <= y]
            if not duties:
                continue
            marker = (key, lo, hi)
            if marker in seen:
                continue
            seen.add(marker)
            rows.append({'start': lo, 'end': hi, 'key': key, 'requirement': requirement, 'duties': duties})
    return rows


def is_group_anchor(data, shift, requirement, a, b):
    """Only the first duty reports a shared finding for a group interval."""
    key = requirement_key(requirement)
    peers = []
    for candidate in data.get('shifts', ()):
        lo, hi = max(aware(a), aware(candidate['start'])), min(aware(b), aware(candidate['end']))
        if lo < hi and any(requirement_key(r) == key and _concurrent(r)
                           for r in requirements(data, candidate, lo, hi)):
            peers.append(candidate)
    return not peers or shift['id'] == min(s['id'] for s in peers)


def lead_turn_pairs(data, shifts=None):
    """Return flagged assignments counted as one lead turn per shared line/person."""
    shifts = list(data.get('shifts', ()) if shifts is None else shifts)
    counted = {(shift['id'], p['person_id']) for shift in shifts for p in shift.get('participants', ())
               if p.get('team_lead')}
    if not counted:
        return counted
    # Resolve the same immutable rule set once for the whole ledger, not once per duty.
    data = {**data, 'shifts': shifts}
    prepare(data)
    seen = set()
    for shift in shifts:
        for group in concurrent_groups(data, shift):
            marker = (group['key'], group['start'], group['end'])
            if marker in seen:
                continue
            seen.add(marker)
            counted.difference_update((duty['id'], p['person_id']) for duty, p in duplicate_lead_turns(group))
    return counted


def duplicate_lead_turns(group):
    """Yield flags already credited to a person on an earlier duty in this shared group."""
    leaders = set()
    for duty, _ in group['duties']:
        for p in duty.get('participants', ()):
            if not p.get('team_lead'):
                continue
            if p['person_id'] in leaders:
                yield duty, p
            leaders.add(p['person_id'])


def _windows(data, policy, shift, a, b):
    from .validation import session_scope, scope_intervals, within_dates
    scope = session_scope(policy['definition']['scope'])
    if policy.get('department_id') and department_id(data, shift) != policy['department_id']:
        return []
    out = []
    for lo, hi in scope_intervals(data, scope, None, a, b):
        # Local dates and nested clock predicates can change within the window.
        points = {lo, hi}
        for field in ('starts_on', 'ends_on'):
            if policy.get(field):
                point = local_midnight(date.fromisoformat(str(policy[field])), data['organisation']['timezone'])
                if lo < point < hi:
                    points.add(point)
        for x, y in zip(sorted(points), sorted(points)[1:]):
            if within_dates(policy, x, y, data['organisation']['timezone']):
                out.extend((u, v) for u, v, matched in scope_segments(data, scope, None, shift, x, y) if matched)
    return out


def _policies(data):
    if '_leadership_policies' in data:
        return data['_leadership_policies']
    return [p for p in data.get('_active_policies', data.get('policies', []))
            if p['definition']['rule']['kind'] == 'team_lead_requirement'] if '_active_policies' in data else [
        p for p in active_rules(data) if p['definition']['rule']['kind'] == 'team_lead_requirement']


def prepare(data):
    """Opt in only on an immutable request/run snapshot; participant-only trials may share this preparation."""
    if '_person_rows' not in data:
        from .validation import index_person_rows
        data['_person_rows'] = index_person_rows(data)
    data.setdefault('_person_dates_cache', {})
    data.setdefault('_scope_interval_cache', {})
    data.pop('_leadership_policies', None)
    data['_leadership_policies'] = _policies(data)
    data['_leadership_cache'] = {}


def requirements(data, shift, a, b):
    a, b = aware(a), aware(b)
    cache = data.get('_leadership_cache')
    if cache is None:
        return _requirements(data, shift, a, b)
    start, end = aware(shift['start']), aware(shift['end'])
    key = shift['id'], start, end, id(shift['type_snapshot'])
    if key not in cache:
        cache[key] = _requirements(data, shift, start, end)
    return [{**r, 'start': max(a, r['start']), 'end': min(b, r['end'])}
            for r in cache[key] if a < r['end'] and r['start'] < b]


def _requirements(data, shift, a, b):
    """Duty-side obligations, never filtered by whether any person qualifies."""
    from .validation import effective_type_definition
    a, b = aware(a), aware(b)
    definition = effective_type_definition(data, shift)
    policies = _policies(data)
    if definition.get('purpose', 'staffed') != 'staffed' or not (definition.get('lead') or policies):
        return []
    receipt = next((row for row in data.get('type_lead_ownership', [])
                    if row['assignment_type_id'] == shift['assignment_type_id']
                    and row['department_id'] == department_id(data, shift)), None)
    # Ownership splits a duty that spans the cutover. Per-duty findings keep each owner's interval and citation.
    # A count conflict requires simultaneous bounds on the same interval.
    cutover = local_midnight(date.fromisoformat(str(receipt['effective_on'])), data['organisation']['timezone']) if receipt else b
    result = []
    lead = definition.get('lead')
    if lead is not None and not {'minimum', 'maximum', 'capability_ids', 'category_ids'} <= lead.keys():
        from packages.contracts.schemas import TeamLead
        lead = TeamLead.model_validate(lead).model_dump(mode='json')
    if lead and a < min(b, cutover):
        result.append({'start': a, 'end': min(b, cutover), 'minimum': lead['minimum'], 'maximum': lead['maximum'],
                       'continuity': 'continuous', 'legacy': lead,
                       'origin': {'legacy_type_id': shift['assignment_type_id'],
                                  'legacy_type_revision': shift.get('type_revision', shift['type_snapshot'].get('revision', 1))}})
    for policy in policies:
        rule = policy['definition']['rule']
        for lo, hi in _windows(data, policy, shift, a, b):
            origin = {}
            if receipt:
                # Until the explicit transfer date, the legacy type remains the sole owner.
                lo = max(lo, cutover)
                origin = {'legacy_type_id': receipt['assignment_type_id'],
                          'legacy_type_revision': receipt['source_type_revision'], 'ownership_id': receipt['id']}
            elif lead:
                # Admission requires conversion of every legacy type before new Rules can own it.
                continue
            if lo < hi:
                result.append({'start': lo, 'end': hi, **rule, 'policy': policy, 'origin': origin})
    return result


def segments(data, shift, a, b, *, people=()):
    a, b = aware(a), aware(b)
    rules = requirements(data, shift, a, b)
    if not rules:
        return [(a, b, [])]
    points = {a, b, *(t for r in rules for t in (r['start'], r['end']))}
    for pid in people:
        points.update(change_points(data, pid, a, b))
    points = sorted(points)
    return [(lo, hi, [r for r in rules if r['start'] <= lo and hi <= r['end']])
            for lo, hi in zip(points, points[1:])]


LEAD_COUNT_CONFLICT = 'LEAD_COUNT_CONFLICT'


def _count_group(requirement):
    policy = requirement['policy']
    if not _concurrent(requirement):
        return policy['id'], 'duty'
    from .validation import session_scope
    # Concurrent bounds can be compared only when they count the same duties.
    where = session_scope(policy['definition']['scope'])
    return (policy['id'], 'concurrent_duties', json.dumps(where, sort_keys=True),
            policy.get('starts_on'), policy.get('ends_on'), requirement['continuity'])


def _count_source(requirement, slot):
    policy = requirement['policy']
    citation = {**source(requirement), 'slot': slot}
    projected = policy.get('_lead_count_sources', {}).get(citation['line_id'], {}).get(slot)
    if projected:
        return projected['bound'], projected['target']
    return citation, {k: citation[k] for k in ('policy_id', 'line_id', 'line_index', 'slot')}


def count_conflicts(data, shifts):
    """Prove empty safety ranges from the applicable lines, independently of assignments."""
    by_rule, blocked = {}, {}
    floors, ceilings = {}, {}
    for policy in _policies(data):
        rule_id, rule = policy['id'], policy['definition']['rule']
        floors[rule_id] = max(floors.get(rule_id, 0), rule['minimum'])
        if rule['maximum'] is not None:
            ceilings[rule_id] = min(ceilings.get(rule_id, rule['maximum']), rule['maximum'])
    possible = {rule_id for rule_id, ceiling in ceilings.items() if floors[rule_id] > ceiling}
    if not possible:
        return [], blocked
    for shift in shifts:
        data.get('_check_budget', lambda: None)()
        for a, b, requirements in segments(data, shift, shift['start'], shift['end']):
            groups = {}
            for requirement in requirements:
                if (requirement.get('policy') or {}).get('id') in possible:
                    groups.setdefault(_count_group(requirement), []).append(requirement)
            for group, rows in groups.items():
                if len(rows) < 2:
                    continue
                lower = max(rows, key=lambda r: r['minimum'])
                upper = min((r for r in rows if r['maximum'] is not None),
                            key=lambda r: r['maximum'], default=None)
                if upper is None or lower['minimum'] <= upper['maximum']:
                    continue
                minimum, min_target = _count_source(lower, 'min')
                maximum, max_target = _count_source(upper, 'max')
                rule_id = min_target['policy_id']
                evidence = by_rule.setdefault(rule_id, {'pairs': {}, 'shift_ids': set(), 'targets': {}})
                pair = {'minimum': {**minimum, 'value': lower['minimum']},
                        'maximum': {**maximum, 'value': upper['maximum']}}
                evidence['pairs'][json.dumps(pair, sort_keys=True)] = pair
                evidence['shift_ids'].add(shift['id'])
                for target in (min_target, max_target):
                    evidence['targets'].setdefault(target['line_id'], target)
                blocked.setdefault(shift['id'], []).append((a, b, group))

    def label(citation, refresh):
        prefix = 'Captured line' if citation.get('captured') else 'Department line' if refresh else 'Line'
        return f"{prefix} {citation['line_index'] + 1}" if citation.get('line_index') is not None else 'The rule'

    findings = []
    for rule_id, evidence in sorted(by_rule.items()):
        pairs = [evidence['pairs'][key] for key in sorted(evidence['pairs'])]
        refresh = any(source.get('captured') for pair in pairs for source in pair.values())
        bounds = ' '.join(f"{label(pair['minimum'], refresh)} requires at least {pair['minimum']['value']} team leads. "
                          f"{label(pair['maximum'], refresh)} allows at most {pair['maximum']['value']}."
                          for pair in pairs)
        fix = 'Refresh the draft baseline or change the department rule line.' if refresh else 'Change the rule lines.'
        findings.append({'code': LEAD_COUNT_CONFLICT, 'severity': 'error', 'rule_id': rule_id,
                         'shift_id': None, 'person_id': None, 'start': None, 'end': None, 'outside_rota': False,
                         'message': f'Team lead counts conflict. {bounds} {fix}',
                         'detail': {'bounds': pairs, 'affected_shift_ids': sorted(evidence['shift_ids']),
                                    'rule_lines': list(evidence['targets'].values()), 'refresh_baseline': refresh}})
    return findings, blocked


def count_conflict_at(blocked, shift_id, requirement, a, b):
    return 'policy' in requirement and any(lo <= a and b <= hi and group == _count_group(requirement)
                                          for lo, hi, group in blocked.get(shift_id, ()))


def matches(data, pid, shift, requirement, a, b):
    from .validation import lead_qualified
    if 'legacy' in requirement:
        return lead_qualified(data, pid, shift, requirement['legacy'], a, b)
    return scope_matches_throughout(data, requirement['policy']['definition']['scope'], pid, shift, a, b)


def qualified(data, pid, shift, a, b):
    rows = segments(data, shift, a, b, people=[pid])
    return any(rules for _, _, rules in rows) and all(
        matches(data, pid, shift, r, lo, hi) for lo, hi, rules in rows for r in rules)


def coverage_qualified(data, pid, shift, a, b):
    """Whole-duty cover requires Who across the duty, even for one observed interval."""
    lead = summary(data, shift, a, b)
    return bool(lead and qualified(data, pid, shift, a, b)
                and (lead['continuity'] != 'whole_duty'
                     or qualified(data, pid, shift, aware(shift['start']), aware(shift['end']))))


def summary(data, shift, a=None, b=None):
    """Compatibility-shaped aggregate; numeric consumers request one constant segment."""
    a, b = aware(a or shift['start']), aware(b or shift['end'])
    rules = requirements(data, shift, a, b)
    if not rules:
        return None
    maximum = [r['maximum'] for r in rules if r['maximum'] is not None]
    return {'minimum': max(r['minimum'] for r in rules), 'maximum': min(maximum) if maximum else None,
            'continuity': 'whole_duty' if any(r['continuity'] == 'whole_duty' for r in rules) else 'continuous',
            'capability_ids': [], 'category_ids': [], '_requirements': rules,
            'sources': [source(r) for r in rules]}


def covers_required(data, participant, shift):
    """Whole-duty leaders are the same flagged people over every required interval."""
    intervals = presence_intervals(participant)
    return all(any(a <= r['start'] and r['end'] <= b for a, b in intervals)
               for r in requirements(data, shift, aware(shift['start']), aware(shift['end']))
               if r['continuity'] == 'whole_duty')


def fills_lead_place(data, shift, participant):
    return (coverage_qualified(data, participant['person_id'], shift, aware(participant['start']), aware(participant['end']))
            and covers_required(data, participant, shift))


def _candidate_groups(data, shift, requirement, candidates, a, b):
    """Partition qualified candidates by their first matching group, in rule order."""
    order = requirement.get('selection_order', ())
    if not order:
        return []
    windows = [(a, b)]
    if requirement['continuity'] == 'whole_duty':
        from .validation import coverage_eligible, effective_type_definition
        key = requirement_key(requirement)
        windows = [(r['start'], r['end']) for r in requirements(data, shift, shift['start'], shift['end'])
                   if requirement_key(r) == key]
        if not windows:
            return [set() for _ in order]
        definition = effective_type_definition(data, shift)
        candidates = [pid for pid in candidates if all(
            coverage_eligible(data, shift, definition, pid, lo, hi) for lo, hi in windows)]
    scope_data = safety_scope_inputs(data, requirement)
    scopes = [{'conditions': conditions} for conditions in order]
    groups = [set() for _ in scopes]
    for pid in candidates:
        index = first_tier(scopes, lambda scope: all(
            scope_matches_throughout(scope_data, scope, pid, shift, lo, hi) for lo, hi in windows))
        if index >= 0:
            groups[index].add(pid)
    return groups


def first_eligible_group(groups):
    """Named and unnamed attendees both determine the first eligible group."""
    return next(filter(None, groups), set())


def _eligible_leads(data, shift, available, a, b, *, whole):
    return {p['person_id'] for p in available
            if coverage_qualified(data, p['person_id'], shift, a, b)
            and (not whole or covers_required(data, p, shift))}


def lead_order(data, shift, a, b, available, lead):
    """Use the duty's combined continuity to group eligible attendees for every ordered line."""
    ordered = [r for r in (lead or {}).get('_requirements', ()) if r.get('selection_order')]
    if not ordered:
        return set(), []
    pool = _eligible_leads(data, shift, available, a, b, whole=lead['continuity'] == 'whole_duty')
    return pool, [(r, _candidate_groups(data, shift, r, pool, a, b)) for r in ordered]


def lead_order_boundaries(data, shift, *, boundary_inputs=None):
    """Prepare shared duty cuts before trialling different attendees."""
    if not any(r.get('selection_order') for r in requirements(data, shift, shift['start'], shift['end'])):
        return ()
    from .validation import coverage_boundaries
    return tuple(sorted(coverage_boundaries(data, shift, shift['start'], shift['end'], inputs=boundary_inputs)))


def _duty_lead_order(data, shift, boundaries):
    from .validation import rule_coverage_people
    for a, b in zip(boundaries, boundaries[1:]):
        lead = summary(data, shift, a, b)
        pool, orders = lead_order(data, shift, a, b, rule_coverage_people(data, shift, a, b), lead)
        for requirement, groups in orders:
            yield a, b, requirement, pool, groups


def ordered_group_memberships(data, shift):
    """First eligible group spans by line and attendee in a cover comparison context."""
    memberships = {}
    boundaries = lead_order_boundaries(data, shift, boundary_inputs=data.get('_cover_role_boundaries'))
    for start, end, requirement, _, groups in _duty_lead_order(data, shift, boundaries):
        _, policy_id, _, line_id, line_index, slot = requirement_key(requirement)
        line = (policy_id, line_id if line_id is not None else line_index, slot)
        for index, group in enumerate(groups):
            for pid in group:
                spans = memberships.setdefault((line, pid, index), [])
                # A boundary where the group stays the same does not change the comparison.
                if spans and spans[-1][1] >= start:
                    spans[-1] = (spans[-1][0], max(spans[-1][1], end))
                else:
                    spans.append((start, end))
    return memberships


def outside_selected_group(data, shift, *, boundary_inputs):
    """Eligible people whose lead flag would violate an ordered line on at least one interval."""
    boundaries = lead_order_boundaries(data, shift, boundary_inputs=boundary_inputs)
    return {pid for _, _, _, pool, groups in _duty_lead_order(data, shift, boundaries)
            for pid in pool - first_eligible_group(groups)}


def lead_candidate_blockers(data, shift, candidates, *, boundary_inputs=None):
    """Map each possible lead to the higher-group attendees who must be absent.

    The duty includes every potential attendee, including people whose lead flag
    cannot be edited. A candidate outside an ordered line's groups is omitted.
    """
    blockers = dict.fromkeys(candidates, frozenset())
    if not blockers:
        return blockers
    boundaries = lead_order_boundaries(data, shift, boundary_inputs=boundary_inputs)
    for _, _, _, pool, groups in _duty_lead_order(data, shift, boundaries):
        higher = frozenset()
        for group in groups:
            if higher:
                for pid in group.intersection(blockers):
                    blockers[pid] |= higher
            higher |= group
        for pid in pool - higher:
            blockers.pop(pid, None)
    return blockers


def _failure(code, message, a, b, rules=()):
    return {'start': a.isoformat(), 'end': b.isoformat(), 'code': code, 'message': message,
            'sources': [source(rule) for rule in rules]}


def proposed_order_failures(data, shift, boundaries):
    """Group-order refusals for attendees eligible to be considered on each interval."""
    failures = {}
    for a, b, requirement, pool, groups in _duty_lead_order(data, shift, boundaries):
        for pid in pool - first_eligible_group(groups):
            failures.setdefault(pid, []).append(_failure('LEAD_NOT_QUALIFIED', LEAD_ORDER_MESSAGE, a, b, [requirement]))
    return failures


def nomination_failures(data, shift, participant, *, boundaries, existing_order=None, member=True):
    """Explain whether an attendee can lead. A new attendee contributes only their own cuts."""
    from .validation import (INELIGIBLE_DUTY_MESSAGE, applicable_restriction_intervals, attendance_blockers,
                             blocking_restrictions, effective_type_definition, exception_for,
                             participation_coverage_boundaries)
    pid = participant['person_id']
    a, b = aware(participant['start']), aware(participant['end'])
    if not member:
        return [_failure('NOT_ELIGIBLE', INELIGIBLE_DUTY_MESSAGE, a, b)]
    rows = segments(data, shift, a, b, people=[pid])
    if not any(rules for _, _, rules in rows):
        return [_failure('LEAD_NOT_ENABLED', 'This duty has no team lead at that time', a, b)]
    definition = effective_type_definition(data, shift)
    failures = []
    for code, message, lo, hi in attendance_blockers(data, shift, definition, pid, a, b):
        failures.append(_failure(code, message, lo, hi))
        if code == 'NOT_ELIGIBLE':
            return failures
    for policy in blocking_restrictions(data, pid, shift, a, b):
        failures.extend(_failure('RESTRICTION', policy['name'], lo, hi)
                        for lo, hi in applicable_restriction_intervals(data, policy, pid, shift, a, b)
                        if not exception_for(data, policy, pid, lo, hi))
    for lo, hi, rules in rows:
        failed = [r for r in rules if not matches(data, pid, shift, r, lo, hi)]
        if failed:
            failures.append(_failure('LEAD_NOT_QUALIFIED', LEAD_QUALIFICATION_MESSAGE, lo, hi, failed))
    if not covers_required(data, participant, shift):
        whole = [r for r in requirements(data, shift, shift['start'], shift['end'])
                 if r['continuity'] == 'whole_duty']
        failures.append(_failure('LEAD_NOT_QUALIFIED', LEAD_CONTINUITY_MESSAGE, a, b, whole))
    if failures or not boundaries:
        return failures
    if existing_order is None:
        extra = participation_coverage_boundaries(data, shift, participant, aware(shift['start']), aware(shift['end']))
        proposed = {**shift, 'participants': [*shift['participants'], participant]}
        points = sorted(set(boundaries) | extra) if extra else boundaries
        existing_order = proposed_order_failures(data, proposed, points)
    return existing_order.get(pid, [])


def counts(data, shift, a, b, *, available=None, scheduled=None):
    """The shared numeric population: qualified available minima, all factual flags for maxima."""
    from .validation import rule_coverage_people
    a, b = aware(a), aware(b)
    lead = summary(data, shift, a, b)
    if not lead:
        return None
    available = rule_coverage_people(data, shift, a, b) if available is None else available
    scheduled = [p for p in shift['participants'] if any(lo <= a and b <= hi for lo, hi in presence_intervals(p))] if scheduled is None else scheduled
    start, end = aware(shift['start']), aware(shift['end'])
    whole = lead['continuity'] == 'whole_duty'
    pool, orders = lead_order(data, shift, a, b, available, lead)
    flagged_available = [p for p in available if p.get('team_lead')]
    named = (pool & {p['person_id'] for p in flagged_available} if orders else
             _eligible_leads(data, shift, flagged_available, a, b, whole=whole))
    outside = [(r, named - first_eligible_group(groups)) for r, groups in orders]
    count = len(named.difference(*(people for _, people in outside)))
    if outside:
        lead['_outside_selected_group'] = outside
    flagged = [p for p in shift['participants'] if p.get('team_lead') and any(
        lo < r['end'] and r['start'] < hi for lo, hi in presence_intervals(p)
        for r in requirements(data, shift, start, end))] if whole else [p for p in scheduled if p.get('team_lead')]
    lead['available'], lead['scheduled'] = count, len(flagged)
    concurrent = [r for r in lead['_requirements'] if _concurrent(r)]
    if concurrent:
        # Shared obligations count distinct people over the matching duty set.
        groups = concurrent_groups(data, shift, a, b)
        for group in groups:
            req = group['requirement']
            qualified_named, named_people = set(), set()
            lo, hi = group['start'], group['end']
            for duty, duty_req in group['duties']:
                eligible = None
                if duty_req.get('selection_order'):
                    duty_lead = summary(data, duty, lo, hi)
                    _, orders = lead_order(data, duty, lo, hi, rule_coverage_people(data, duty, lo, hi), duty_lead)
                    eligible = next((first_eligible_group(tiers) for r, tiers in orders
                                     if requirement_key(r) == group['key']), set())
                for person in duty.get('participants', ()):
                    pid = person['person_id']
                    present = any(x <= group['start'] and group['end'] <= y for x, y in presence_intervals(person))
                    if not present or not person.get('team_lead'):
                        continue
                    named_people.add(pid)
                    if eligible is not None and pid not in eligible:
                        continue
                    if matches(data, pid, duty, duty_req, group['start'], group['end']) \
                            and (req['continuity'] != 'whole_duty' or covers_required(data, person, duty)):
                        qualified_named.add(pid)
            group['available'] = len(qualified_named)
            group['scheduled'] = len(named_people)
        if groups:
            lead['_groups'] = groups
            # Preserve the old scalar shape for callers that only need one duty;
            # validation reads each group's values below.
            if all(_concurrent(r) for r in lead['_requirements']):
                lead['available'] = groups[0]['available']
                lead['scheduled'] = groups[0]['scheduled']
    return lead

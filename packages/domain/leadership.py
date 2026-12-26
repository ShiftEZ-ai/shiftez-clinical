"""One dated interpretation of the named leader role, including frozen legacy inputs."""
from datetime import date
import json

from .conditions import (absolute_values, active_rules, change_points, reported_rule_id, safety_scope_inputs,
                         scope_matches_throughout, scope_segments)
from .staffing_selection import first_tier
from .time import aware, local_midnight
from .participation import presence_intervals
from .generation_scope import pooled_anchor
from .recurrence import inactive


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
    A cancelled or closed duty does not take place: it has no group and joins none.
    A line's obligation comes in one part per local day and clock window. Every part is swept, or an overnight duty
    would not be cut where another begins or ends after midnight.
    """
    if inactive(shift):
        return []
    a, b = aware(a or shift['start']), aware(b or shift['end'])
    base = {}
    for r in requirements(data, shift, a, b):
        if _concurrent(r):
            base.setdefault(requirement_key(r), r)
    if not base:
        return []
    all_shifts = [s for s in data.get('shifts', ()) if s.get('id') and not inactive(s)]
    from .validation import coverage_boundaries, coverage_boundary_inputs
    boundary_inputs = coverage_boundary_inputs(data)
    rows = []
    for key, requirement in base.items():
        matches = []
        for other in all_shifts:
            oa, ob = aware(other['start']), aware(other['end'])
            lo, hi = max(a, oa), min(b, ob)
            if lo >= hi:
                continue
            matches.extend((other, r, r['start'], r['end']) for r in requirements(data, other, lo, hi)
                           if _concurrent(r) and requirement_key(r) == key)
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
            rows.append({'start': lo, 'end': hi, 'key': key, 'requirement': requirement, 'duties': duties})
    return rows


def group_anchor(group, selected_ids, focus_ids):
    """The one duty that reports a shared finding: always one being checked, so the finding is never lost.

    The validator, the solver and the rule map share this choice."""
    return pooled_anchor((duty['id'] for duty, _ in group['duties']), selected_ids, focus_ids)


def concurrent_peer_participants(data, shift):
    """Other duties' attendees that this duty's shared lead counts read, as a comparable reuse signature.

    Mirrors ``concurrent_groups``: every duty overlapping this one with the same concurrent line.
    """
    if inactive(shift):
        return ()
    # Legacy duty-type leads always count one duty; only rule lines can count concurrent duties.
    if not any(_concurrent(policy['definition']['rule']) for policy in _policies(data)):
        return ()
    start, end = aware(shift['start']), aware(shift['end'])
    keys = {requirement_key(r) for r in requirements(data, shift, start, end) if _concurrent(r)}
    if not keys:
        return ()
    peers = []
    for other in data.get('shifts', ()):
        if not other.get('id') or other['id'] == shift['id'] or inactive(other):
            continue
        lo, hi = max(start, aware(other['start'])), min(end, aware(other['end']))
        if lo < hi and any(_concurrent(r) and requirement_key(r) in keys for r in requirements(data, other, lo, hi)):
            peers.append((other['id'], repr(other.get('participants', ()))))
    return tuple(peers)


def lead_turn_pairs(data, shifts=None):
    """Return flagged assignments counted as one lead turn per shared line/person.

    `shifts`: the duties whose turns count, by default those that take place. A closed duty the caller still counts
    (an absence closure kept in workload targets) is credited as planned."""
    if shifts is None:
        shifts = [s for s in data.get('shifts', ()) if not inactive(s)]
    else:
        shifts = [{**s, 'cancelled': False, 'closed': False} if inactive(s) else s for s in shifts]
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
        # The snapshot stays alive with its address.
        cache[key] = shift['type_snapshot'], _requirements(data, shift, start, end)
    return [{**r, 'start': max(a, r['start']), 'end': min(b, r['end'])}
            for r in cache[key][1] if a < r['end'] and r['start'] < b]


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
    # A captured line kept beside the department's current lines limits the same count under its own policy id.
    rule_id = reported_rule_id(policy)
    if not _concurrent(requirement):
        return rule_id, 'duty'
    from .validation import session_scope
    # Concurrent bounds can be compared only when they count the same duties.
    where = session_scope(policy['definition']['scope'])
    return (rule_id, 'concurrent_duties', json.dumps(where, sort_keys=True),
            policy.get('starts_on'), policy.get('ends_on'), requirement['continuity'])


def _count_source(requirement, slot):
    policy = requirement['policy']
    citation = {**source(requirement), 'policy_id': reported_rule_id(policy), 'slot': slot}
    projected = policy.get('_lead_count_sources', {}).get(citation['line_id'], {}).get(slot)
    if projected:
        return projected['bound'], projected['target']
    return citation, {k: citation[k] for k in ('policy_id', 'line_id', 'line_index', 'slot')}


def count_conflicts(data, shifts):
    """Prove empty safety ranges from the applicable lines, independently of assignments."""
    by_rule, blocked = {}, {}
    floors, ceilings = {}, {}
    for policy in _policies(data):
        rule_id, rule = reported_rule_id(policy), policy['definition']['rule']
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
                if requirement.get('policy') and reported_rule_id(requirement['policy']) in possible:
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
        # A captured line the department removed has no line to open. Cite the rule alone only when nothing else remains.
        targets = list(evidence['targets'].values())
        targets = [target for target in targets if target['line_id'] is not None] or targets
        fix = 'Refresh the draft baseline or change the department rule line.' if refresh else 'Change the rule lines.'
        findings.append({'code': LEAD_COUNT_CONFLICT, 'severity': 'error', 'rule_id': rule_id,
                         'shift_id': None, 'person_id': None, 'start': None, 'end': None, 'outside_rota': False,
                         'message': f'Team lead counts conflict. {bounds} {fix}',
                         'detail': {'bounds': pairs, 'affected_shift_ids': sorted(evidence['shift_ids']),
                                    'rule_lines': targets, 'refresh_baseline': refresh}})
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


def _failure(code, message, a, b, rules=(), extra=None):
    row = {'start': a.isoformat(), 'end': b.isoformat(), 'code': code, 'message': message,
           'sources': [source(rule) for rule in rules]}
    if extra:
        row.update({k: v for k, v in extra.items() if v is not None and v != []})
    return row


def selection_tier_label(data, conditions):
    """Data-driven label for one selection_order / priority_groups condition tree."""
    if not isinstance(conditions, dict):
        return None
    lookups = {
        'category_ids': ('categories', 'name'),
        'tags': ('tags', 'name'),
        'capability_ids': ('capabilities', 'name'),
        'programme_ids': ('programmes', 'name'),
        'rotation_type_ids': ('rotation_types', 'name'),
        'cohort_ids': ('cohorts', 'name'),
        'person_ids': ('people', 'display_name'),
        'eligible_service_ids': ('services', 'name'),
    }
    tags = data.get('tags') or {}  # A person, clinic or programme condition may list a tag's id.
    parts = []

    def walk(node):
        if not isinstance(node, dict):
            return
        if 'conditions' in node:
            for child in node.get('conditions') or ():
                walk(child)
            return
        field = node.get('field')
        values = absolute_values(node)
        if not field or not values:
            return
        names = [str(v) for v in values]
        if field in lookups:
            table_name, label_key = lookups[field]
            table = data.get(table_name) or {}
            names = [table[v].get(label_key, str(v)) if v in table else tags.get(v, {}).get('name', str(v)) for v in values]
        excluded = node.get('op') in {'none', 'is_not'}
        words = f"not {' or '.join(names)}" if excluded else ', '.join(names)
        parts.append(words if field in lookups or field == 'roles' else f'{field}: {words}')

    walk(conditions)
    return ' · '.join(parts) if parts else None


def selected_tier_reason(tier, label, higher):
    """(reason code, words) for someone chosen from a priority tier. `higher`: (tier, label, why nobody in it was
    chosen) for each tier above, so a lower tier is never described as the highest eligible one."""
    def name(number, words):
        return f"tier {number}" + (f" ({words})" if words else '')
    if not higher:
        return 'highest_eligible_seniority_tier', f"Selected from the top priority {name(tier, label)}"
    passed = '; '.join(f"{name(number, words)}: {why}" for number, words, why in higher)
    return 'lower_seniority_tier', f"Selected from priority {name(tier, label)}. Not selected from {passed}"


def order_exclusion_detail(data, requirement, groups, pid):
    """Return matched seniority tier/tag and higher-tier blocker person(s) for an excluded lead."""
    order = requirement.get('selection_order') or ()
    winning_idx = next((idx for idx, group in enumerate(groups) if group), None)
    matched_idx = next((idx for idx, group in enumerate(groups) if pid in group), None)
    higher = set()
    for idx, group in enumerate(groups):
        if matched_idx is not None and idx >= matched_idx:
            break
        higher |= set(group)
    higher.discard(pid)
    blocker_ids = sorted(higher)
    people = data.get('people') or {}
    blocker_names = [people.get(b, {}).get('display_name', b) for b in blocker_ids]
    winning_label = (selection_tier_label(data, order[winning_idx])
                     if winning_idx is not None and winning_idx < len(order) else None)
    matched_label = (selection_tier_label(data, order[matched_idx])
                     if matched_idx is not None and matched_idx < len(order) else None)
    return {
        'matched_tier': matched_idx + 1 if matched_idx is not None else None,
        'matched_tier_label': matched_label,
        'winning_tier': winning_idx + 1 if winning_idx is not None else None,
        'winning_tier_label': winning_label,
        'higher_tier_blocker_ids': blocker_ids,
        'higher_tier_blocker_names': blocker_names,
    }


def lead_order_message(detail):
    """Build enriched LEAD_ORDER_MESSAGE preserving the canonical prefix."""
    if not detail:
        return LEAD_ORDER_MESSAGE
    bits = []
    if detail.get('winning_tier') is not None:
        tier_text = f"tier {detail['winning_tier']}"
        if detail.get('winning_tier_label'):
            tier_text += f" ({detail['winning_tier_label']})"
        bits.append(tier_text)
    if detail.get('higher_tier_blocker_names'):
        names = ', '.join(detail['higher_tier_blocker_names'][:4])
        if len(detail['higher_tier_blocker_names']) > 4:
            names += f" (+{len(detail['higher_tier_blocker_names']) - 4} more)"
        bits.append(f"higher-tier eligible: {names}")
    if detail.get('matched_tier') is not None:
        own_text = f"candidate is tier {detail['matched_tier']}"
        if detail.get('matched_tier_label'):
            own_text += f" ({detail['matched_tier_label']})"
        bits.append(own_text)
    return f"{LEAD_ORDER_MESSAGE} ({'; '.join(bits)})" if bits else LEAD_ORDER_MESSAGE


def proposed_order_failures(data, shift, boundaries):
    """Group-order refusals for attendees eligible to be considered on each interval."""
    failures = {}
    for a, b, requirement, pool, groups in _duty_lead_order(data, shift, boundaries):
        for pid in pool - first_eligible_group(groups):
            detail = order_exclusion_detail(data, requirement, groups, pid)
            failures.setdefault(pid, []).append(
                _failure('LEAD_NOT_QUALIFIED', lead_order_message(detail), a, b, [requirement], extra=detail))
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
    outside_with_groups = [(r, groups, named - first_eligible_group(groups)) for r, groups in orders]
    count = len(named.difference(*(people for _, people in outside)))
    if outside:
        lead['_outside_selected_group'] = outside
        lead['_outside_selected_group_details'] = outside_with_groups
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


def tier_skip_words(rows):
    """Why nobody in a higher tier was chosen: each first reason with how many people it covers."""
    from collections import Counter
    if not rows:
        return 'no qualified candidate'
    counts = Counter(row['reasons'][0]['message'] for row in rows)
    return ', '.join(f"{message} ({n})" for message, n in sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def lead_decision_rationale(data, shifts=None, focus=None):
    """Structured rationale per team-lead-governed session: why selected leads won and why others were skipped."""
    from .candidate_evidence import candidate_evidence
    from .generation import allocation_strengths, lead_preference_rules, lead_priority, least_used_lead_goals
    from .recurrence import inactive
    from .validation import rule_coverage_people

    raw_policies = data.get('policies', ())
    expanded = (active_rules(raw_policies, context=dict(data))
                if any(p.get('definition', {}).get('rule', {}).get('kind') == 'catalogue' for p in raw_policies)
                else raw_policies)
    work = {**data, 'policies': expanded}
    if '_leadership_cache' not in work:
        prepare(work)
    live_shifts = [s for s in (shifts if shifts is not None else work.get('shifts', ())) if not inactive(s)]
    focus_set = set(focus) if focus is not None else set(work.get('focus_ids') or [s['id'] for s in live_shifts])
    lead_pref_rules = lead_preference_rules(work)
    strengths = allocation_strengths(work)
    lead_goals = least_used_lead_goals(work)
    from .allocation_score import prior_lead_turns
    from .fairness import goal_applies
    prior_turns_by_shift = prior_lead_turns({**work, 'shifts': live_shifts}, lead_goals)

    people_map = work.get('people') or {}
    policy_names = {p['id']: p['name'] for p in expanded}
    for p in expanded:
        policy_names.setdefault(reported_rule_id(p), p.get('name'))

    decisions = []
    for shift in sorted(live_shifts, key=lambda s: (aware(s['start']), s['id'])):
        sid = shift['id']
        if sid not in focus_set:
            continue
        start, end = aware(shift['start']), aware(shift['end'])
        lead = summary(work, shift, start, end)
        if not lead:
            continue
        available = rule_coverage_people(work, shift, start, end)
        pool, orders = lead_order(work, shift, start, end, available, lead)
        attendees = {p['person_id']: p for p in shift.get('participants', ())}
        selected_leads = [p for p in shift.get('participants', ()) if p.get('team_lead')]
        selected_ids = {p['person_id'] for p in selected_leads}
        rule_ids = sorted({reported_rule_id(req['policy']) for req in lead['_requirements'] if req.get('policy')})
        goal_turns = prior_turns_by_shift.get(sid, ())

        def turn_counts(pid):
            """This person's prior turns under each fewest-turns goal that governs them here."""
            return {id(policy): {'rule_id': reported_rule_id(policy), 'rule_name': policy.get('name'),
                                 'turns': counts.get(pid, 0)}
                    for policy, counts in goal_turns if goal_applies(work, policy, pid, shift, start, end)}

        def tiers_above(pid, tier):
            order = next((req.get('selection_order') or () for req, groups in orders
                          if any(pid in group for group in groups)), orders[0][0].get('selection_order') or ())
            return [(number, selection_tier_label(work, order[number - 1])) for number in range(1, min(tier, len(order) + 1))]

        def tier_info_for(pid):
            for req, groups in orders:
                order = req.get('selection_order') or ()
                for idx, group in enumerate(groups):
                    if pid in group:
                        label = selection_tier_label(work, order[idx]) if idx < len(order) else None
                        return idx + 1, label
            # Also check static tier membership for non-attendees so skipped people report their configured tier.
            for req in lead.get('_requirements', ()):
                order = req.get('selection_order') or ()
                if not order:
                    continue
                scope_data = safety_scope_inputs(work, req)
                for idx, conds in enumerate(order):
                    if scope_matches_throughout(scope_data, {'conditions': conds}, pid, shift, start, end):
                        return idx + 1, selection_tier_label(work, conds)
            return None, None

        # Only attendees who could hold the lead place are comparable: a trainee's zero turns decide nothing.
        attendee_turns = {pid: turn_counts(pid) for pid in attendees
                          if pid in selected_ids or fills_lead_place(work, shift, attendees[pid])}
        selected_rows = []
        for p in sorted(selected_leads, key=lambda row: row['person_id']):
            pid = p['person_id']
            tier_num, tier_label = tier_info_for(pid)
            prio = float(lead_priority(work, lead_pref_rules, shift, pid, strengths=strengths)) if lead_pref_rules else 0.0
            turns = attendee_turns[pid]
            # The goal that separated this lead from another attendee, with that goal's own count.
            deciding = next((row for goal, row in turns.items()
                             if (others := [mine[goal]['turns'] for other, mine in attendee_turns.items()
                                            if other != pid and goal in mine])
                             and row['turns'] <= min(others) and row['turns'] < max(others)), None)
            counted = deciding or next(iter(turns.values()), None)
            if orders and tier_num is not None:
                reason = msg = None  # Named below, once everyone in the tiers above has a reason.
            elif deciding is not None:
                reason = 'fewest_rotation_turns'
                msg = f"Fewest prior lead turns under {deciding['rule_name'] or 'rule'} ({deciding['turns']})"
            elif prio > 0:
                reason = 'higher_lead_priority'
                msg = f"Higher lead priority ({prio:g})"
            elif len(attendees) <= 1:
                reason = 'only_eligible_candidate'
                msg = 'Only eligible lead candidate on this session'
            else:
                reason = 'eligible_lead'
                msg = 'Qualified and available team lead'
            selected_rows.append({
                'person_id': pid,
                'display_name': people_map.get(pid, {}).get('display_name', pid),
                'matched_tier': tier_num,
                'matched_tier_label': tier_label,
                'lead_priority': prio,
                'prior_turns': counted['turns'] if counted else None,
                'turn_counts': list(turns.values()),
                'reason': reason,
                'message': msg,
            })

        skipped_rows = []
        # Include both non-lead attendees and off-shift people who match a lead requirement/tier.
        candidate_ids = set(attendees) - selected_ids
        for pid in sorted(people_map):
            if pid in selected_ids or pid in candidate_ids:
                continue
            if any(matches(work, pid, shift, req, start, end) for req in lead.get('_requirements', ())):
                candidate_ids.add(pid)

        for pid in sorted(candidate_ids):
            tier_num, tier_label = tier_info_for(pid)
            turns = turn_counts(pid)
            counted = next(iter(turns.values()), None)
            reasons = []
            if pid in attendees:
                participant = attendees[pid]
                if not covers_required(work, participant, shift):
                    reasons.append({'code': 'LEAD_CONTINUITY', 'category': 'continuity_break',
                                    'message': LEAD_CONTINUITY_MESSAGE})
                if not qualified(work, pid, shift, start, end):
                    reasons.append({'code': 'LEAD_NOT_QUALIFIED', 'category': 'not_qualified',
                                    'message': LEAD_QUALIFICATION_MESSAGE})
                for req, groups in orders:
                    if pid in pool - first_eligible_group(groups):
                        detail = order_exclusion_detail(work, req, groups, pid)
                        reasons.append({'code': 'LEAD_ORDER', 'category': 'higher_seniority_tier_present',
                                        'message': lead_order_message(detail),
                                        'winning_tier': detail['winning_tier'],
                                        'winning_tier_label': detail['winning_tier_label'],
                                        'higher_tier_blocker_ids': detail['higher_tier_blocker_ids'],
                                        'higher_tier_blocker_names': detail['higher_tier_blocker_names']})
                if not reasons and selected_rows:
                    sel_prios = [row['lead_priority'] for row in selected_rows]
                    own_prio = float(lead_priority(work, lead_pref_rules, shift, pid, strengths=strengths)) if lead_pref_rules else 0.0
                    if sel_prios and own_prio < max(sel_prios):
                        reasons.append({'code': 'LEAD_PRIORITY', 'category': 'higher_lead_priority_present',
                                        'message': 'Selected lead had higher configured lead priority'})
                    elif (behind := next(((row, chosen) for goal, row in turns.items()
                                          for chosen in (attendee_turns[sel['person_id']].get(goal) for sel in selected_rows)
                                          if chosen and row['turns'] > chosen['turns']), None)):
                        counted, chosen = behind
                        reasons.append({'code': 'ROTATION_TURNS', 'category': 'more_rotation_turns',
                                        'rule_id': counted['rule_id'],
                                        'message': f"Had more prior lead turns ({counted['turns']}) than the selected lead "
                                                   f"({chosen['turns']}) under {counted['rule_name'] or 'rule'}"})
                    elif orders and tier_num is not None and any((row['matched_tier'] or tier_num) > tier_num
                                                                 for row in selected_rows):
                        reasons.append({'code': 'HIGHER_TIER_NOT_SELECTED', 'category': 'other_candidate_selected',
                                        'message': 'eligible in a higher tier than the selected lead, but not selected'})
                    else:
                        reasons.append({'code': 'LEAD_SLOT_FILLED', 'category': 'other_candidate_selected',
                                        'message': 'Another equally eligible candidate was selected'})
            else:
                ev = candidate_evidence(work, pid, shift)
                for exc in ev.get('exclusions', ()):
                    code = exc['code']
                    if code == 'UNAVAILABLE':
                        reasons.append({'code': code, 'category': 'leave', 'message': 'unavailable (leave or absence)'})
                    elif code == 'EXTERNAL_ROTATION':
                        reasons.append({'code': code, 'category': 'away_rotation', 'message': 'away on external rotation'})
                    elif code == 'RESTRICTION':
                        rid = exc.get('rule_id')
                        reasons.append({'code': code, 'category': 'restriction', 'rule_id': rid,
                                        'message': f"restricted by {policy_names.get(rid) or 'rule'}"})
                    else:
                        reasons.append({'code': code, 'category': 'not_qualified',
                                        'message': code.lower().replace('_', ' ')})
                if not reasons:
                    reasons.append({'code': 'NOT_ASSIGNED', 'category': 'not_assigned_to_session',
                                    'message': 'not assigned to this session'})
            skipped_rows.append({
                'person_id': pid,
                'display_name': people_map.get(pid, {}).get('display_name', pid),
                'matched_tier': tier_num,
                'matched_tier_label': tier_label,
                'prior_turns': counted['turns'] if counted else None,
                'turn_counts': list(turns.values()),
                'reasons': reasons,
            })

        for row in selected_rows:
            if row['reason'] is not None:
                continue
            tiers = tiers_above(row['person_id'], row['matched_tier'])
            row['reason'], row['message'] = selected_tier_reason(row['matched_tier'], row['matched_tier_label'], [
                (number, label, tier_skip_words(
                    [r for r in skipped_rows if r['matched_tier'] == number]
                    + [{'reasons': [{'message': 'also leading this session'}]}
                       for r in selected_rows if r is not row and r['matched_tier'] == number]))
                for number, label in tiers])

        decisions.append({
            'shift_id': sid,
            'start': shift['start'],
            'end': shift['end'],
            'service_ids': list(shift.get('service_ids', ())),
            'assignment_type_id': shift['assignment_type_id'],
            'assignment_type_name': shift.get('type_snapshot', {}).get('name'),
            'rule_ids': rule_ids,
            'selected': selected_rows,
            'skipped': skipped_rows,
        })
    return decisions

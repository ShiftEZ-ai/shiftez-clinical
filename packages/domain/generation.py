"""Bounded, deterministic greedy draft candidate producer, never a publisher.

Not an optimizer, not proof of feasibility/infeasibility. Every accepted addition is
checked against the canonical validator and the final candidate is checked again.
"""
import copy
import json
from bisect import bisect_left, insort
from collections import Counter, defaultdict
from fractions import Fraction
from datetime import date, timedelta
from zoneinfo import ZoneInfo
import time
import uuid
from packages.contracts.rule_catalogue import GREEDY_NOT_APPLIED
from packages.contracts.schemas import GENERATION_SCOPE_CAPABILITY, STAFFING_COMBINATION_KIND
from . import leadership
from .duty_runs import CODES as DUTY_RUN_CODES
from .generation_outcome import safety_count_conflict
from .generation_scope import population_allows, protects_existing, scope_receipt, selected_session_ids
from .validation import attached_to, evaluate, finding_observations, index_person_rows, person_rows, capabilities_for, categories_for, policy_applies, scope_intervals, valid_dates, qualified, qualified_supervisor, rotation_blocks, restriction_blocks, lead_qualified, person_active_for_interval
from .validation import OVER_MAXIMUM, coverage_boundaries, coverage_boundary_inputs, draft_type_safety_key, effective_type_definition, participation_for, prepare_assignment_trials, staffing_applies, supervision_commitments, trainee_intervals, named_people, session_matches, session_scope, person_free, TrialPresence, within_dates
from .time import aware, duration_hours, local_midnight, union_hours, overlaps
from .conditions import active_rules, bucket_keys, counting_key, counting_views, cover_trigger_ids, rule_holds, scope_tree, scope_applies, scope_matches_throughout
from .conditions import safety_scope_inputs, scope_segments
from .conditions import eligible_supervisors, supervisor_condition, trainee_place_placement
from .supervision_levelling import levelled_order, session_spread_policies
from .participation import presence_intervals
from .patterns import day_of, wish_outcomes, wish_shape
from .recurrence import inactive, with_series_state, usual_assignee_fixed, series_candidate_allowed
from .fill_priority import (STAGE_ORDER, allocation_order_rules, allocation_tier, mandatory_order_groups,
                            allocation_week, counts_distinct_trainees, recorded_trainee_pairs, stage_progress,
                            trainee_place_ordinal, trainee_place_pairs, trainee_place_policies, trainee_place_rows,
                            trainee_place_source)
from .rule_lines import protected_transition_conflicts, protected_transition_sides
from .staffing_combinations import CODE as STAFFING_COMBINATION_TARGET

# 43: reject proposals that introduce or worsen missing supervision.
# 46: try more candidates when an advisory staffing combination is not yet met, once per way of meeting it.
# 47: filter ineligible pairing peers and route strict weekly rounds to the full solver.
# 50: keep overtime candidates bound to each person's approved limits.
ALGORITHM_VERSION = "bounded-greedy-50"
# Person-level errors that only the person's own duties decide (overlap, rest, travel, transitions, hours and duty limits).
OWN_DUTY_CODES = {'TIME_OVERLAP', 'MIN_REST', 'TRAVEL_BUFFER', 'FORBIDDEN_TRANSITION', 'MAX_HOURS', 'MAX_DUTIES',
                  'CONSECUTIVE_DAYS', 'CONSECUTIVE_WEEKENDS', *DUTY_RUN_CODES.values()}
COVERAGE_CODES = {"COVERAGE_GAP", "OPEN_EXTRA_COVER", "COVERAGE_TARGET", "CAPABILITY_GAP", "DISTINCT_PERSON_GAP", "SUPERVISION_GAP", "SCOPED_COVERAGE_GAP", "LEAD_GAP"}
MANIFEST = {
    "algorithm": ALGORITHM_VERSION,
    "generation_scope": GENERATION_SCOPE_CAPABILITY,
    "supported_rule_kinds": ["team_lead_requirement", "restriction", "max_hours", "max_duties", "min_rest", "forbidden_transition", "max_consecutive_days", "max_consecutive_weekends", "travel_buffer", "block_quota", "minimum_cover", "maximum_participants", "supervision_limit", "spread_evenly", "allocation_preference", "allocation_overtime", "balance_goal", "run_length", "days_off_run", "weekend_shape", "shift_succession", "together_apart", "staffing_combinations", *DUTY_RUN_CODES],
    "supported_type_schema_versions": [1],
    "max_sessions": 1500, "max_people": 500, "max_period_days": 31,
    "preserves_locked_assignments": True,
    "automatic_unavailability_repair": True,
    "redistribution": "One gap-first rebuild, then bounded CP-SAT repairs for required cover and outstanding mandatory minima.",
    "quota_support": "Mandatory minima and advisory targets guide additions; mandatory maxima and safety constraints remain blocking. No optimality guarantee.",
    "capacity_overflow": "Normal capacity is attempted first; only explicitly permitted ranks can consume extra places, with visible warnings.",
    "auto_publish": False, "optimality_claim": "none",
    "not_applied": GREEDY_NOT_APPLIED,
}


def duty_labels(data, shift):
    return {'session_label': shift['type_snapshot']['name'],
            'service_names': [data['services'][sid]['name'] for sid in shift['service_ids']],
            'location_name': data['locations'][shift['location_id']]['name']}


def assignment_fixed(shift, participant):
    if usual_assignee_fixed(shift, participant.get('person_id')):
        return True
    # Earlier templates inherited fixed=True; an explicit edit marks the series modified.
    return participant.get('fixed', bool(shift.get('series_id'))) and not (
        shift.get('series_id') and not shift.get('series_modified'))


def keep_assignment(data, shift, participant):
    return assignment_fixed(shift, participant) or protects_existing(data, shift, participant) or (
        data.get('generation_options', {}).get('mode') == 'fill_gaps')


def can_promote_usual_assignee(data, shift, participant):
    return (usual_assignee_fixed(shift, participant['person_id'])
            and not participant.get('team_lead') and not protects_existing(data, shift, participant))


def replacement_summary(data, removals):
    replacements = [{**r, 'person_name': data['people'].get(r['person_id'], {}).get('display_name', '')}
                    for r in removals]
    return {'replaced_count': len(replacements), 'replacements': replacements,
            'replacement_message': f'Replaced {len(replacements)}'}


def citation_finding_key(f):
    """Fixed-rule solver guard: retain each constraint's citation so trials cannot transfer breaches.

    A person's window breach is independent of its anchor duty. Rule-change effects
    instead use finding_identity.finding_key, which compares obligation substance.
    """
    person_window = f.get('person_id') and f.get('start') and f.get('end')
    detail = f.get('detail')
    if detail:
        # Cause decoration is optional; it must not turn an unchanged absence into a new violation.
        decoration = {'derived_findings'} | ({'classification', 'leave_shift_ids'} if f['code'] == 'UNAVAILABLE' else set())
        detail = {k: v for k, v in detail.items() if k not in decoration} or None
    return repr([f.get(k) for k in ('code', 'person_id', 'rule_id', 'start', 'end')] + [detail]
                + ([] if person_window else [f.get('shift_id')]))


def introduced_supervision_gaps(before, after):
    """Existing gaps may improve; new trainees cannot consume supervision that is already missing."""
    previous = [f for f in finding_observations(before) if f['code'] == 'SUPERVISION_GAP']
    return [f for f in finding_observations(after) if f['code'] == 'SUPERVISION_GAP' and not any(
        old['shift_id'] == f['shift_id'] and aware(old['start']) <= aware(f['start'])
        and aware(f['end']) <= aware(old['end'])
        and old['detail']['trainees'] >= f['detail']['trainees']
        and old['detail']['qualified_supervisors'] <= f['detail']['qualified_supervisors'] for old in previous)]


def coverage_findings(validation):
    """Coverage needs remain usable when their visible issue is an assigned person's blocker."""
    for finding in finding_observations(validation):
        if finding['code'] in COVERAGE_CODES:
            yield finding


def _open_single_seat(data, shift, start, end, type_caps, rule_caps):
    if not (type_caps or rule_caps):
        return False
    presence = TrialPresence({shift['id']: shift})
    presence.load(shift)
    occupied = [interval for intervals in presence.values() for interval in intervals]
    if any(a <= start and end <= b for a, b in occupied):
        return False
    bounds = sorted(coverage_boundaries(data, shift, start, end, presence=presence,
                                       inputs=data.get('_trial_boundary_inputs')))
    zone = data['organisation']['timezone']
    return any(not any(a <= lo and hi <= b for a, b in occupied)
               and (any(a <= lo and hi <= b for a, b in type_caps)
                    or any(within_dates(p, lo, hi, zone)
                           and scope_matches_throughout(data, p['definition']['scope'], None, shift, lo, hi)
                           for p in rule_caps))
               for lo, hi in zip(bounds, bounds[1:]))


def unmet_requirements(validation):
    return [*coverage_findings(validation), *[f for f in finding_observations(validation)
            if f['code'] in {'QUOTA_BELOW_MINIMUM', 'QUOTA_BELOW_TARGET'}]]


def preference_window(data, policy, shift):
    rule, zone = policy['definition']['rule'], data['organisation']['timezone']
    day = aware(shift['start']).astimezone(ZoneInfo(zone)).date()
    first = (day - timedelta(days=(day.weekday() - data['organisation']['week_start']) % 7)
             if rule.get('balance_window', 'week') == 'week'
             else day - timedelta(days=rule.get('balance_window_days', 28) - 1))
    last = first + timedelta(days=7) if rule.get('balance_window', 'week') == 'week' else day + timedelta(days=1)
    if rule.get('balance_window') == 'rota':
        first, last = date.fromisoformat(data['workspace']['starts_on']), date.fromisoformat(data['workspace']['ends_on'])
    return local_midnight(first, zone), local_midnight(last, zone)


def allocation_policy_matches(data, policy, shift, pid):
    if not (data.get('types', {}).get(shift.get('assignment_type_id')) or {}).get('department_id'):
        return False
    cache = data.get('_allocation_match_cache')
    scope = policy['definition']['scope']
    if cache is None:
        return session_matches(data, scope, shift) and _allocation_policy_matches(data, policy, shift, pid)
    session_key = id(policy), shift['id']
    entry = cache.get(session_key)
    if entry is None or entry[0] is not policy:
        signature = ('allocation_scope', policy['status'], policy.get('active', True),
                     policy['department_id'], policy.get('starts_on'), policy.get('ends_on'),
                     json.dumps(scope, sort_keys=True, default=str))
        entry = cache[session_key] = (policy, session_matches(data, scope, shift),
                                      person_free(scope), named_people(scope),
                                      cache.setdefault(signature, {}))
    if not entry[1]:
        return False
    if entry[3] is not None and pid is not None and pid not in entry[3]:
        return False
    key = shift['id'], pid is None if entry[2] else pid
    if key not in entry[4]:
        entry[4][key] = _allocation_policy_matches(data, policy, shift, pid)
    return entry[4][key]


def _allocation_policy_matches(data, policy, shift, pid):
    a, b = aware(shift['start']), aware(shift['end'])
    if not policy_applies(data, policy, pid, shift, a, b) or not scope_matches_throughout(
            data, policy['definition']['scope'], pid, shift, a, b):
        return False
    zone = data['organisation']['timezone']
    lo = max(a, local_midnight(date.fromisoformat(str(policy['starts_on'])), zone)) if policy.get('starts_on') else a
    hi = min(b, local_midnight(date.fromisoformat(str(policy['ends_on'])), zone)) if policy.get('ends_on') else b
    windows = scope_intervals(data, policy['definition']['scope'], pid, lo, hi) if hi > lo else []
    return union_hours(windows) >= duration_hours(a, b) - 1e-9


def has_supervisor_preference(rule):
    return supervisor_condition(rule) is not None or rule.get('supervisor_relationship') == 'mentor'


def preferred_supervisors(data, rule, shift, pid, supervisors):
    eligible = eligible_supervisors(data, rule, shift, supervisors)
    if rule.get('supervisor_relationship') == 'mentor':
        eligible &= set(attached_to(data, pid, shift, aware(shift['start']), aware(shift['end'])))
    return eligible


def allocation_supervisor_present(data, shift, participant, a, b):
    """Allocation credit requires a qualified supervisor throughout the reserved duty."""
    return (qualified_supervisor(data, shift, participant, a, b)
            and aware(participant['start']) <= a and b <= aware(participant['end']))


def preference_load(data, policy, shift, pid, supervisors, history=None):
    """Count canonical matching duties once, within the configured local-day window."""
    rule = policy['definition']['rule']
    lo, hi = preference_window(data, policy, shift)
    entries = history if history is not None else [(s, p) for s in data['shifts'] if not inactive(s)
        for p in s['participants'] if p['person_id'] == pid]
    counts = {supervisor: set() for supervisor in supervisors} if rule['balance_by'] == 'supervisor' else {None: set()}
    mode_shares = {}
    def mode_share(duty):
        modes = {data['services'][sid].get('mode') for sid in duty['service_ids']}
        if not modes or not modes.issubset({'physical', 'virtual'}):
            return None
        return (1 if rule.get('balance_target_mode', 'virtual') in modes else 0) / len(modes)
    for old, participant in entries:
        a, b = aware(participant['start']), aware(participant['end'])
        if old['id'] == shift['id'] or not lo <= a < hi or not policy_applies(data, policy, pid, old, a, b):
            continue
        if not scope_intervals(data, policy['definition']['scope'], pid, a, b):
            continue
        if rule['balance_by'] == 'supervisor_group':
            supervisor = participant.get('supervisor_person_id')
            if not supervisor or not eligible_supervisors(data, rule, old, {supervisor}):
                continue
        key = participant.get('supervisor_person_id') if rule['balance_by'] == 'supervisor' else None
        if key in counts:
            counts[key].add(old['id'])
        if rule['balance_by'] == 'service_mode':
            share = mode_share(old)
            if share is not None:
                mode_shares[old['id']] = share
    if rule['balance_by'] == 'service_mode':
        current = mode_share(shift)
        if current is None or not mode_shares:
            return 0
        actual = sum(mode_shares.values()) / len(mode_shares)
        return (actual - rule.get('balance_target_share', 0.5)) * (2 * current - 1)
    return min((len(duties) for duties in counts.values()), default=0)


def allocation_strengths(data):
    from packages.contracts.schemas import ScoringSettings
    options = data.get('generation_options', data.get('generation_defaults')) or {}
    return ScoringSettings.model_validate(options.get('scoring') or {}).strengths.model_dump()


def allocation_weight(policy, strengths):
    """Preference priority units relative to medium, retaining exact configured ratios."""
    return Fraction(strengths[policy['definition'].get('strength', 'medium')], strengths['medium'])


def lead_preference_rules(data):
    return [policy for policy in data['policies']
            if policy['definition']['rule']['kind'] == 'allocation_preference'
            and policy['definition']['rule'].get('lead_priority')]


def lead_priority_weight(policy, strengths):
    return allocation_weight(policy, strengths) * policy['definition']['rule']['lead_priority']


def lead_priority(data, rules, shift, person_id, *, strengths=None):
    strengths = data['_allocation_strengths'] if strengths is None else strengths
    return sum(lead_priority_weight(policy, strengths)
               for policy in rules if allocation_policy_matches(data, policy, shift, person_id))


def least_used_lead_goals(data):
    """Use the same resolved source goals and history keys as the publication ledger."""
    from .fairness import goal_groups, goal_identity

    def enabled(policy):
        return policy['definition']['rule'].get('aim') == 'least_used_lead'

    if not any(map(enabled, data['policies'])):
        return []
    history = data.get('fairness_history') or {}
    goals = {goal_identity(p): p for group in goal_groups(data) for p in group if enabled(p)}
    return [(p, history.get(key, {}).get('people', {})) for key, p in goals.items()]


def least_used_lead_groups(data, shift, candidates, goals, rules, strengths, earlier_turns):
    """Index qualified candidates by goal and equal Lead priority."""
    from .fairness import goal_applies
    check = data.get('_check_budget', lambda: None)
    priorities, groups = {}, []
    for policy, history in goals:
        counts = defaultdict(dict)
        for pid, participant in candidates.items():
            check()
            a, b = aware(participant['start']), aware(participant['end'])
            # shortcut: rota-end rolling windows leave earlier duties unranked, upgrade ledger and ranking together for per-duty windows.
            if (within_dates(policy, a, b, data['organisation']['timezone'])
                    and goal_applies(data, policy, pid, shift, a, b)):
                if pid not in priorities:
                    priorities[pid] = lead_priority(data, rules, shift, pid, strengths=strengths)
                prior = int(history.get(pid, {}).get('value', 0))
                counts[priorities[pid]][pid] = prior + earlier_turns(policy, pid)
        groups.extend((policy, group) for group in counts.values())
    if groups:
        for pid in candidates.keys() - priorities.keys():
            priorities[pid] = lead_priority(data, rules, shift, pid, strengths=strengths)
    return priorities, groups


def lead_history_costs(groups):
    costs = defaultdict(int)
    for _, counts in groups:
        least = min(counts.values())
        for pid, turns in counts.items():
            costs[pid] += turns - least
    return costs


def overtime_scope_choices(data, scope, service_sets, service_id=None, assignment_type_id=None, *, filters=None):
    """Narrow each dimension once; unknown fields preserve cross-dimension OR branches."""
    from .conditions import evaluate, scope_tree
    from .validation import ancestor_ids
    tree = scope_tree(scope)

    def matches(field, held):
        return not tree or evaluate(tree, lambda key, *_: held if key == field else None)

    filters = filters or {}
    measured_services = set(filters.get('service_ids') or ())
    measured_types = set(filters.get('assignment_type_ids') or ())
    measured_locations = set(filters.get('location_ids') or ())
    selected_services = scope.get("service_ids") or ([scope["service_id"]] if scope.get("service_id") else [])
    services = [ids for ids in service_sets
                if (not measured_services or not measured_services.isdisjoint(ids))
                and (not service_id or service_id in ids)
                and (not selected_services or set(ids).intersection(selected_services)) and matches("service_ids", set(ids))]
    types = [typ for typ in ([assignment_type_id] if assignment_type_id else data.get("types", {}))
             if (not measured_types or typ in measured_types)
             and (not scope.get("assignment_type_id") or typ == scope["assignment_type_id"])
             and matches("assignment_type_ids", {typ})]
    locations = [loc for loc in data.get("locations", {})
                 if (not measured_locations or loc in measured_locations)
                 and (not scope.get("location_id") or scope["location_id"] in ancestor_ids(data, loc))
                 and matches("location_ids", set(ancestor_ids(data, loc)))]
    if 'locations' not in data and not measured_locations:
        locations.append(None)  # Reduced historical inputs omit the place catalogue.
    return services, types, locations


def overtime_duties(data, policy, pid, start, end, choices, *, allowed=None):
    """Yield a real duty context satisfying the offer and all its limits at the same time."""
    from .validation import location_type_allowed, location_validity_findings

    services, types, places = choices
    if not services or not types or not places:
        return
    department = policy['department_id']
    zone = data['organisation']['timezone']

    def available(row):
        return row.get('department_id', department) == department and valid_dates(row, start, end, zone)

    locations = []
    for place in places:
        if place is None:
            locations.append(place)
            continue
        row = data['locations'][place]
        kind = data.get('location_types', {}).get(row.get('location_type_id'))
        if (kind and available(kind) and available(row)
                and not any(location_validity_findings(data, place, start, end))):
            locations.append(place)
    if not locations:
        return
    found = False
    for ids in services:
        if not all(sid in data['services'] and available(data['services'][sid]) for sid in ids):
            continue
        for typ in types:
            record = data['types'][typ]
            definition = record.get('definition') or {}
            if (not available(record) or len(ids) > 1 and not definition.get('allow_shared_services')
                    or not ids and definition.get('purpose') == 'staffed' and 'services' in data):
                continue
            if found and allowed and set(ids) <= allowed['services'] and typ in allowed['assignment_types']:
                continue
            shift = {'id': ('offer', typ, ids, start, end), 'start': start, 'end': end,
                     'workspace_id': data.get('workspace', {}).get('id'), 'participants': [], 'attributes': {},
                     'service_ids': list(ids), 'assignment_type_id': typ, 'type_snapshot': record,
                     'type_revision': record.get('revision')}
            if 'categories' in data and not qualified(data, pid, shift, definition, start, end):
                continue
            for place in locations:
                if place is not None and not location_type_allowed(definition, data['locations'][place]):
                    continue
                duty = {**shift, 'location_id': place, 'id': (*shift['id'], place)}
                if (allocation_policy_matches(data, policy, duty, pid)
                        and overtime_requirements_cover(data, data['_overtime_offer_limits'], policy, duty, pid)):
                    found = True
                    yield duty
                    break


def overtime_cap_ids(data):
    """Required overtime limits in force, resolved without mutating caller-owned input."""
    policies = data.get('policies') or []

    from .rule_groups import is_cap
    from .rule_lines import expand
    from packages.contracts.rule_catalogue import CATALOGUE_MAPPING

    originals = list((data.get('_overtime_originals') or {}).values()) or list(policies)
    if data.get('_overtime_originals'):
        resolved = policies
    else:
        local = {**data, 'policies': list(originals)}
        resolved = active_rules(list(originals), context=local)
    if '_overtime_authority' in data:
        limits = _overtime_limits({**data, 'policies': resolved})
        return set(limits) | {prior['id'] for pairs in limits.values() for prior, _ in pairs}
    rows = originals
    by_id = {p['id']: p for p in rows}
    by_catalogue = defaultdict(list)
    catalogue_by_source = defaultdict(set)

    def lineage_row(policy):
        return ((policy.get('status') == 'active' and policy.get('active', True))
                or (policy.get('status') == 'retired' and policy.get('approved_by')))

    def add_catalogue_lineage(key, ident):
        if not ident:
            return
        policy = by_id.get(ident)
        if policy is not None and lineage_row(policy):
            by_catalogue[key].append(ident)

    for policy in rows:
        rule = policy.get('definition', {}).get('rule', {})
        if rule.get('kind') == 'catalogue' and lineage_row(policy):
            by_catalogue[(policy.get('department_id'), rule.get('id'))].append(policy['id'])
    for binding in data.get('source_bindings') or []:
        binding = binding.get('data', binding)
        source = binding.get('source') or {}
        source_rule = (source.get('definition') or {}).get('rule') or {}
        source_catalogue_id = binding.get('source_catalogue_id') or source_rule.get('id')
        entry_id = CATALOGUE_MAPPING.get(source_catalogue_id, source_catalogue_id)
        if not entry_id:
            continue
        department_id = binding.get('department_id') or source.get('department_id')
        key = (department_id, entry_id)
        if binding.get('source_policy_id'):
            catalogue_by_source[binding['source_policy_id']].add(key)
        add_catalogue_lineage(key, binding.get('source_policy_id'))
        for destination in binding.get('destinations') or []:
            if destination.get('kind') == 'policy':
                add_catalogue_lineage(key, destination.get('id'))

    roots = []
    for policy in resolved:
        if policy.get('status') != 'active' or not policy.get('active', True):
            continue
        rule = policy['definition']['rule']
        if rule.get('kind') == 'catalogue':
            roots.extend((copy, policy) for copy in expand(policy) if is_cap(copy))
        elif is_cap(policy):
            roots.append((policy, by_id.get(policy['id'], policy)))

    queued = []
    catalogue_keys = set()
    for policy, source in roots:
        queued.append(policy['id'])
        # A live zero copy with a transient id still answers for the policy it was drawn from.
        queued.extend((policy.get('_source_policy_id'), source.get('_source_policy_id')))
        queued.extend(policy['definition'].get('merged_ids') or [])
        queued.append(policy['definition'].get('replaces_id'))
        source_rule = source.get('definition', {}).get('rule', {})
        if source_rule.get('kind') == 'catalogue':
            catalogue_keys.add((source.get('department_id'), source_rule.get('id')))
        catalogue_keys.update(catalogue_by_source.get(source.get('id') or policy.get('id'), ()))
    for key in catalogue_keys:
        queued.extend(by_catalogue.get(key, ()))
    return _overtime_lineage(by_id, queued)


def _overtime_lineage(by_id, roots, accepts=None):
    """Follow explicit version and merge links once, including older replacement records."""
    ids, queued = set(), list(roots)
    while queued:
        ident = queued.pop()
        if not ident or ident in ids:
            continue
        policy = by_id.get(ident)
        if accepts and (not policy or not accepts(policy)):
            continue
        ids.add(ident)
        if policy is None:
            continue
        definition = policy.get('definition') or {}
        merged = definition.get('merged_ids') or ()
        # A combined catalogue row does not make each line a successor of every input.
        if not accepts or len(merged) == 1 or definition['rule']['kind'] == 'catalogue':
            queued.extend(merged)
        queued.append(definition.get('replaces_id') or policy.get('replaces_id'))
    return ids


def _grouped_overtime_sources(originals, roots):
    """Index the approved inputs of a group by the actual scope of each duty line."""
    from .rule_groups import _canonical_scope, is_cap
    from .rule_catalogue_migration import legacy_line_id

    sources = defaultdict(list)
    for ident in roots:
        row = originals[ident]
        definition = row['definition']
        merged = definition.get('merged_ids') or ()
        catalogue = definition['rule']['kind'] == 'catalogue'
        if len(merged) < 2 and not catalogue:
            continue
        for key in merged:
            old = originals.get(key)
            if not old or old['status'] != 'retired' or not old.get('approved_by'):
                continue
            if old['definition']['rule']['kind'] == 'catalogue':
                continue  # Catalogue versions require their own stable line identity.
            for n, copy in enumerate(active_rules([{**old, 'status': 'active', 'active': True}], overrides=False)):
                rule = copy['definition']['rule']
                if not is_cap(copy) and rule['kind'] != 'allocation_overtime':
                    continue
                # A catalogue migration projects legacy rows in their original order.
                target = legacy_line_id(key, n) if catalogue else None
                scope = copy['definition']['scope']
                for pid in scope.get('person_ids') or [None]:
                    atom = {**scope, 'person_ids': [pid]} if pid else scope
                    sources[json.dumps(_canonical_scope(atom))].append((copy, target))
    return sources


def _grouped_overtime_lines(policy, sources):
    """A merged limit can cover several periods. Each input authorizes only its own dates."""
    from .rule_groups import _canonical_scope, overtime_series_key

    rule = policy['definition']['rule']
    line = (policy.get('template_line') or {}).get('id')
    scope = json.dumps(_canonical_scope(policy['definition']['scope']))
    for old, target in sources.get(scope, ()):
        previous = old['definition']['rule']
        if (target is not None and target != line or rule['kind'] != previous['kind']
                or rule.get('metric') != previous.get('metric')):
            continue
        bounds = (policy, old, previous) if rule['kind'] == 'block_quota' else (policy, old)
        start = max((r['starts_on'] for r in bounds if r.get('starts_on')), default=None)
        end = min((r['ends_on'] for r in bounds if r.get('ends_on')), default=None)
        if start and end and start >= end:
            continue
        projected = {**policy, 'starts_on': start, 'ends_on': end}
        if series := overtime_series_key(old):
            projected['_overtime_series'] = series
        yield old, projected


def overtime_authority(current, inputs, department_id, adjustments):
    """Keep each current limit tied to its own approved history, never its catalogue neighbours."""
    from .rule_groups import is_cap
    from .rule_lines import measure

    originals = {p['id']: p for p in inputs['policies'] if p['department_id'] == department_id}
    lines = {key: {line['id']: measure(rule, line) for line in rule.get('lines') or ()}
             for key, row in originals.items()
             if (rule := row['definition']['rule'])['kind'] == 'catalogue'}

    def predecessors(row, line_id):
        rule = row['definition']['rule']

        def approved(previous):
            if previous['id'] == row['id']:
                return True
            if previous['status'] != 'retired' or not previous.get('approved_by'):
                return False
            prior = previous['definition']['rule']
            if rule['kind'] == 'catalogue':
                return (prior.get('id') == rule['id'] and line_id in lines.get(previous['id'], ())
                        and lines[previous['id']][line_id] == lines[row['id']].get(line_id))
            return prior['kind'] == rule['kind'] and prior.get('metric') == rule.get('metric')

        return _overtime_lineage(originals, [row['id']], approved)

    # Conversion consumes an exact destination line and restores its source identity.
    # An approved version carries only the pins of predecessors that held that line.
    destinations = {}
    for key, line_ids in lines.items():
        row = originals[key]
        if row['status'] == 'active' and row.get('active', True) and row['definition']['rule'].get('on', True):
            for line_id in line_ids:
                ids = predecessors(row, line_id)
                for ident in ids:
                    destinations[ident, line_id] = ids
    aliases, bound_pauses = defaultdict(set), defaultdict(list)
    for binding in inputs.get('source_bindings', ()):
        if binding.get('status', 'active') != 'active' or not binding.get('active', True):
            continue
        binding = binding.get('data', binding)
        if (binding.get('department_id') or binding['source']['department_id']) != department_id:
            continue
        for target in binding['destinations']:
            if target['kind'] == 'policy':
                source = binding['source_policy_id'], target['source_line_index']
                matching = destinations.get((target['id'], target['line_id']), ())
                aliases[source].update(matching)
                bound_pauses[source].extend(adj for adj in adjustments if adj['mode'] == 'off'
                    and adj['policy_id'] in matching
                    and adj.get('line_id') in (None, target['line_id']))

    groups = {}

    def grouped_lines(policy, ids):
        key = frozenset(ids)
        if key not in groups:
            groups[key] = _grouped_overtime_sources(originals, ids)
        for old, projected in _grouped_overtime_lines(policy, groups[key]):
            prior = predecessors(originals[old['id']], None)
            yield prior, projected
            # A migrated group owns only its exact catalogue line. Look up
            # its primitive inputs only after matching that line.
            if any(originals[i]['definition']['rule']['kind'] == 'catalogue' for i in ids) and any(
                    originals[i]['definition'].get('merged_ids') for i in prior):
                yield from grouped_lines(projected, prior)

    authority, offers = [], []
    for policy in active_rules(current):
        if policy['department_id'] != department_id:
            continue
        template = policy.get('template_line') or {}
        original = originals.get(policy['id'])
        source = policy['id'], template.get('line', -1)
        if source in aliases and not aliases[source]:
            # A reconstructed source needs a surviving approved destination for this exact line.
            continue
        ids = predecessors(original, template.get('id')) if original else {policy['id']}
        pins = ids | aliases.get(source, set())
        rule = policy['definition']['rule']
        slot = template.get('slot')
        if slot is None and (rule['kind'] == 'max_consecutive_weekends'
                             or rule['kind'] == 'block_quota' and rule['comparison'] == 'maximum'):
            # Reassembled primitive maxima keep their bound in the rule body.
            slot = 'max'
        if pauses := [adj for adj in bound_pauses[source] if adj.get('number') in (None, slot)]:
            policy = {**policy, '_overtime_pauses': pauses}
        if not is_cap(policy) and (rule['kind'] != 'allocation_overtime' or policy.get('_overtime_request')):
            continue
        if original and any(originals[i]['definition'].get('merged_ids') for i in ids):
            for prior, projected in grouped_lines(policy, ids):
                if is_cap(policy):
                    authority.append({'sources': sorted(ids | prior), 'pins': sorted(prior), 'cap': projected})
                else:
                    offers.append({'sources': sorted(prior), 'offer': projected})
        if is_cap(policy):
            authority.append({'sources': sorted(ids), 'pins': sorted(pins), 'cap': policy})
        else:
            offers.append({'sources': sorted(pins), 'offer': policy})
    return authority, offers


def _overtime_limits(data):
    """Pair captured bounds with current permission. No live overlay is different from an empty one."""
    from .rule_groups import is_cap

    authority = data.get('_overtime_authority')
    if authority is None:
        return None
    captured = defaultdict(list)
    for cap in data['policies']:
        if is_cap(cap):
            source = cap.get('_source_policy_id') or cap['id']
            captured[source, (cap.get('template_line') or {}).get('id')].append(cap)
    limits = defaultdict(list)
    for entry in authority:
        current = entry['cap']
        line = (current.get('template_line') or {}).get('id')
        for source in entry['sources']:
            for prior in captured[source, line]:
                if (prior['department_id'] != current['department_id']
                        or (prior['id'] == current['id'] and not line
                            and (prior.get('template_line') or {}).get('line') != (current.get('template_line') or {}).get('line'))
                        or prior['definition']['rule']['kind'] != current['definition']['rule']['kind']
                        or prior['definition']['rule'].get('metric') != current['definition']['rule'].get('metric')):
                    continue
                for pin in entry['pins']:
                    limits[pin].append((prior, current))
    return limits


def _standalone_overtime_limits(data, rules):
    """Without a draft overlay, use the approved rows saved before line expansion."""
    from .rule_groups import _canonical_scope, is_cap

    originals = data['_overtime_originals']
    inputs = {**data, 'policies': list(originals.values())}
    departments = {p['department_id'] for p in rules if p['definition']['rule']['kind'] == 'allocation_overtime'}
    authority = [entry for department in departments for entry in overtime_authority(data, inputs, department, ())[0]]
    limits = _overtime_limits({**data, '_overtime_authority': authority})

    # Old unversioned catalogue snapshots identify an entry by its catalogue id.
    # Require the same single bound and scope. Never infer this on a live draft.
    def legacy_key(row, cap):
        rule = row['definition']['rule']
        if (rule['kind'] == 'catalogue' and len(rule['lines']) == 1 and not row.get('revision')
                and not row['definition'].get('merged_ids') and not row['definition'].get('replaces_id')):
            return (row['department_id'], rule['id'], cap['kind'], cap['definition']['rule'].get('metric'),
                    json.dumps(_canonical_scope(cap['definition']['scope'])))

    unversioned = {}
    for entry in authority:
        cap = entry['cap']
        if (source := originals.get(cap['id'])) and (key := legacy_key(source, cap)):
            unversioned[key] = cap
    if unversioned:
        for old in originals.values():
            if old['status'] == 'retired' and old.get('approved_by') and old['definition']['rule']['kind'] == 'catalogue':
                for prior in active_rules([{**old, 'status': 'active', 'active': True}]):
                    if is_cap(prior) and (cap := unversioned.get(legacy_key(old, prior))):
                        limits[old['id']].append((prior, cap))
    return limits


def _overtime_paused(data, policy, shift, pid):
    zone = data['organisation']['timezone']
    start, end = aware(shift['start']), aware(shift['end'])
    return any(adj.get('person_id') in (None, pid)
               and (not adj.get('starts_on') or local_midnight(date.fromisoformat(adj['starts_on']), zone) < end)
               and (not adj.get('ends_on') or start < local_midnight(date.fromisoformat(adj['ends_on']), zone))
               for adj in policy.get('_overtime_pauses', ()))


def _covers_overtime(data, cap, shift, pid, participant, *, check_pause=True):
    from .quotas import quota_contribution

    if (check_pause and _overtime_paused(data, cap, shift, pid)
            or not allocation_policy_matches(data, cap, shift, pid)):
        return False
    rule = cap['definition']['rule']
    if rule['kind'] != 'block_quota':
        return True
    a, b = aware(shift['start']), aware(shift['end'])
    if not valid_dates(rule, a, b, data['organisation']['timezone']):
        return False
    # Permission probes can identify a type without carrying its booked revision.
    if 'definition' not in (shift.get('type_snapshot') or {}) or 'type_revision' not in shift:
        typ = data.get('types', {}).get(shift.get('assignment_type_id'))
        if typ is None:
            return False
        shift = {'type_revision': typ.get('revision'), **shift,
                 'type_snapshot': {'definition': {}, **typ, **(shift.get('type_snapshot') or {})}}
    # Older snapshots omit fields which default to unrestricted duty counts.
    if not {'participation', 'assignment_type_ids', 'metric', 'overtime'} <= rule.keys():
        rule = {'participation': [], 'assignment_type_ids': [], 'metric': 'duties', 'overtime': 'include', **rule}
        cap = {**cap, 'definition': {**cap['definition'], 'rule': rule}}
    if participant is None:
        participant = {'participation': participation_for(data, pid, shift, a, b),
                       'team_lead': rule['metric'] == 'lead_turns' and leadership.coverage_qualified(data, pid, shift, a, b)}
    candidate = {'person_id': pid, 'start': shift['start'], 'end': shift['end'], **participant, 'overtime': True}
    try:
        credit = quota_contribution(data, cap, pid, shift, candidate, [], a, b)
    except ValueError:
        return False
    field = {'duties': 'duty', 'lead_turns': 'duty', 'session_units': 'session_units', 'weekends': 'weekends',
             'workload_credit': 'credits', 'training_credit': 'credits'}.get(rule['metric'], 'intervals')
    return bool(credit and credit[field])


def _required_overtime_limits(data, limits, policy):
    """All different limits bind. Only equivalent consecutive blocks form one obligation."""
    from .rule_groups import overtime_series, overtime_series_key

    required = policy['definition']['rule'].get('required_policy_ids', ())
    series = defaultdict(list)
    for pin in dict.fromkeys([*required, *policy.get('_overtime_holders', ())]):
        pairs = limits.get(pin, ())
        if len(required) > 1 and len(pairs) == 1 and pin in required:
            prior, current = pairs[0]
            key = current.get('_overtime_series') or overtime_series_key(current)
            if key and (prior['id'] == current['id'] or (
                    key == overtime_series_key(prior) and prior['starts_on'] == current['starts_on']
                    and prior['ends_on'] == current['ends_on'])):
                series[key].append((prior, current))
                continue
        yield pairs
    for pairs in series.values():
        blocks = [(cap['starts_on'], cap['ends_on']) for _, cap in pairs]
        if overtime_series(blocks, data['organisation'].get('week_start', 0)):
            yield pairs
        else:
            yield from ([pair] for pair in pairs)


def overtime_requirements_cover(data, limits, policy, shift, pid, participant=None):
    return all(any(all(_covers_overtime(data, cap, shift, pid, participant) for cap in pair)
                   for pair in pairs) for pairs in _required_overtime_limits(data, limits, policy))


def overtime_requirement_windows(data, limits, policy, pid, start, end):
    """Candidate windows for discovery. The caller still needs one common duty and role witness."""
    from .conditions import scope_segments

    zone = data['organisation']['timezone']

    def windows(row, a, b):
        rule = row['definition']['rule']
        for dated in (row, rule) if rule['kind'] == 'block_quota' else (row,):
            if dated.get('starts_on'):
                a = max(a, local_midnight(date.fromisoformat(str(dated['starts_on'])), zone))
            if dated.get('ends_on'):
                b = min(b, local_midnight(date.fromisoformat(str(dated['ends_on'])), zone))
        if a >= b:
            return
        scope = row['definition']['scope']
        for lo, hi, matches in scope_segments(data, scope, pid, None, a, b):
            if matches:
                yield from scope_intervals(data, scope, pid, lo, hi)

    parts = list(windows(policy, start, end))
    for pairs in _required_overtime_limits(data, limits, policy):
        allowed = set()
        for prior, current in pairs:
            allowed.update(piece for a, b in parts for lo, hi in windows(prior, a, b)
                           for piece in windows(current, lo, hi))
        parts = sorted(allowed)
        if not parts:
            break
    return parts


def allocation_index(data, first, last):
    """Index immutable resolved inputs once, rather than scan historical requests at every candidate place."""
    policies = data['policies']
    cached = data.get('_allocation_index')
    if cached is not None and cached.get('authority') is not data.get('_overtime_authority'):
        cached = None
    if (cached is not None and cached['policies'] is policies and cached['count'] == len(policies)
            and cached['first'] <= first and last <= cached['last']):
        return cached
    period = data.get('workspace') or {}
    first = min(first, date.fromisoformat(str(period['starts_on']))) if period.get('starts_on') else first
    last = max(last, date.fromisoformat(str(period['ends_on']))) if period.get('ends_on') else last
    if cached is not None and cached['policies'] is policies and cached['count'] == len(policies):
        first, last = min(first, cached['first']), max(last, cached['last'])
    rules, requests, overtime = [], {}, defaultdict(list)
    for policy in policies:
        if policy['definition']['rule']['kind'] not in {'allocation_preference', 'allocation_overtime'}:
            continue
        if not policy.get('_overtime_request'):
            rules.append(policy)
            if policy['definition']['rule']['kind'] == 'allocation_overtime':
                people = named_people(policy['definition']['scope'])
                for pid in people if people is not None else (None,):
                    overtime[pid].append(policy)
            continue
        scope = policy['definition']['scope']
        people = named_people(scope)
        people = data['people'] if people is None else people
        lo = max(first, date.fromisoformat(str(policy['starts_on']))) if policy.get('starts_on') else first
        hi = min(last, date.fromisoformat(str(policy['ends_on']))) if policy.get('ends_on') else last
        days = (map(date.fromisoformat, policy['_overtime_dates']) if policy.get('_overtime_dates') is not None else
                (lo + timedelta(days=n) for n in range((hi - lo).days)))
        for day in days:
            if lo <= day < hi and day.weekday() in scope.get('weekdays', range(7)):
                for pid in people:
                    requests.setdefault((pid, day), []).append(policy)
    limits = _overtime_limits(data)
    if limits is None and overtime and data.get('_overtime_originals'):
        limits = _standalone_overtime_limits(data, rules)
    cached = {'policies': policies, 'count': len(policies), 'first': first, 'last': last,
              'rules': rules, 'requests': requests, 'overtime': overtime,
              'authority': data.get('_overtime_authority'), 'limits': limits,
              'caps': overtime_cap_ids(data) if limits is None else None}
    data['_allocation_index'] = cached
    return cached


def overtime_source_key(source):
    """Line ids survive proposals, inserted lines and catalogue conversion; policy/position are audit metadata."""
    return (('line', source['line_id']) if source.get('line_id') else
            ('legacy', source.get('policy_id'), source.get('line_index')))


def overtime_source_matches(source, policy):
    template = policy.get('template_line') or {}
    if source.get('line_id'):
        return template.get('id') == source['line_id']
    return policy['id'] == source.get('policy_id') and (
        source.get('line_index') is None or template.get('line') == source['line_index'])


def overtime_role_depends_on_lead(data, shift, pid, participant, *, launch=None):
    """Keep captured role requirements visible when a live cap or offer is withdrawn."""
    from .rule_groups import is_cap

    for context in (data, launch):
        if context is None:
            continue
        offers = [*context['policies'], *(row['offer'] for row in context.get('_overtime_current_offers', ()))]
        pins = {pin for policy in offers
                if policy['definition']['rule']['kind'] == 'allocation_overtime'
                and allocation_policy_matches(context, policy, shift, pid)
                for pin in policy['definition']['rule'].get('required_policy_ids', ())}
        if not pins:
            continue
        lead = {**participant, 'team_lead': True}
        for entry in context.get('_overtime_authority', ()):
            cap = entry['cap']
            if (pins.intersection(entry['pins']) and cap['definition']['rule'].get('metric') == 'lead_turns'
                    and _covers_overtime(context, cap, shift, pid, lead, check_pause=False)):
                return True
        for cap in context['policies']:
            if not is_cap(cap) or cap['definition']['rule'].get('metric') != 'lead_turns':
                continue
            source = cap.get('_source_policy_id') or cap['id']
            line = (cap.get('template_line') or {}).get('line', -1)
            aliases = {target['id'] for row in context.get('source_bindings', ())
                       for binding in (row.get('data', row),)
                       if binding['source_policy_id'] == source
                       for target in binding['destinations']
                       if target['kind'] == 'policy' and target['source_line_index'] == line}
            if ({cap['id'], source} | aliases) & pins and _covers_overtime(
                    context, cap, shift, pid, lead, check_pause=False):
                return True
    return False


def allocation_settings(data, shift, pid, supervisor_id=None, priority_field='priority', history=None, *, candidate_overtime=False):
    """Reuse rule scopes; permissions must cover the entire reserved duty."""
    a, b = aware(shift['start']), aware(shift['end'])
    priority, overtime = 0, False
    overtime_priority = 0
    strengths = data.get('_allocation_strengths') or allocation_strengths(data)
    zone = data['organisation']['timezone']
    first, last = a.astimezone(ZoneInfo(zone)).date(), (b - timedelta(microseconds=1)).astimezone(ZoneInfo(zone)).date() + timedelta(days=1)
    index = allocation_index(data, first, last)
    offers = []
    for policy in index['rules']:
        rule = policy['definition']['rule']
        if not allocation_policy_matches(data, policy, shift, pid):
            continue
        if rule['kind'] == 'allocation_preference':
            present = {p['person_id'] for p in shift['participants'] if allocation_supervisor_present(data, shift, p, a, b)}
            eligible = preferred_supervisors(data, rule, shift, pid, present & {supervisor_id} if supervisor_id else present)
            if has_supervisor_preference(rule) and not eligible:
                continue
            weight = allocation_weight(policy, strengths)
            if priority_field != 'session_priority':
                priority += weight * rule.get(priority_field, 0)
            overtime_priority += weight * rule.get('overtime_priority', 0)
            if priority_field == 'priority' and rule.get('balance_by', 'none') != 'none':
                priority -= float(weight) * rule.get('balance_weight', 1) * preference_load(data, policy, shift, pid, eligible, history)
        else:
            offers.append(policy)
    overtime = allocation_overtime_allowed(data, shift, pid, offers=offers)
    if priority_field == 'session_priority':
        priority = allocation_tier(data, shift, pid, supervisor_id, rules=allocation_order_rules(index['rules']))
    elif priority_field == 'priority':
        from .fairness_distribution import marginal_priority
        priority += marginal_priority(data, shift, {
            'person_id': pid, 'start': shift['start'], 'end': shift['end'],
            'overtime': candidate_overtime, 'supervisor_person_id': supervisor_id}, history or [])
    return priority, overtime, overtime_priority


def allocation_overtime_allowed(data, shift, pid, *, offers=None, participant=None):
    """Canonical overtime permission without calculating unrelated preference priorities."""
    a, b = aware(shift['start']), aware(shift['end'])
    zone = data['organisation']['timezone']
    first, last = a.astimezone(ZoneInfo(zone)).date(), (b - timedelta(microseconds=1)).astimezone(ZoneInfo(zone)).date() + timedelta(days=1)
    index = allocation_index(data, first, last)
    if offers is None:
        rules = index['rules'] if pid is None else (*index['overtime'].get(None, ()), *index['overtime'].get(pid, ()))
        offers = [p for p in rules if p['definition']['rule']['kind'] == 'allocation_overtime'
                  and allocation_policy_matches(data, p, shift, pid)]

    def authorized(policy):
        if index['limits'] is None:
            return set(policy['definition']['rule'].get('required_policy_ids', ())) <= index['caps']
        return overtime_requirements_cover(data, index['limits'], policy, shift, pid, participant)

    def live_versions(policy):
        if '_overtime_current_offers' not in data:
            return [policy]
        template = (policy.get('template_line') or {}).get('id')
        return [offer for row in data['_overtime_current_offers'] for offer in (row['offer'],)
                if policy['id'] in row['sources'] and offer['department_id'] == policy['department_id']
                and (offer.get('template_line') or {}).get('id') == template
                and not _overtime_paused(data, offer, shift, pid)
                and allocation_policy_matches(data, offer, shift, pid)
                and authorized(offer)]

    offers = [(policy, live_versions(policy)) for policy in offers if authorized(policy)]
    offers = [(policy, live) for policy, live in offers if live]
    overtime = any(not p['definition']['rule'].get('volunteer_required', False) and
                   any(not row['definition']['rule'].get('volunteer_required', False) for row in live)
                   for p, live in offers)
    if not overtime and offers:
        windows = {}
        for n in range((last - first).days):
            day = first + timedelta(days=n)
            for policy in index['requests'].get((pid, day), ()):
                source = policy.get('_overtime_source') or {}
                if not authorized(policy) or not any(overtime_source_matches(source, p) for p, _ in offers):
                    continue
                lo, hi = max(a, local_midnight(day, zone)), min(b, local_midnight(day + timedelta(days=1), zone))
                if not policy_applies(data, policy, pid, shift, lo, hi):
                    continue
                key = overtime_source_key(source)
                windows.setdefault(key, []).extend(scope_intervals(data, policy['definition']['scope'], pid, lo, hi))
        # One overnight duty can be covered by adjacent approved daily offers, with no gap or scope widening.
        overtime = any(union_hours(parts) >= duration_hours(a, b) - 1e-9 for parts in windows.values())
    return overtime


def introduced_overflow(before, after):
    """A split of an existing overflow interval is not new capacity consumption."""
    old = [f for f in finding_observations(before) if f['code'] == 'CAPACITY_OVERFLOW']
    return [f for f in finding_observations(after) if f['code'] == 'CAPACITY_OVERFLOW' and not any(
        r['rule_id'] == f['rule_id']
        and (r['detail'].get('line'), r['detail'].get('slot'), counting_key(r['detail']))
            == (f['detail'].get('line'), f['detail'].get('slot'), counting_key(f['detail']))
        and r['detail'].get('supervisor_person_id') == f['detail'].get('supervisor_person_id')
        and (r['detail'].get('service_id') or r['shift_id']) == (f['detail'].get('service_id') or f['shift_id'])
        and aware(r['start']) <= aware(f['start']) and aware(f['end']) <= aware(r['end'])
        and r['detail']['scheduled'] >= f['detail']['scheduled'] for r in old)]


def deficit_score(validation):
    """Mandatory cover, mandatory quotas, then desired cover/quotas; never safety."""
    totals = [0.0] * len(STAGE_ORDER)
    stage_index = {name: index for index, name in enumerate(STAGE_ORDER)}
    combination_ranks = defaultdict(int)
    for finding in finding_observations(validation):
        code, detail = finding['code'], finding.get('detail') or {}
        if code in COVERAGE_CODES:
            if code == 'COVERAGE_TARGET':
                deficit = max(0, detail.get('target', 0) - detail.get('available', 0))
            else:
                deficit = max(1, detail.get('required', 1) - detail.get('available', 0))
            totals[stage_index['mandatory_cover'] if finding['severity'] == 'error' else stage_index['desired']] += deficit
        elif code in {'QUOTA_BELOW_MINIMUM', 'QUOTA_BELOW_TARGET'}:
            totals[stage_index['mandatory_quota'] if finding['severity'] == 'error' else stage_index['desired']] += max(0, -detail.get('difference', 0))
        elif code == STAFFING_COMBINATION_TARGET:
            key = finding['shift_id'], finding['rule_id'], detail.get('line'), counting_key(detail)
            combination_ranks[key] = max(combination_ranks[key], detail['combination_rank'])
    totals[stage_index['desired']] += sum(combination_ranks.values())
    return tuple(round(v, 6) for v in totals)


def combination_met(validation, shift_id):
    """This session meets the first combination of every staffing preference that applies to it (no finding)."""
    return not any(f['code'] == STAFFING_COMBINATION_TARGET and f['shift_id'] == shift_id
                   for f in finding_observations(validation))


def overflow_rows(data, rule, pid, a, b):
    """The person's rows in a participant limit's overflow categories that can hold inside [a, b), with dates outside
    it dropped. A dated check of any part of the session reads only these to permit the overflow places."""
    data = safety_scope_inputs(data, rule)
    zone, ranks = data['organisation']['timezone'], set(rule['overflow_category_ids'])

    def midnight(day):
        return local_midnight(date.fromisoformat(str(day)), zone)
    return tuple(sorted((r['category_id'], str(r['starts_on']) if r.get('starts_on') and a < midnight(r['starts_on']) else '',
                         str(r['ends_on']) if r.get('ends_on') and midnight(r['ends_on']) < b else '')
                        for r in person_rows(data, 'memberships', pid)
                        if r['category_id'] in ranks and within_dates(r, a, b, zone)))


def combination_profile(data, rules, limits, shift, pid, a, b):
    """What a candidate gives one session's staffing combinations: where each preference credits them, where they
    match each of its groups, where each participant limit counts them (person-dated changes inside the session split
    the segments) and which of its overflow places they may use, and how they take part. Two candidates with the same
    profile change that session's combination findings, and meet its limits, in the same way. None: they match no
    group of a preference that applies here."""
    profile, useful = [], False
    for scope, groups in rules:
        grouped = tuple(tuple(scope_segments(data, group, pid, shift, a, b)) for group in groups)
        credited = tuple(scope_segments(data, scope, pid, shift, a, b)) if any(
            m for segments in grouped for *_, m in segments) else ()
        useful = useful or any(m for *_, m in credited)
        profile.append((credited, grouped))
    if not useful:
        return None
    return (participation_for(data, pid, shift, a, b), tuple(profile),
            tuple((tuple(scope_segments(data, scope, pid, shift, a, b)),
                   overflow_rows(data, rule, pid, a, b) if rule.get('overflow_maximum', 0) else ())
                  for scope, rule in limits))


def _sweep_modes(baseline):
    """Skip the strict pass when no mandatory stage is open; the later pass still fills desired demand."""
    return (True, False) if any(deficit_score(baseline)[:-1]) else (False,)


def _proposal_placements(snapshot, proposal):
    removed = {(r['shift_id'], r['assignment_id']) for r in proposal['removals']}
    kept = {(s['id'], p['person_id']) for s in snapshot['shifts'] for p in s['participants']
            if (s['id'], p['id']) not in removed}
    return kept | {(a['shift_id'], a['participant']['person_id']) for a in proposal['additions']}


def repair_minima(snapshot, result, time_budget, *, cancelled=None, deterministic=False):
    """Try adding work only for people below a mandatory minimum, within the diagnostic allowance."""
    validation = result.get('validation', {})
    if time_budget <= 0 or cancelled and cancelled():
        return result
    short_people = {row['person_id'] for row in finding_observations(validation)
                    if row['code'] == 'QUOTA_BELOW_MINIMUM' and row['severity'] == 'error' and row.get('person_id')}
    if not short_people:
        return result

    from packages.contracts.schemas import GenerationOptions
    from .proposal_reconciliation import comparison, overlay
    options = GenerationOptions.model_validate(snapshot.get('generation_options', snapshot.get('generation_defaults')) or {})
    seconds = min(time_budget, options.diagnostic_seconds)
    deadline = time.monotonic() + seconds
    selected = set(selected_session_ids(snapshot))
    editable = {shift['id'] for shift in snapshot['shifts']
                if shift['id'] in selected and not shift['locked'] and not inactive(shift)}
    incumbent = _proposal_placements(snapshot, result)
    if snapshot['workspace'].get('base_publication_id') or not any(
            (sid, pid) not in incumbent for sid in editable for pid in short_people):
        return result
    candidate = overlay(snapshot, result, range(len(result['additions'])), range(len(result['removals'])), transient=True)
    # Retain the complete incumbent, including its leads, supervision and overtime.
    for shift in candidate['shifts']:
        for participant in shift['participants']:
            participant['_witness_fixed'] = True
    candidate['_minimum_repair_people'] = short_people
    candidate['generation_options'] = {**options.model_dump(mode='json'), 'mode': 'fill_gaps', 'shortlist_width': 0}
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return result
    try:
        from .cp_sat import generate as solve
    except ImportError:
        return result
    repaired = solve(candidate, remaining, workers=1, diagnostic_proposal=True, deterministic=deterministic,
                     cancelled=lambda: time.monotonic() >= deadline or bool(cancelled and cancelled()))
    if (not repaired.get('additions') or repaired.get('removals') or not repaired.get('summary')
            or repaired['status'] != 'candidate_with_gaps'
            or time.monotonic() >= deadline or cancelled and cancelled()):
        return result
    checked = repaired['validation']
    if deficit_score(checked)[1] >= deficit_score(validation)[1]:
        return result
    changes = comparison(validation, checked, aggregate_coverage=False, severities=('error', 'warning'))
    if not changes['no_new_problems']:
        return result

    summary = {**repaired['summary'], **replacement_summary(snapshot, result['removals'])}
    if 'score_before' in result.get('summary', {}):
        before = summary['score_before'] = result['summary']['score_before']
        after = summary['score_saved']
        summary['score_delta'] = (round(after['uncapped_score'] - before['uncapped_score'], 1)
                                  if after['uncapped_score'] is not None and before['uncapped_score'] is not None else None)
        summary['existing_assignments'] = result['summary']['existing_assignments']
        summary['changes_kept'] = result['summary']['changes_kept']
    outcome = {**result, 'validation': checked, 'additions': [*result['additions'], *repaired['additions']],
               'unmet_requirements': unmet_requirements(checked), 'summary': summary,
               'declined_wishes': repaired['declined_wishes'], 'optimality_proven': False,
               'minimum_repair': {'added': len(repaired['additions']), 'search_seconds': repaired['search_elapsed_seconds']}}
    if checked['valid'] and not result.get('diagnostic_proposal'):
        outcome['status'] = 'candidate_feasible'
    if 'objectives' in result:
        # The original objective proof describes a different incumbent.
        for key in ('objectives', 'compiled_component_values', 'allocation_diagnostics', 'fair_share_search'):
            outcome.pop(key, None)
        outcome.update(weighted_status='FEASIBLE', score_completed=repaired['score_completed'],
                       objective_components=repaired['objective_components'], breaks=repaired['breaks'])
    if time.monotonic() >= deadline or cancelled and cancelled():
        return result
    return outcome


def requires_weekly_solver(snapshot):
    from .weekly_rounds import strict_rules
    return bool(strict_rules(active_rules(snapshot)))


def effective_engine(snapshot, configured):
    """Select the actual engine before freezing compiler and checkpoint identity."""
    return 'cp_sat' if configured == 'legacy' and requires_weekly_solver(snapshot) else configured


def scheduler_version_stale(snapshot, result):
    """Use the same engine and version check for a full job and its bounded read projection."""
    from .solver_rules import COMPILER_VERSION

    engine = snapshot.get('generation_engine', 'legacy')
    actual = result.get('algorithm_version')
    if snapshot.get('strict_weekly_rounds') or (result.get('validation') or {}).get('weekly_rounds'):
        if engine != 'cp_sat' or (result and not actual):
            return True
    if engine == 'cp_sat':
        return snapshot.get('compiler_version') != COMPILER_VERSION or actual not in (None, COMPILER_VERSION)
    return engine != 'legacy' or actual not in (None, ALGORITHM_VERSION)


def generate(snapshot: dict, time_budget_seconds: float | None = None, *, cancelled=None, deterministic=False) -> dict:
    if effective_engine(snapshot, 'legacy') == 'cp_sat':
        # Greedy placements cannot certify a global round optimum.
        from .cp_sat import generate as solve
        return solve(snapshot, time_budget_seconds, cancelled=cancelled, deterministic=deterministic)
    placement_budget = time_budget_seconds
    if placement_budget is None:
        from packages.contracts.schemas import GenerationOptions
        placement_budget = 90.0
        options = GenerationOptions.model_validate(snapshot.get('generation_options', snapshot.get('generation_defaults')) or {})
        time_budget_seconds = max(placement_budget, options.search_minutes * 60)
    started = time.monotonic()
    deadline = started + time_budget_seconds
    result = _generate_with_redistribution(snapshot, placement_budget, cancelled=cancelled)
    finished_placement = time.monotonic()
    remaining = deadline - finished_placement
    open_required = deficit_score(result['validation'])[0] if result['status'] == 'candidate_with_gaps' else 0
    # shortcut: repair up to 4 open places (1 repaired in 0.01-3.6 s; 36-38 took 36-40 s); revisit with larger successful repairs.
    if open_required > 4:
        result.setdefault('warnings', []).append(
            f'Required-cover repair skipped because {open_required:g} required places were open.')
    elif open_required and finished_placement < started + placement_budget and not (cancelled and cancelled()):
        try:
            from .cp_sat import generate as required_cover
            from .solver_control import SolverControl
            control = SolverControl(cancelled=lambda: time.monotonic() >= deadline or bool(cancelled and cancelled()))
            placements = _proposal_placements(snapshot, result)
            repaired = required_cover({**snapshot, '_greedy_required_cover': True, '_greedy_placements': placements},
                                      remaining, workers=1, feasibility_only=True, deterministic=deterministic, _control=control)
            repair_timed_out = repaired.get('status') in {'cancelled', 'unknown_time_limit', 'needs_more_time'}
            if repair_timed_out and control.validated_result is not None:
                repaired = {**control.validated_result, 'solver_status': 'FEASIBLE', 'score_completed': False}
            repair_timed_out = repair_timed_out or repaired.get('search_stop', {}).get('reason') == 'time_limit'
        except ImportError:
            repaired = {'status': 'unavailable'}
            repair_timed_out = False
        if repaired.get('status') == 'candidate_feasible' and repaired.get('validation', {}).get('valid'):
            moved = len(placements - _proposal_placements(snapshot, repaired))
            result = repaired
            result['required_cover_repair'] = {'algorithm_version': repaired['algorithm_version'], 'moved': moved,
                                               'solver_status': repaired['solver_status'],
                                               **{key: result.pop(key) for key in (
                                                   'phase_timings', 'first_solution_seconds', 'search_elapsed_seconds',
                                                   'stop_reason', 'search_stop', 'score_completion_seconds',
                                                   'live_score_metrics', 'improvements_found') if key in result}}
            result['algorithm_version'] = ALGORITHM_VERSION
            result['unmet_requirements'] = unmet_requirements(result['validation'])
            if repair_timed_out:
                result['message'] = ('Search time expired. The complete validated rota is retained; '
                                     'score optimization is unfinished.')
            suggestions = 'suggestion' if moved == 1 else 'suggestions'
            result.setdefault('warnings', []).append(
                f'Required cover was repaired with CP-SAT. The repair moved {moved} greedy {suggestions}.')
        else:
            if repair_timed_out:
                result['status'] = 'unknown_time_limit'
            reason = ('was cancelled' if cancelled and cancelled() else 'ran out of time' if repair_timed_out
                      else 'is unavailable' if repaired.get('status') == 'unavailable'
                      else 'found no valid complete rota')
            result.setdefault('warnings', []).append(
                f'Required-cover repair {reason}; the best partial proposal is retained.')
    if result['status'] in {'candidate_with_gaps', 'unknown_time_limit'}:
        result = repair_minima(snapshot, result, time_budget_seconds, cancelled=cancelled, deterministic=deterministic)
    if cancelled and cancelled():
        result['status'] = 'cancelled'
    if result.get('status') in {'cancelled', 'unknown_time_limit'}:
        reason = 'Search cancelled.' if result['status'] == 'cancelled' else 'Search time expired.'
        result['message'] = (reason + ' The complete validated rota is retained; score optimization is unfinished.'
            if result.get('validation', {}).get('valid') else
            reason + ' The best validated partial proposal is retained, with unfilled places listed in unmet '
            'requirements. This does not prove the requirements conflict.')
    result.update(scope_receipt(snapshot))
    result['not_applied'] = copy.deepcopy(GREEDY_NOT_APPLIED)
    result['elapsed_seconds'] = time.monotonic() - started
    result['time_limit_seconds'] = time_budget_seconds
    return result


def _generate_with_redistribution(snapshot: dict, time_budget_seconds: float, *, cancelled=None) -> dict:
    deadline = time.monotonic() + time_budget_seconds
    first = _generate(snapshot, time_budget_seconds, cancelled=cancelled)
    protection = first.pop('_try_transition_protection', False)
    remaining = deadline - time.monotonic()
    if protection and remaining > 0 and not (cancelled and cancelled()):
        preferred = _generate(snapshot, remaining, cancelled=cancelled, protect_transitions=True)
        pairs = preferred.pop('_protected_transition_pairs', {})
        # The preference may change a greedy choice only when the whole result is feasible
        # and it meets at least as much demand as the existing order.
        if (pairs and preferred['status'] == 'candidate_feasible'
                and deficit_score(preferred['validation']) <= deficit_score(first['validation'])):
            before = _proposal_placements(snapshot, first)
            after = _proposal_placements(snapshot, preferred)
            wins = 0
            for (pid, earlier, later), sid in pairs.items():
                protected = sid, pid
                other = (later if sid == earlier else earlier), pid
                wins += int(protected in after and other in before) - int(other in after and protected in before)
            if wins > 0 and _keeps_transition_quality(snapshot, first, preferred):
                return preferred
    if first.get('status') not in {'candidate_with_gaps', 'unknown_time_limit'} or not first.get('additions'):
        return first
    gaps = {f['shift_id'] for f in first['unmet_requirements'] if f.get('shift_id')}
    remaining = deadline - time.monotonic()
    if not gaps or remaining <= 0 or cancelled and cancelled():
        return first
    # shortcut: one alternative order, not an optimizer; extend only if measured gaps justify it.
    # Rebuild from the immutable input so only this run's suggestions can be redistributed.
    second = _generate(snapshot, remaining, gaps, cancelled=cancelled)
    second.pop('_try_transition_protection', None)
    better = (second.get('validation') and
              deficit_score(second['validation']) < deficit_score(first['validation']))
    chosen = second if better else first
    chosen['redistribution'] = {'attempted': True, 'improved': bool(better), 'passes': 1}
    if not chosen['validation']['valid'] and 'unknown_time_limit' in {first['status'], second['status']}:
        chosen['status'] = 'unknown_time_limit'
    return chosen


def _keeps_transition_quality(snapshot, first, preferred):
    from .proposal_reconciliation import overlay
    from .score import flags, schedule_score

    baseline = {(shift['id'], p['person_id']): flags(p)
                for shift in snapshot['shifts'] for p in shift['participants']}
    options = snapshot.get('generation_options', snapshot.get('generation_defaults'))

    def quality(result):
        candidate = overlay(snapshot, result, range(len(result['additions'])), range(len(result['removals'])),
                            transient=True)
        components = schedule_score(candidate, result['validation'], options, baseline=baseline, limit=0)['components']
        return (components['fairness']['value'], components['stability']['value'])

    return all(old is None or new is not None and new >= old
               for old, new in zip(quality(first), quality(preferred)))


def own_duty_blocked(data, shift, participant, own, known):
    """Would adding this participant give them an error only their own duties decide (OWN_DUTY_CODES)? Checked by the
    shared validator on just their duties and this session (as the fill options check a candidate): milliseconds instead
    of a whole-rota check. Only ever used to skip a trial that the whole-rota check would refuse too. `known` keeps
    each person's errors without the trial until their duties change."""
    pid = participant['person_id']
    kept = {s['id']: s for s in [*own, shift]}
    reduced = {**data, 'shifts': list(kept.values()), 'focus_ids': [i for i in data['focus_ids'] if i in kept],
               '_partial': {'shifts': set(), 'people': {pid}, 'person_shifts': lambda _: kept.values()},
               'quota_subjects': set()}

    def errors():
        result = evaluate(reduced, explain_findings=False, _skip_rounds=True)
        return {(f['code'], f['rule_id'], f['start'], f['end'], f['shift_id'], counting_key(f.get('detail')))
                for f in [*result['session_findings'], *result['person_findings']]
                if f['person_id'] == pid and f['severity'] == 'error' and f['code'] in OWN_DUTY_CODES}
    if pid not in known:
        known[pid] = errors()
    shift['participants'].append(participant)
    try:
        return bool(errors() - known[pid])
    finally:
        shift['participants'].pop()


class Recheck:
    """The run's whole-rota check kept in parts (each session's own checks, each person's), so a trial re-checks only the
    sessions it touches and the person it moves. Every part comes from the shared validator, computed exactly as a whole
    check computes it (`_partial` in validation.evaluate). Shapes, goals and advisory personal findings do not
    guide trial decisions. Resource and session setup checks depend only on fixed inputs. The candidate is still
    checked whole at the end. tests/test_generation_recheck.py compares every trial with a whole check."""

    def __init__(self, data, *, on_scoped_cover_gap=None):
        from .quotas import applicable_policies

        self.data = data
        self.prepared = prepare_assignment_trials(data)
        if on_scoped_cover_gap is not None:
            self.prepared['_on_scoped_cover_gap'] = on_scoped_cover_gap
        self.prepared['_trial_boundary_inputs'] = coverage_boundary_inputs(self.prepared)
        self.prepared['_quota_policies'] = applicable_policies(self.prepared)
        self.setup_cache = {}
        focus = set(data['focus_ids'])
        self.active = {s['id']: s for s in self.prepared['shifts'] if not inactive(s)}
        self.order = {sid: order for order, sid in enumerate(self.active)}
        self.person_duties = defaultdict(set)
        for sid, session in self.active.items():
            for participant in session['participants']:
                self.person_duties[participant['person_id']].add(sid)
        self.live_ids = focus & self.active.keys()
        self.spans = [(aware(s['start']), aware(s['end']), sid) for sid, s in self.active.items() if sid in focus]
        self.peers = {}
        self.order_peers = defaultdict(list)
        groups = mandatory_order_groups(self.prepared, self.active.values(), focus)
        self.order_groups = (focus, self.active.keys(), groups)
        for tiers in groups:
            sessions = {row.shift_id for rows in tiers for row in rows}
            live = sessions & self.live_ids
            for sid in sessions:
                self.order_peers[sid].append(live)
        people = set(data['people']) | {p['person_id'] for s in data['shifts'] for p in s['participants']}
        self.parts = self._check(self.live_ids, people)

    def _check(self, shift_ids, people, changed=frozenset()):
        def person_shifts(pid):
            ids = self.person_duties.get(pid, set()) | changed
            return [self.active[sid] for sid in sorted(ids, key=self.order.__getitem__)]

        r = evaluate({**self.prepared, '_partial': {'shifts': shift_ids, 'people': people,
                     'setup_cache': self.setup_cache, 'person_shifts': person_shifts,
                     'mandatory_order_groups': self.order_groups}}, explain_findings=False)
        sessions, persons, rows = {i: [] for i in shift_ids}, {i: [] for i in [*people, None]}, {i: [] for i in people}
        for f in r['session_findings']:
            sessions[f['shift_id']].append(f)
        for f in r['person_findings']:
            persons.setdefault(f['person_id'], []).append(f)
        for row in (r['quota_report'] or {}).get('rows', []):
            rows[row['person_id']].append(row)
        for group in (sessions, persons):
            for key, findings in group.items():
                group[key] = list(finding_observations({'findings': findings}))
        return sessions, persons, rows

    def touched(self, changed):
        """The changed sessions and every session of this rota overlapping one (pooled cover and clinic-wide limits
        count the people on sessions at the same time)."""
        from .validation_scope import affected_sessions
        affected = set()
        for shift in changed:
            sid = shift['id']
            if sid not in self.peers:
                self.peers[sid] = affected_sessions((), [shift], spans=self.spans) | ({sid} & self.live_ids)
            affected.update(self.peers[sid])
            for peers in self.order_peers.get(sid, ()):
                affected.update(peers)
        return affected

    def result(self, parts=None):
        merged = [{**whole, **part} for whole, part in zip(self.parts, parts or ({}, {}, {}))]
        return {'_plain_findings': True,
                'findings': [f for group in (merged[0], merged[1]) for items in group.values() for f in items],
                'quota_report': {'rows': [r for items in merged[2].values() for r in items]}, '_parts': parts}

    def trial(self, changed, people):
        people = set(people)
        changed_ids = {s['id'] for s in changed if s['id'] in self.active}
        result = self.result(self._check(self.touched(changed), people, changed_ids))
        # The caller restores the trial's assignments before deciding whether to accept.
        result['_changed_duties'] = (changed_ids, {
            pid: {s['id'] for s in changed if s['id'] in changed_ids and any(p['person_id'] == pid for p in s['participants'])}
            for pid in people})
        return result

    def accept(self, result):
        for whole, part in zip(self.parts, result['_parts'] or ({}, {}, {})):
            whole.update(part)
        changed, duties = result['_changed_duties']
        for pid, active in duties.items():
            self.person_duties[pid].difference_update(changed)
            self.person_duties[pid].update(active)


def pair_attached(data, shifts, added, removals, period):
    """Pair each trainee with the consultant they are attached to when both are on a session (required first), where
    the rota check allows it. Only work this run may change: its own additions, or unfixed draft assignments."""
    removed_ids = {r['assignment_id'] for r in removals}
    # An edit retaining the same ID names a lead on a fixed booking.
    mine = {id(r['participant']): r for r in added if r['participant']['id'] not in removed_ids}
    draft_safety = data.get('_draft_type_safety', {})
    paired_cover = [p for p in data['policies'] if p['definition']['rule'].get('companion_count') == 'supervisor']
    for shift in shifts:
        if shift['locked']:
            continue
        definition = (effective_type_definition(data, shift) if draft_safety and draft_type_safety_key(shift) in draft_safety
                      else shift['type_snapshot']['definition'])
        if not definition.get('supervision'):
            continue
        a, b = aware(shift['start']), aware(shift['end'])
        here = {p['person_id']: p for p in shift['participants']}
        for index, p in enumerate(list(shift['participants'])):
            intervals = trainee_intervals(data, shift, p)
            if not intervals or not (id(p) in mine or not (assignment_fixed(shift, p) or protects_existing(data, shift, p))
                                                       and not period.get('base_publication_id')):
                continue
            if p.get('supervisor_person_id') and id(p) not in mine and keep_assignment(data, shift, p) and any(
                    staffing_applies(data, rule, shift, lo, hi) for rule in paired_cover for lo, hi in intervals):
                continue
            attached = attached_to(data, p['person_id'], shift, a, b)
            choices = sorted((q for q in attached if q in here and all(
                qualified_supervisor(data, shift, here[q], lo, hi) for lo, hi in intervals)),
                             key=lambda q: (attached[q] != 'required', q))
            if not choices or p.get('supervisor_person_id') == choices[0]:
                continue
            before = evaluate(data, explain_findings=False)
            paired = {**p, 'supervisor_person_id': choices[0]} if id(p) in mine else {
                **p, 'id': str(uuid.uuid5(uuid.NAMESPACE_URL, data['fingerprint'] + shift['id'] + p['person_id'] + ':attached')),
                'supervisor_person_id': choices[0], 'fixed': False}
            shift['participants'][index] = paired
            after = evaluate(data, explain_findings=False)
            existing_errors = {citation_finding_key(f) for f in finding_observations(before) if f['severity'] == 'error'}
            if any(f['severity'] == 'error' and citation_finding_key(f) not in existing_errors for f in finding_observations(after)):
                shift['participants'][index] = p
                continue
            if id(p) in mine:
                mine[id(p)]['participant'] = paired
            else:
                removals.append({'shift_id': shift['id'], 'assignment_id': p['id'], 'person_id': p['person_id'],
                                 'start': p['start'], 'end': p['end'], 'reason': 'Paired with their attached consultant'})
                added.append({'shift_id': shift['id'], 'participant': paired, **duty_labels(data, shift)})


def _generate(snapshot: dict, time_budget_seconds: float, priority_shifts=(), *, cancelled=None, protect_transitions=False) -> dict:
    deadline = time.monotonic() + time_budget_seconds
    def interrupted():
        return time.monotonic() >= deadline or bool(cancelled and cancelled())

    data = copy.deepcopy(snapshot)
    from .date_sets import prepare_date_sets
    data['_date_set_cache'] = prepare_date_sets(data)
    data = with_series_state(data, cache=True)
    from packages.contracts.schemas import GenerationOptions
    data['generation_options'] = GenerationOptions.model_validate(
        data.get('generation_options', data.get('generation_defaults')) or {}).model_dump(mode='json')
    focus = set(data["focus_ids"])
    selected = set(selected_session_ids(data))
    shifts = [s for s in data["shifts"] if s["id"] in focus & selected and not inactive(s)]
    period = data['workspace']
    from .solver_rules import session_span_days
    if session_span_days(shifts) > MANIFEST['max_period_days'] + 1:
        return {'status': 'unsupported_period', 'algorithm_version': ALGORITHM_VERSION, 'capability_manifest': MANIFEST}
    if len(shifts) > MANIFEST["max_sessions"] or len(data["people"]) > MANIFEST["max_people"]:
        return {"status": "unsupported_size", "algorithm_version": ALGORITHM_VERSION,
                "message": "Narrow the planning period or employee scope to the published bounds", "capability_manifest": MANIFEST}
    # Every rule as the checks read it: a catalogue rule's lines are the kinds they write.
    raw_policies = list(data['policies'])
    data['policies'] = active_rules(raw_policies, context=data)
    data['_overtime_originals'] = {p['id']: p for p in raw_policies}
    leadership.prepare(data)
    rule_kinds = {p['definition']['rule']['kind'] for p in data['policies']}
    unsupported = rule_kinds.difference(MANIFEST['supported_rule_kinds'])
    if unsupported:
        return {"status": "unsupported_rules", "unsupported": sorted(unsupported), "algorithm_version": ALGORITHM_VERSION}
    count_conflicts, _ = leadership.count_conflicts(data, shifts)
    if count_conflicts:
        return {'algorithm_version': ALGORITHM_VERSION, **safety_count_conflict(data, count_conflicts)}
    # Rule definitions stay fixed during trials; stable bucket views reuse the run's applicability cache.
    data['_counted_policies'] = counting_views(data, data['policies'])
    single_seat_rules = [p for p in data['_counted_policies']
        if (rule := p['definition']['rule'])['kind'] == 'maximum_participants'
        and rule['maximum'] == 1 and not rule.get('overflow_maximum')
        and p['definition']['severity'] == 'mandatory' and person_free(p['definition']['scope'])]
    # Which rules and time windows match a session never depends on who is on it: answer each once for the whole run
    # (trials and settings), not once per trial. The final check below runs without them.
    data['_scope_interval_cache'], data['_policy_applies_cache'], data['_allocation_match_cache'] = {}, {}, {}
    data['_staffing_selection_cache'] = {}
    data['_cover_trigger_cache'] = {}
    data['_bucket_keys_cache'] = {}
    data['_workload_matches_cache'] = {}
    data['_allocation_strengths'] = allocation_strengths(data)
    data['_policy_applies_people'] = True
    data['_quota_cache'] = {}
    data['_person_rows'] = index_person_rows(data)
    data['_person_dates_cache'] = {}
    data['_line_index_cache'] = {}
    data['_workload_normalization_cache'] = {}
    order_rules = allocation_order_rules(data['policies'])
    if any(p['definition']['severity'] == 'mandatory' for p in order_rules):
        data['_order_kept_assignments'] = {
            (s['id'], p['person_id']) for s in data['shifts'] for p in s['participants']
            if s['id'] not in focus & selected or s['locked'] or period.get('base_publication_id')
            or keep_assignment(data, s, p)}
    policies_by_id = {p['id']: p for p in data['policies']}

    def can_fill_cover(finding, shift, pid):
        if finding['code'] != 'SCOPED_COVERAGE_GAP':
            return True
        policy = finding.get('_scoped_cover_policy')
        if policy is None:
            # A rule ID can identify several differently scoped copies of one rule line.
            raise RuntimeError('Greedy scheduling requires the scoped cover gap hook to identify the resolved rule copy.')
        rule = policy['definition']['rule']
        return (rule.get('companion_count') == 'supervisor' or not cover_trigger_ids(data, rule, shift, [pid])) and (
            scope_matches_throughout(data, policy['definition']['scope'], pid, shift, aware(finding['start']), aware(finding['end'])))
    removals = []
    if not period.get('base_publication_id'):
        for shift in shifts:
            if shift['locked']:
                continue
            for participant in list(shift['participants']):
                if keep_assignment(data, shift, participant):
                    continue
                pid, a, b = participant['person_id'], aware(participant['start']), aware(participant['end'])
                away = rotation_blocks(data, pid, a, b)
                absent = any(r['person_id'] == pid and overlaps(a, b, aware(r['start']), aware(r['end']))
                             for r in data['availability'])
                if away or absent:
                    shift['participants'].remove(participant)
                    removals.append({'shift_id': shift['id'], 'assignment_id': participant['id'],
                        'person_id': pid, 'start': participant['start'], 'end': participant['end'],
                        'reason': 'External rotation' if away else 'Recorded unavailability'})
    # Quotas cannot select a person-level repair. Recheck them together after
    # repairs instead of recalculating every block after each removed duty.
    repairing = not period.get('base_publication_id')
    repair_data = {**data, 'policies': [p for p in data['policies'] if p['definition']['rule']['kind'] != 'block_quota']} if (
        repairing and any(p['definition']['rule']['kind'] == 'block_quota' for p in data['policies'])) else data
    initial = evaluate(repair_data)
    # Repair only explicit person-level violations, never missing configuration or
    # resource conflicts. Every removal is reviewable and limited to editable duties.
    assignment_limits = {'MAXIMUM_PARTICIPANTS', 'SCOPED_PARTICIPANT_LIMIT'}
    repairable = OWN_DUTY_CODES | assignment_limits | {'NOT_ELIGIBLE', 'RESTRICTION', 'FULL_ASSIGNMENT_REQUIRED',
                                                       'SUPERVISOR_REQUIRED', 'SUPERVISION_PAIRING'}
    protected_pairs = {}
    if repairing:
        editable = {s['id']: s for s in shifts if not s['locked']}
        sides = protected_transition_sides(data['policies'])
        if sides and (conflicts := protected_transition_conflicts(sides, initial)):
            movable = {(p['person_id'], s['id']) for s in editable.values() for p in s['participants']
                       if not keep_assignment(data, s, p)}
            protected_pairs = {(pid, earlier, later): sid for (pid, earlier, later), sid in conflicts.items()
                               if (pid, earlier) in movable and (pid, later) in movable}
        editable_by_person = {}
        for shift in editable.values():
            for p in shift['participants']:
                editable_by_person.setdefault(p['person_id'], []).append(shift)

        def touches_finding(shift, participant, finding):
            if shift['id'] == finding.get('shift_id'):
                return True
            if finding['code'] not in OWN_DUTY_CODES:
                return False  # Qualification and assignment timing belong to this exact duty/person.
            if not finding.get('start') or not finding.get('end'):
                return False
            a, b = aware(participant['start']), aware(participant['end'])
            lo, hi = aware(finding['start']), aware(finding['end'])
            # Rest/travel findings describe the gap between two duties; the editable duty touches its boundary.
            return overlaps(a, b, lo, hi) or finding['code'] in {'MIN_REST', 'TRAVEL_BUFFER'} and (b == lo or a == hi)

        while not interrupted():
            # Independent people can be repaired together; re-evaluate before
            # removing another duty for the same person (rest chains can change).
            conflicts = {}
            for f in finding_observations(initial):
                if f['severity'] != 'error' or f['code'] not in repairable or f.get('person_id') in conflicts:
                    continue
                if not f.get('person_id') and f.get('shift_id') not in editable:
                    continue
                first_to_remove = f.get('shift_id')
                if protect_transitions and protected_pairs and f['code'] == 'FORBIDDEN_TRANSITION':
                    detail = f['detail']
                    pair = detail['from_shift_id'], detail['to_shift_id']
                    protected = protected_pairs.get((f['person_id'], *pair))
                    if protected is not None:
                        first_to_remove = pair[0] if protected == pair[1] else pair[1]
                candidates = sorted(editable_by_person.get(f.get('person_id'),
                    [editable[f['shift_id']]] if f.get('shift_id') in editable else []),
                                    key=lambda s: s['id'] != first_to_remove)
                for shift in candidates:
                    participant = next((p for p in shift['participants'] if (p['person_id'] == f.get('person_id')
                        or f['code'] in assignment_limits and shift['id'] == f.get('shift_id'))
                        and (not f.get('rule_id') or f['code'] not in assignment_limits or scope_matches_throughout(data, policies_by_id[f['rule_id']]['definition']['scope'], p['person_id'], shift, aware(f['start']), aware(f['end'])))
                        and not keep_assignment(data, shift, p) and touches_finding(shift, p, f)), None)
                    if participant:
                        conflicts[participant['person_id']] = f, shift, participant
                        break
            if not conflicts:
                break
            for conflict, shift, participant in conflicts.values():
                shift['participants'].remove(participant)
                removals.append({'shift_id': shift['id'], 'assignment_id': participant['id'],
                    'person_id': participant['person_id'], 'start': participant['start'], 'end': participant['end'],
                    'reason': conflict['message']})
            initial = evaluate(repair_data)
        if repair_data is not data:
            initial = evaluate(data)
    # A trainee not yet paired with their attached consultant is paired at the end (pair_attached), not an input conflict.
    initial_noncoverage = [f for f in finding_observations(initial) if f["severity"] == "error" and f["code"] not in COVERAGE_CODES | {"QUOTA_BELOW_MINIMUM", "ATTACHMENT_PAIRING"}]
    configuration = [f for f in initial_noncoverage if not f.get('person_id')
                     and f['code'] not in assignment_limits | {leadership.LEAD_COUNT_CONFLICT}]
    if configuration:
        return {"status": "invalid_inputs", "validation": initial, "algorithm_version": ALGORITHM_VERSION,
                "removals": [], "message": "Resolve configuration conflicts before scheduling; no changes proposed."}
    tolerated = {citation_finding_key(f) for f in initial_noncoverage}
    timed_out, added = interrupted(), []
    hours = {pid: sum(duration_hours(aware(p["start"]), aware(p["end"])) for s in data["shifts"] if not inactive(s)
                      for p in s["participants"] if p["person_id"] == pid) for pid in data["people"]}
    history = {pid: [] for pid in data['people']}
    own_errors = {}
    for shift in data['shifts']:
        if not inactive(shift):
            for participant in shift['participants']:
                history.setdefault(participant['person_id'], []).append((shift, participant))
    pattern_wishes = {}
    for wish in data.get('wishes') or []:
        if wish_shape(wish) is not None and wish.get('weight'):
            pattern_wishes.setdefault(wish['person_id'], []).append(wish)

    def pattern_priority(pid, shift):
        wishes = pattern_wishes.get(pid)
        if not wishes:
            return 0
        zone = data['organisation']['timezone']
        mine = {}
        a, b = aware(shift['start']), aware(shift['end'])
        # Match a trial's displacement of overlapping duties using only this person's history.
        after = {}
        for old, participant in history[pid]:
            d = day_of(participant['start'], zone)
            mine.setdefault(d, set()).add(old['assignment_type_id'])
            if not overlaps(a, b, aware(participant['start']), aware(participant['end'])):
                after.setdefault(d, set()).add(old['assignment_type_id'])
        trial = {**data, 'wishes': wishes}
        before = wish_outcomes(trial, {pid: mine})
        after.setdefault(day_of(a, zone), set()).add(shift['assignment_type_id'])
        changed = wish_outcomes(trial, {pid: after})
        return sum(w['weight'] * (changed[w['id']][0] - before[w['id']][0])
                   for w in wishes if w['id'] in before)
    options = data['generation_options']
    prefer_places = options['scoring']['weights']['preferences'] > 0
    trainee_order_rules = [p for p in order_rules if trainee_place_ordinal(p['definition']['rule'])
                           and (prefer_places or trainee_place_placement(p, options['allocation_order']) == 'tier')]
    supervision_bookings = data['_supervision_commitments'] = supervision_commitments(data)
    reach_shifts = defaultdict(dict)
    reach_by_week = {}
    if any(counts_distinct_trainees(p) for p in trainee_order_rules):
        for duty in data['shifts']:
            if duty['id'] in focus and not inactive(duty):
                reach_shifts[allocation_week(data, duty)][duty['id']] = duty

    place_tiers = any(trainee_place_placement(p, options['allocation_order']) == 'tier'
                      for p in trainee_order_rules)
    round_rules = defaultdict(set)
    for policy in trainee_order_rules:
        rule = policy['definition']['rule']
        round_rules[rule['session_priority']].add(trainee_place_ordinal(rule))
    if round_rules:
        round_rules[0].add(1)  # A supervisor added during the run can make a previously unranked pair eligible.

    def place_pool(policy):
        rule = policy['definition']['rule']
        return rule['session_priority'] if trainee_place_ordinal(rule) == 1 else trainee_place_source(policy)

    session_priorities = {}
    stage_people = defaultdict(list)
    round_people = defaultdict(set)
    if order_rules:
        for shift in shifts:
            scores = []
            a, b = aware(shift['start']), aware(shift['end'])
            for pid in data['people']:
                if interrupted():
                    timed_out = True
                    break
                if person_active_for_interval(data, pid, a, b) and population_allows(data, shift, pid):
                    rank = allocation_tier(data, shift, pid, rules=order_rules)
                    scores.append(rank)
                    stage_people[rank, shift['id']].append(pid)
                    for policy in trainee_order_rules:
                        rule = policy['definition']['rule']
                        ordinal = trainee_place_ordinal(rule)
                        if ordinal > 1 and allocation_policy_matches(data, policy, shift, pid):
                            round_people[rule['session_priority'], ordinal, shift['id']].add(pid)
            session_priorities[shift['id']] = max(scores, default=0)
            if timed_out:
                break
    ordered_shifts = sorted(shifts, key=lambda s: (s['id'] not in priority_shifts,
        -session_priorities.get(s['id'], 0), s['start'], s['id']))
    stages = sorted({stage for stage, _ in stage_people} | {stage for stage, _, _ in round_people}, reverse=True) or [None]
    overflow_rules = {p['id']: p for p in data['policies'] if p['status'] == 'active' and p['definition']['rule'].get('overflow_maximum', 0)}
    passes = [False, True] if overflow_rules else [False]
    combination_rules, participant_limits = defaultdict(list), defaultdict(list)
    for policy in data['policies']:
        if policy['status'] == 'active' and policy['definition']['rule']['kind'] == STAFFING_COMBINATION_KIND:
            definition = policy['definition']
            combination_rules[policy['department_id']].append((definition['scope'], session_scope(definition['scope']),
                [{'conditions': group} for group in definition['rule']['groups']]))
    for policy in data['_counted_policies']:
        if policy['status'] == 'active' and policy['definition']['rule']['kind'] == 'maximum_participants':
            scope = policy['definition']['scope']
            participant_limits[policy['department_id']].append((scope, session_scope(scope), policy['definition']['rule']))
    def retain_cover_policy(finding, policy, _):
        finding['_scoped_cover_policy'] = policy

    recheck = Recheck(data, on_scoped_cover_gap=retain_cover_policy)
    baseline = recheck.result()
    from .fairness_distribution import greedy_goals, marginal_priority
    data['_distribution_goals'] = greedy_goals(data)
    data['_distribution_cache'] = {}
    data['_distribution_revision'] = 0
    lead_goals = [p for p in data['_distribution_goals'] if p['definition']['rule']['metric'] == 'lead_turns']
    lead_preferences = lead_preference_rules(data)
    historical_lead_goals = least_used_lead_goals(data)
    lead_turns = leadership.lead_turn_pairs(data)
    lead_turn_counts = Counter(pid for _, pid in lead_turns)

    focus_ids = set(data['focus_ids'])
    lead_times = defaultdict(list)

    def index_turn(shift, participant, *, remove=False):
        from .fairness import goal_applies
        if shift['id'] not in focus_ids or inactive(shift):
            return
        pid, a, b = participant['person_id'], aware(participant['start']), aware(participant['end'])
        for policy, _ in historical_lead_goals:
            if goal_applies(data, policy, pid, shift, a, b):
                times, start = lead_times[id(policy), pid], aware(shift['start'])
                if remove:
                    times.remove(start)
                else:
                    insort(times, start)

    def rebuild_lead_times():
        lead_times.clear()
        if not historical_lead_goals:
            return
        for shift in data['shifts']:
            for participant in shift['participants']:
                if (shift['id'], participant['person_id']) in lead_turns:
                    index_turn(shift, participant)

    def recount_lead_turns():
        nonlocal lead_turns
        lead_turns = leadership.lead_turn_pairs(data)
        lead_turn_counts.clear()
        lead_turn_counts.update(pid for _, pid in lead_turns)
        rebuild_lead_times()

    rebuild_lead_times()

    def record_new_lead(shift, participant):
        pid = participant['person_id']
        # Adding a flag can displace credit only inside the shared groups it joins.
        duplicates = {duty['id']: (duty, row) for group in leadership.concurrent_groups(data, shift)
                      for duty, row in leadership.duplicate_lead_turns(group) if row['person_id'] == pid}
        for sid, (duty, row) in duplicates.items():
            if (sid, pid) in lead_turns:
                lead_turns.remove((sid, pid))
                lead_turn_counts[pid] -= 1
                index_turn(duty, row, remove=True)
        if shift['id'] not in duplicates:
            lead_turns.add((shift['id'], pid))
            lead_turn_counts[pid] += 1
            index_turn(shift, participant)

    def lead_order(shift, candidates):
        start = aware(shift['start'])
        priorities, groups = least_used_lead_groups(
            data, shift, candidates, historical_lead_goals, lead_preferences, data['_allocation_strengths'],
            lambda policy, pid: bisect_left(lead_times.get((id(policy), pid), ()), start))
        return priorities, lead_history_costs(groups)

    def lead_rank(shift, pid, priorities, historical_costs):
        turns = lead_turn_counts[pid]
        participant = next((p for p in shift['participants'] if p['person_id'] == pid),
                           {'person_id': pid, 'start': shift['start'], 'end': shift['end']})
        priority = marginal_priority(data, shift, {**participant, 'team_lead': True}, goals=lead_goals)
        lead = priorities[pid] if pid in priorities else lead_priority(data, lead_preferences, shift, pid)
        if pid in historical_costs:
            return (-lead, historical_costs[pid], -priority, 0, pid)
        return (-lead, 0, -priority, turns, pid)

    def needs_leads(shift):
        return any(f['code'] == 'LEAD_GAP' and f['shift_id'] == shift['id'] and 'required' in f['detail']
                   for f in finding_observations(baseline))

    def may_promote(shift, participant):
        fixed = (assignment_fixed(shift, participant) if historical_lead_goals else
                 participant.get('fixed', bool(shift.get('series_id'))))
        return not period.get('base_publication_id') and (can_promote_usual_assignee(data, shift, participant)
            or not fixed and not protects_existing(data, shift, participant))

    def outside_lead_group(shift, lead):
        if not lead or not any(r.get('selection_order') for r in lead['_requirements']):
            return set()
        return leadership.outside_selected_group(recheck.prepared, shift,
            boundary_inputs=recheck.prepared['_trial_boundary_inputs'])

    def lead_edit(shift, p, named):
        updated = {**p, 'team_lead': named}
        if not any(r['participant'] is p for r in added) and not can_promote_usual_assignee(data, shift, p):
            updated.update(id=str(uuid.uuid5(uuid.NAMESPACE_URL,
                data['fingerprint'] + shift['id'] + p['person_id'] + ':lead')), fixed=False)
        return updated

    def record_lead_edit(shift, p, updated):
        pid = p['person_id']
        history[pid] = [(s, updated if prior is p else prior) for s, prior in history[pid]]
        suggestion = next((r for r in added if r['participant'] is p), None)
        if suggestion:
            suggestion['participant'] = updated
            return
        removals.append({'shift_id': shift['id'], 'assignment_id': p['id'], 'person_id': pid,
                         'start': p['start'], 'end': p['end'],
                         'reason': 'Named team lead' if updated['team_lead'] else 'Changed team lead'})
        added.append({'shift_id': shift['id'], 'participant': updated, **duty_labels(data, shift)})

    def disallowed_lead_edits(shift, outside):
        return [(i, p, lead_edit(shift, p, False)) for i, p in enumerate(shift['participants'])
                if p.get('team_lead') and p['person_id'] in outside
                and (any(r['participant'] is p for r in added) or not period.get('base_publication_id')
                     and not keep_assignment(data, shift, p))]

    def name_leads():
        """Name a team lead among people already on a session that lacks one (fewest lead turns first)."""
        nonlocal baseline
        for shift in ordered_shifts:
            lead = leadership.summary(data, shift)
            if shift['locked'] or not lead:
                continue
            outside = outside_lead_group(shift, lead)
            if not outside and not needs_leads(shift):
                continue
            lead_edits = disallowed_lead_edits(shift, outside) if outside else []
            if lead_edits:
                for index, _, updated in lead_edits:
                    shift['participants'][index] = updated
                baseline = recheck.trial([shift], [p['person_id'] for _, p, _ in lead_edits])
                recheck.accept(baseline)
                data['_distribution_revision'] += 1
                for _, p, updated in lead_edits:
                    record_lead_edit(shift, p, updated)
                recount_lead_turns()
            mine = {id(r['participant']) for r in added}
            a, b = aware(shift['start']), aware(shift['end'])
            candidates = {p['person_id']: p for p in shift['participants'] if not p.get('team_lead')
                          and p['person_id'] not in outside
                          and (id(p) in mine or may_promote(shift, p))
                          and (leadership.fills_lead_place(data, shift, p) if historical_lead_goals else
                               lead_qualified(data, p['person_id'], shift, lead, a, b))}
            priorities, costs = lead_order(shift, candidates)
            options = sorted(candidates.values(), key=lambda p: lead_rank(shift, p['person_id'], priorities, costs))
            for p in options:
                if interrupted() or not needs_leads(shift):
                    break
                promoted = lead_edit(shift, p, True)
                index = shift['participants'].index(p)
                shift['participants'][index] = promoted
                result = recheck.trial([shift], [p['person_id']])
                if any(f['severity'] == 'error' and (f['code'] not in COVERAGE_CODES | {'QUOTA_BELOW_MINIMUM'}
                            or f['code'] == 'LEAD_GAP' and 'maximum' in (f.get('detail') or {}))
                       and citation_finding_key(f) not in tolerated for f in finding_observations(result)) \
                        or deficit_score(result) >= deficit_score(baseline):
                    shift['participants'][index] = p
                    continue
                baseline = result
                recheck.accept(result)
                data['_distribution_revision'] += 1
                if historical_lead_goals:
                    record_new_lead(shift, promoted)
                else:
                    recount_lead_turns()
                record_lead_edit(shift, p, promoted)

    name_leads()
    draft_safety = data.get('_draft_type_safety', {})
    for strict_first, overflow_phase, stage, round_place, shift in (
            (strict_first, phase, stage, round_place, shift)
            for strict_first in _sweep_modes(baseline)
            for phase in passes
            for stage in stages
            for round_place in (*sorted(round_rules.get(stage, ())), None)
            for shift in ordered_shifts
            if ((stage, round_place, shift['id']) in round_people if round_place and round_place > 1
                else stage is None or (stage, shift['id']) in stage_people)):
        if interrupted():
            timed_out = True
            break
        if shift["locked"]:
            continue
        definition = (effective_type_definition(data, shift) if draft_safety and draft_type_safety_key(shift) in draft_safety
                      else shift['type_snapshot']['definition'])
        # Who could take this session at all (active, qualified, not away, on leave or restricted) never changes during
        # the run: decide it once per session, not for every person at every seat.
        a, b = aware(shift['start']), aware(shift['end'])
        ordinal = round_place or 1
        first_place_only = round_place is not None
        candidates = (sorted(round_people[stage, ordinal, shift['id']]) if ordinal > 1 else
                      stage_people[stage, shift['id']] if stage is not None else data['people'])
        pool = [pid for pid in candidates if population_allows(data, shift, pid) and person_active_for_interval(data, pid, a, b) and series_candidate_allowed(data, shift, pid)
                and qualified(data, pid, shift, definition, a, b)
                and not rotation_blocks(data, pid, a, b) and not restriction_blocks(data, pid, shift, a, b)
                and not any(overlaps(a, b, aware(r['start']), aware(r['end'])) for r in person_rows(data, 'availability', pid))]
        single_seat_windows = [(a + timedelta(minutes=row['from_minute']),
                                a + timedelta(minutes=row['to_minute']) if row.get('to_minute') is not None else b)
                               for row in definition['requirements'] if row.get('maximum') == 1]
        session_caps = [p for p in single_seat_rules
                        if p['department_id'] == data['types'][shift['assignment_type_id']]['department_id']
                        and (p['definition']['rule'].get('aggregation', 'assignment') == 'assignment'
                             or shift['service_ids'])]
        single_seat = _open_single_seat(recheck.prepared, shift, a, b, single_seat_windows, session_caps)
        # The staffing preferences and participant limits that may apply to this session (a superset is safe: it
        # only splits profiles). A profile that met a limit here stays at it: the session only gains people.
        department = data['types'][shift['assignment_type_id']]['department_id']
        shift_combinations = [(scope, groups) for scope, selector, groups in combination_rules.get(department, ())
                              if any(m for *_, m in scope_segments(recheck.prepared, selector, None, shift, a, b))]
        shift_limits = [(scope, rule) for scope, selector, rule in participant_limits.get(department, ())
                        if shift_combinations and any(m for *_, m in scope_segments(recheck.prepared, selector, None, shift, a, b))]
        profiles, full_profiles = {}, set()
        for _seat in range(100):
            if interrupted():
                timed_out = True
                break
            before_score = deficit_score(baseline)
            open_first_places = (place_tiers and first_place_only and not strict_first
                                 and bool(definition.get('supervision')))
            if not any(before_score) and not open_first_places:
                break
            chosen = None
            best_trial = None
            # Profiles with an unblocked trial at this seat: another candidate with the same profile meets this
            # session's combinations no better, and the order already prefers the earlier one.
            spent_profiles = set()
            quota_need = {}
            a, b = aware(shift['start']), aware(shift['end'])
            zone = data['organisation']['timezone']
            for row in (baseline.get('quota_report') or {}).get('rows', []):
                # A clinic/week-specific shortfall must not trigger trials in an
                # unrelated duty. The final validator still calculates credit.
                if (row['status'] in {'below_minimum', 'below_target'}
                        and (not row['assignment_type_ids'] or shift['assignment_type_id'] in row['assignment_type_ids'])
                        and overlaps(a, b, local_midnight(date.fromisoformat(row['starts_on']), zone),
                                     local_midnight(date.fromisoformat(row['ends_on']), zone))
                        and scope_applies(data, row['scope'], row['person_id'], shift, a, b)
                        and ('count_bucket' not in row or counting_key(row) in bucket_keys(
                            scope_tree(row['scope']), rule_holds(data, row['person_id'], shift, a, b)))):
                    quota_need[row['person_id']] = quota_need.get(row['person_id'], 0) + max(0, -row['difference'])
            coverage_needed = [f for f in coverage_findings(baseline)
                if f['shift_id'] == shift['id'] or shift['id'] in (f.get('detail') or {}).get('affected_shift_ids', [])]
            combination_needed = any(f['code'] == STAFFING_COMBINATION_TARGET and f['shift_id'] == shift['id']
                                     for f in finding_observations(baseline))
            companion_gap = any((f.get('detail') or {}).get('supervisor_shortfalls') for f in coverage_needed)
            if not quota_need and not (coverage_needed or combination_needed) and not open_first_places:
                break
            current_ids = {p["person_id"] for p in shift["participants"]}
            settings = {}
            for pid in pool:
                if interrupted():
                    timed_out = True
                    break
                settings[pid] = allocation_settings(data, shift, pid, history=history[pid])
            if timed_out:
                break
            ranked_loads = Counter()
            if trainee_order_rules and definition.get('supervision'):
                for trainee, supervisor in recorded_trainee_pairs(data, shift):
                    policy = trainee_place_policies(data, shift, trainee, {supervisor}, order_rules).get(ordinal)
                    if policy is not None:
                        ranked_loads[supervisor, place_pool(policy)] += 1
            week = allocation_week(data, shift) if reach_shifts else None
            reach_pairs = set()
            if week is not None and definition.get('supervision'):
                if week not in reach_by_week:
                    reached = set()
                    duties = reach_shifts[week]
                    trainee_place_rows(data, duties, trainee_place_pairs(data, duties), order_rules, reached=reached)
                    reach_by_week[week] = reached
                reached = reach_by_week[week]
                staff_presence = [(p, presence_intervals(p)) for p in shift['participants']]
                for pid in pool:
                    if pid in current_ids:
                        continue
                    intervals = trainee_intervals(data, shift, {
                        'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                        'participation': participation_for(data, pid, shift, a, b),
                    })
                    if not intervals:
                        continue
                    for staff, pres in staff_presence:
                        supervisor = staff['person_id']
                        if supervisor == pid:
                            continue
                        if not all(any(lo <= start and end <= hi for lo, hi in pres)
                                   and qualified_supervisor(data, shift, staff, start, end)
                                   for start, end in intervals):
                            continue
                        policy = trainee_place_policies(data, shift, pid, {supervisor}, order_rules).get(ordinal)
                        if (policy is not None and counts_distinct_trainees(policy)
                                and (prefer_places or trainee_place_placement(policy, options['allocation_order']) == 'tier')
                                and ranked_loads[supervisor, place_pool(policy)] == ordinal - 1
                                and (trainee_place_source(policy), week, pid) not in reached):
                            reach_pairs.add((pid, supervisor))
            new_trainees = {pid for pid, _ in reach_pairs}
            # A candidate books the whole duty and consumes the only seat in every capped window.
            skill_gaps = {(f['detail']['capability_id'], aware(f['start']), aware(f['end']))
                          for f in coverage_needed if single_seat and f['code'] == 'CAPABILITY_GAP'
                          and f['severity'] == 'error' and f['shift_id'] == shift['id']}
            skill_misses = set()
            if skill_gaps:
                skill_misses = {pid for pid in pool if not all(
                    skill in capabilities_for(data, pid, shift, lo, hi) for skill, lo, hi in skill_gaps)}
            ordered = sorted(pool, key=lambda x: (
                x in skill_misses,
                -quota_need.get(x, 0), x not in new_trainees,
                -settings[x][0] - pattern_priority(x, shift), hours[x], x))
            # A session still short of its team lead fills a seat with someone who may lead first.
            lead = leadership.summary(data, shift)
            lead_candidates = set()
            if lead and needs_leads(shift):
                lead_candidates = {pid for pid in ordered if lead_qualified(data, pid, shift, lead, a, b)}
                comparison = {pid: {'person_id': pid, 'start': shift['start'], 'end': shift['end']}
                              for pid in lead_candidates if pid not in current_ids}
                if historical_lead_goals:
                    attendees = [*shift['participants'], *comparison.values()]
                    comparison.update({p['person_id']: p for p in shift['participants']
                                       if (p.get('team_lead') or may_promote(shift, p))
                                       and leadership.fills_lead_place(data, shift, p)})
                    blockers = leadership.lead_candidate_blockers(recheck.prepared,
                        {**shift, 'participants': attendees}, comparison,
                        boundary_inputs=recheck.prepared['_trial_boundary_inputs'])
                    # Each addition is tried with the people already on the duty.
                    comparison = {pid: comparison[pid] for pid, higher in blockers.items()
                                  if not current_ids.intersection(higher)}
                    lead_candidates.intersection_update(comparison)
                priorities, costs = lead_order(shift, comparison)
                ordered.sort(key=lambda pid: (0, pid in skill_misses, lead_rank(shift, pid, priorities, costs))
                             if pid in lead_candidates else (1,))
            overtime_priorities = {}
            if data['_distribution_goals']:
                for pid in ordered:
                    if settings[pid][1]:
                        overtime_priorities[pid] = marginal_priority(data, shift, {
                            'person_id': pid, 'start': shift['start'], 'end': shift['end'], 'overtime': True}, history[pid])
            extra_cover = definition.get('extra_cover', False)
            lead_first_overtime = single_seat and extra_cover and bool(lead_candidates)
            overtime_order = sorted(ordered, key=lambda pid: (
                lead_first_overtime and pid not in lead_candidates, pid in skill_misses,
                -settings[pid][2] - overtime_priorities.get(pid, 0)))
            candidates = ([] if extra_cover
                          else [(pid, False) for pid in ordered]) + [(pid, True) for pid in overtime_order if settings[pid][1]]
            for pid, overtime in candidates:
                if pid in current_ids:
                    continue
                profile = None
                if combination_needed:
                    if pid not in profiles:
                        profiles[pid] = combination_profile(recheck.prepared, shift_combinations, shift_limits,
                                                            shift, pid, a, b)
                    profile = profiles[pid]
                    # Once a trial improves, only a candidate who could meet this session's combinations differently
                    # can beat it; the first improving trial wins everything else, as without combinations.
                    if chosen and (profile is None or profile in spent_profiles):
                        continue
                # A resident/intern shortfall cannot be filled by another rank.
                # Reuse the exact scoped-cover selector; retain broader trials
                # for other cover kinds and for matching personal quotas.
                fills_cover = pid in quota_need or any(can_fill_cover(f, shift, pid) for f in coverage_needed)
                # A trial made for the combinations alone would repeat one already made with this profile: try the
                # candidate only as without combinations (cover, quotas or an open first place).
                fills_demand = fills_cover or (profile is not None and profile not in spent_profiles
                                               and profile not in full_profiles)
                if not fills_demand and not open_first_places:
                    continue
                if interrupted():
                    timed_out = True
                    break
                a, b = aware(shift['start']), aware(shift['end'])
                displaced = [(s, p) for s, p in history[pid] if overlaps(a, b, aware(p['start']), aware(p['end']))]
                if displaced and (period.get('base_publication_id')
                        or any(s['locked'] or s['id'] not in focus & selected or keep_assignment(data, s, p) for s, p in displaced)):
                    continue
                supervision = definition.get("supervision")
                participation = participation_for(data, pid, shift, a, b)
                participant = {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, data["fingerprint"] + shift["id"] + pid)),
                               "person_id": pid, "shift_id": shift["id"], "start": shift["start"], "end": shift["end"],
                               "participation": participation, "overtime": overtime, "revision": 1}
                lead = leadership.summary(data, shift)
                pairings = [None]
                open_pairs = set()
                tier_pairs = set()
                intervals = trainee_intervals(data, shift, participant)
                attached = attached_to(data, pid, shift, a, b) if intervals else {}
                order_trainee = intervals and any(
                    allocation_policy_matches(data, p, shift, pid) for p in trainee_order_rules)
                needs_pair = intervals and (companion_gap or supervision.get('require_pairing') or attached or any(
                        p['status'] == 'active' and (p['definition']['rule']['kind'] in {'supervision_limit', 'spread_evenly'} or
                            p['definition']['rule']['kind'] == 'max_duties' and p['definition']['rule'].get('group_by') == 'supervisor' or
                            p['definition']['rule']['kind'] == 'allocation_preference' and (p['definition']['rule'].get('balance_by') == 'supervisor'
                                or has_supervisor_preference(p['definition']['rule'])))
                        for p in data['policies']))
                if needs_pair or order_trainee:
                    from .validation import can_supervise_rank
                    pairings = sorted(p['person_id'] for p in shift['participants'] if all(
                        qualified_supervisor(data, shift, p, lo, hi)
                        and can_supervise_rank(data, shift, p['person_id'], pid, lo, hi) for lo, hi in intervals))
                    level = any(session_spread_policies(
                        data['policies'],
                        lambda policy, member, duty, lo, hi: policy_applies(data, policy, member, duty, lo, hi),
                        pid, shift, lo, hi)
                        for lo, hi in intervals)
                    loads = [p.get('supervisor_person_id') for p in shift['participants']]
                    balanced = levelled_order(pairings, loads) if level else list(pairings)
                    ordered_pairs = {s: policy for s in pairings if order_trainee
                        and (policy := trainee_place_policies(data, shift, pid, {s}, order_rules).get(ordinal)) is not None
                        and (ordinal == 1 or stage == policy['definition']['rule']['session_priority'])
                        and (prefer_places or trainee_place_placement(policy, options['allocation_order']) == 'tier')}
                    # Adding this pair must cross the ordinal threshold for its pool.
                    open_pairs = {s for s, policy in ordered_pairs.items()
                                  if ranked_loads[s, place_pool(policy)] == ordinal - 1
                                  and (not counts_distinct_trainees(policy) or (pid, s) in reach_pairs)}
                    tier_pairs = {s for s in open_pairs
                                  if trainee_place_placement(ordered_pairs[s], options['allocation_order']) == 'tier'}
                    pairings.sort(key=lambda supervisor_id: (attached.get(supervisor_id) != 'required',
                        (pid, supervisor_id) not in reach_pairs,
                        (0 if supervisor_id in open_pairs else 2) if supervisor_id in ordered_pairs else 1,
                        supervisor_id not in attached,
                        balanced.index(supervisor_id) if level else 0,
                        -allocation_settings(data, shift, pid, supervisor_id, history=history[pid],
                                             candidate_overtime=overtime)[0], supervisor_id))
                    if first_place_only:
                        pairings = [s for s in pairings if s not in ordered_pairs
                                    or ranked_loads[s, place_pool(ordered_pairs[s])] < ordinal
                                    or attached.get(s) == 'required']
                    elif not needs_pair:
                        pairings.append(None)
                if not fills_demand:
                    required = {s for s, strength in attached.items() if strength == 'required' and s in current_ids}
                    pairings = [s for s in pairings if s in tier_pairs and not displaced and (not required or s in required)]
                    if not pairings:
                        continue
                for other, prior in displaced:
                    other['participants'].remove(prior)
                if own_duty_blocked(recheck.prepared, shift, participant, [s for s, _ in history[pid]], own_errors):
                    pairings = []  # the whole-rota check below would refuse every pairing
                shift['participants'].append(participant)
                outside = outside_lead_group(shift, lead)
                lead_edits = disallowed_lead_edits(shift, outside) if outside else []
                if (lead and pid not in outside and (lead_edits or needs_leads(shift))
                        and lead_qualified(data, pid, shift, lead, a, b)):
                    participant['team_lead'] = True
                if overtime and not allocation_overtime_allowed(data, shift, pid, participant=participant):
                    # A lead-only offer can fill an optional lead place, never an ordinary one.
                    if (lead and pid not in outside and lead_qualified(data, pid, shift, lead, a, b)
                            and allocation_overtime_allowed(data, shift, pid, participant={**participant, 'team_lead': True})):
                        participant['team_lead'] = True
                    else:
                        pairings = []
                for index, _, updated in lead_edits:
                    shift['participants'][index] = updated
                unblocked, full = False, bool(pairings)
                for supervisor_id in pairings:
                    if interrupted():
                        timed_out = True
                        break
                    if supervisor_id:
                        participant['supervisor_person_id'] = supervisor_id
                    else:
                        participant.pop('supervisor_person_id', None)
                    result = recheck.trial([shift, *(other for other, _ in displaced)],
                                           [pid, *(p['person_id'] for _, p, _ in lead_edits)])
                    # A consultant joining a session whose attached trainee is paired elsewhere is re-paired below.
                    blockers = [f for f in finding_observations(result) if f['severity'] == 'error'
                                and (f['code'] not in COVERAGE_CODES | {'QUOTA_BELOW_MINIMUM', 'ATTACHMENT_PAIRING'}
                                    or f['code'] == 'LEAD_GAP' and 'maximum' in (f.get('detail') or {}))
                                and citation_finding_key(f) not in tolerated]
                    blockers.extend(introduced_supervision_gaps(baseline, result))
                    overflow = introduced_overflow(baseline, result)
                    if overflow and (not overflow_phase or any(
                            not set(overflow_rules[f['rule_id']]['definition']['rule']['overflow_category_ids']).intersection(
                                categories_for(data, pid, aware(f['start']), aware(f['end']))) for f in overflow)):
                        blockers.extend(overflow)
                    unblocked = unblocked or not blockers
                    full = full and bool(blockers) and all(
                        f['code'] in OVER_MAXIMUM and f['shift_id'] == shift['id'] for f in blockers)
                    score = deficit_score(result)
                    improves_place = open_first_places and supervisor_id in tier_pairs and not displaced
                    if not blockers and (stage_progress(before_score, score, strict_first)
                            or improves_place and all(new <= old for new, old in zip(score, before_score))):
                        if combination_needed:
                            # Missing places only break ties between trials that already improve a fill stage.
                            missing = sum(f['detail']['next_combination_missing'] for f in finding_observations(result)
                                          if f['code'] == STAFFING_COMBINATION_TARGET and f['shift_id'] == shift['id'])
                            trial_key = score, missing
                            if best_trial is not None and trial_key >= best_trial:
                                continue
                            best_trial = trial_key
                        chosen = (pid, participant.copy(), result, displaced, lead_edits)
                        break
                shift['participants'].pop()
                for index, p, _ in lead_edits:
                    shift['participants'][index] = p
                for other, prior in displaced:
                    other['participants'].append(prior)
                if profile is not None and unblocked:
                    spent_profiles.add(profile)
                elif profile is not None and full:
                    full_profiles.add(profile)
                # Nothing beats a trial that meets this session's first combination.
                if chosen and (not combination_needed or combination_met(chosen[2], shift['id'])):
                    break
            if chosen is None:
                break
            # The accepted result already validates this exact candidate. Reuse
            # it until the next addition; rejected trials leave it unchanged.
            pid, participant, baseline, displaced, lead_edits = chosen
            recheck.accept(baseline)
            data['_distribution_revision'] += 1
            for index, p, updated in lead_edits:
                shift['participants'][index] = updated
                record_lead_edit(shift, p, updated)
            for other, prior in displaced:
                other['participants'].remove(prior)
                supervision_bookings[pid].remove((other['id'], aware(prior['start']), aware(prior['end'])))
                history[pid].remove((other, prior))
                hours[pid] -= duration_hours(aware(prior['start']), aware(prior['end']))
                suggestion = next((r for r in added if r['participant']['id'] == prior['id']), None)
                if suggestion:
                    added.remove(suggestion)
                else:
                    removals.append({'shift_id': other['id'], 'assignment_id': prior['id'],
                        'person_id': pid, 'start': prior['start'], 'end': prior['end'],
                        'reason': 'Moved to reduce uncovered duties'})
            shift["participants"].append(participant)
            supervision_bookings[pid].append((shift['id'], aware(participant['start']), aware(participant['end'])))
            if week is not None:
                reach_by_week.pop(week, None)
                for other, _ in displaced:
                    reach_by_week.pop(allocation_week(data, other), None)
            single_seat = False
            history[pid].append((shift, participant))
            if lead_edits:
                recount_lead_turns()
            elif historical_lead_goals and participant.get('team_lead'):
                record_new_lead(shift, participant)
            own_errors.pop(pid, None)
            added.append({"shift_id": shift["id"], "participant": participant, **duty_labels(data, shift)})
            hours[pid] += duration_hours(aware(participant["start"]), aware(participant["end"]))
        if timed_out:
            break
    if not timed_out:
        name_leads()
        pair_attached(data, shifts, added, removals, period)
    for cache in ('_scope_interval_cache', '_policy_applies_cache', '_policy_applies_people', '_allocation_match_cache', '_person_rows', '_person_dates_cache', '_line_index_cache', '_bucket_keys_cache', '_workload_matches_cache', '_quota_cache', '_counted_policies', '_workload_normalization_cache', '_cover_trigger_cache'):
        data.pop(cache, None)
    if hasattr(data, '_fair_share_measurement_cache'):
        del data._fair_share_measurement_cache
    validation = evaluate(data)
    unexpected = [f for f in finding_observations(validation) if f['severity'] == 'error'
        and f['code'] not in COVERAGE_CODES | {'QUOTA_BELOW_MINIMUM', 'ATTACHMENT_PAIRING'}
        and citation_finding_key(f) not in tolerated]
    unexpected.extend(introduced_supervision_gaps(initial, validation))
    if unexpected:
        return {'status': 'translation_error', 'algorithm_version': ALGORITHM_VERSION,
                'input_fingerprint': snapshot['fingerprint'], 'additions': [], 'removals': [],
                'validation': validation, 'issues': unexpected,
                'message': 'The proposal introduced a new conflict; no changes can be applied.'}
    by_id = {s['id']: s for s in shifts}
    for removal in removals:
        source = by_id[removal['shift_id']]
        removal.update(duty_labels(data, source))
    from .wish_reasons import declined_wishes
    summary = replacement_summary(data, removals)
    if any(s['type_snapshot']['definition'].get('extra_cover', False) for s in shifts if s['id'] in focus):
        from .solver_summary import summarise
        summary.update(summarise(data, validation, [], focus & selected, trial_limit=0))
    return {"status": "unknown_time_limit" if timed_out else "candidate_feasible" if validation["valid"] else "candidate_with_gaps",
            "algorithm_version": ALGORITHM_VERSION, "input_fingerprint": snapshot["fingerprint"],
            **({'_try_transition_protection': True} if protected_pairs and not protect_transitions else {}),
            **({'_protected_transition_pairs': protected_pairs} if protected_pairs and protect_transitions else {}),
            "additions": added, "removals": removals, "validation": validation,
            "issues": [f for f in validation['findings'] if f['severity'] == 'error'
                       and f['code'] not in COVERAGE_CODES | {'QUOTA_BELOW_MINIMUM'}],
            "summary": summary,
            "declined_wishes": declined_wishes(data, validation, preferences_applied=False),
            "unmet_requirements": unmet_requirements(validation),
            "message": "Draft candidate only. No optimality or infeasibility proof; acceptance requires current-input validation and ordinary review/publication."}

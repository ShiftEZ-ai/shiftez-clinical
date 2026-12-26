"""Recurring supervision continuity across continuing multi-month rotations.

A trainee in scope can be required or targeted to be paired with the same eligible
supervisor (or any eligible supervisor when ``same_supervisor`` is False) at least
``minimum_pairings`` times in every ``period_days`` window across their continuing
rotation span. Adjacent or overlapping available rotation records of the same
rotation type (or service when no rotation type is recorded) chain into one
continuing rotation span.
"""
from collections import defaultdict
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from ortools.sat.python import cp_model

from .conditions import conditions_match, counting_views, safety_scope_inputs
from .recurrence import inactive
from .solver_provenance import policy_name
from .time import aware, local_midnight


def _parse_date(value):
    if value is None:
        return None
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _rota_bounds(data, shifts, focus):
    """Local [start, end) date bounds of the evaluated rota."""
    workspace = data.get('workspace') or {}
    if workspace.get('starts_on') and workspace.get('ends_on'):
        return _parse_date(workspace['starts_on']), _parse_date(workspace['ends_on'])
    zone = ZoneInfo(data['organisation']['timezone'])
    focused = [s for s in shifts if s['id'] in focus and not inactive(s)]
    if not focused:
        return None, None
    first = min(aware(s['start']).astimezone(zone).date() for s in focused)
    last = max((aware(s['end']) - timedelta(microseconds=1)).astimezone(zone).date() for s in focused) + timedelta(days=1)
    return first, last


def _rotation_chain_key(row):
    """Identify rotations belonging to the same continuing rotation track."""
    if row.get('rotation_type_id'):
        return ('rotation_type', row['rotation_type_id'])
    if row.get('programme_id'):
        return ('programme', row['programme_id'])
    if row.get('service_id'):
        return ('service', row['service_id'])
    return ('default',)


def continuing_rotation_spans(data, pid, *, chain_rotations=True, fallback_span=None):
    """Return sorted ``(starts_on, ends_on)`` date spans for one person's continuing rotations.

    Only ``department_available`` rotations are considered. When ``chain_rotations`` is True,
    contiguous or overlapping rows sharing the same rotation type/programme/service are merged
    into a single continuing span.
    """
    from .validation import person_rows

    rows = [
        r for r in person_rows(data, 'rotations', pid)
        if r.get('department_available', True) and r.get('starts_on') and r.get('ends_on')
    ]
    if not rows:
        return [fallback_span] if fallback_span is not None else []
    if not chain_rotations:
        spans = []
        for r in rows:
            start, end = _parse_date(r['starts_on']), _parse_date(r['ends_on'])
            if start < end:
                spans.append((start, end))
        return sorted(set(spans))

    grouped = defaultdict(list)
    for r in rows:
        start, end = _parse_date(r['starts_on']), _parse_date(r['ends_on'])
        if start < end:
            grouped[_rotation_chain_key(r)].append((start, end))

    merged = []
    for spans in grouped.values():
        spans.sort()
        cur_start, cur_end = spans[0]
        for start, end in spans[1:]:
            if start <= cur_end:
                cur_end = max(cur_end, end)
            else:
                merged.append((cur_start, cur_end))
                cur_start, cur_end = start, end
        merged.append((cur_start, cur_end))
    return sorted(set(merged))


def continuity_windows(span_start, span_end, period_days):
    """Partition ``[span_start, span_end)`` into recurring ``period_days`` windows.

    A trailing remainder shorter than ``period_days`` is absorbed into the final full
    window so e.g. a 3-month (90-day) continuing rotation with ``period_days=28`` has
    exactly 3 recurring windows (1 per ~4 weeks), not an extra 6-day 4th window.
    """
    total_days = (span_end - span_start).days
    if total_days <= 0 or period_days <= 0:
        return []
    count = total_days // period_days
    if count <= 1:
        return [(span_start, span_end)]
    windows = []
    for idx in range(count):
        w_start = span_start + timedelta(days=idx * period_days)
        w_end = span_end if idx == count - 1 else span_start + timedelta(days=(idx + 1) * period_days)
        windows.append((w_start, w_end))
    return windows


def _policy_overlaps_span(policy, span_start, span_end):
    p_start = _parse_date(policy.get('starts_on'))
    p_end = _parse_date(policy.get('ends_on'))
    if p_start is not None and span_end <= p_start:
        return False
    if p_end is not None and span_start >= p_end:
        return False
    return True


def _effective_span_clip(policy, span_start, span_end):
    p_start = _parse_date(policy.get('starts_on'))
    p_end = _parse_date(policy.get('ends_on'))
    lo = max(span_start, p_start) if p_start is not None else span_start
    hi = min(span_end, p_end) if p_end is not None else span_end
    return (lo, hi) if lo < hi else None


def checked_continuity_spans(data, policy, pid, rota_start, rota_end):
    """Yield ``(span_start, span_end, completed_windows)`` checked for ``pid`` against this rota."""
    rule = policy['definition']['rule']
    period_days = int(rule.get('period_days', 28))
    chain = bool(rule.get('chain_rotations', True))
    spans = continuing_rotation_spans(data, pid, chain_rotations=chain, fallback_span=(rota_start, rota_end))
    for span_start, span_end in spans:
        if not (span_start < rota_end and rota_start < span_end):
            continue
        if not _policy_overlaps_span(policy, span_start, span_end):
            continue
        clipped = _effective_span_clip(policy, span_start, span_end)
        if clipped is None:
            continue
        c_start, c_end = clipped
        windows = continuity_windows(c_start, c_end, period_days)
        # Only enforce windows whose deadline has been reached by the end of the evaluated rota.
        completed = [w for w in windows if w[1] <= rota_end]
        if not completed:
            continue
        if not any(w[0] < rota_end and rota_start < w[1] for w in completed):
            continue
        yield c_start, c_end, completed


def _continuity_subjects(data, policy, rota_start, rota_end, zone):
    """Department members who match the rule's person scope during the checked rota."""
    from .validation import department_memberships, named_people, person_in_scope

    department = policy.get('department_id') or (data.get('workspace') or {}).get('department_id')
    named = named_people(policy['definition']['scope'])
    lo, hi = local_midnight(rota_start, zone), local_midnight(rota_end, zone)
    members = sorted({
        r['person_id'] for r in data.get('memberships', [])
        if (department is None or r['department_id'] == department)
        and (named is None or r['person_id'] in named)
    })
    subjects = []
    for pid in members:
        if department is not None and not department_memberships(data, pid, department, lo, hi):
            continue
        if person_in_scope(data, policy['definition']['scope'], pid, lo, hi):
            subjects.append(pid)
            continue
        # Check sub-spans if a person's rank/rotation/tag changes mid-rota.
        spans = continuing_rotation_spans(data, pid, chain_rotations=bool(
            policy['definition']['rule'].get('chain_rotations', True)), fallback_span=(rota_start, rota_end))
        for s_start, s_end in spans:
            s_lo = max(lo, local_midnight(s_start, zone))
            s_hi = min(hi, local_midnight(s_end, zone))
            if s_lo < s_hi and person_in_scope(data, policy['definition']['scope'], pid, s_lo, s_hi):
                subjects.append(pid)
                break
    return subjects


def _window_index(day, windows):
    for idx, (w_start, w_end) in enumerate(windows):
        if w_start <= day < w_end:
            return idx
    return None


def _supervisor_matches(data, rule, sup_id, shift, a, b):
    conds = rule.get('supervisor_conditions')
    if not conds:
        return True
    return conditions_match(safety_scope_inputs(data, rule), conds, sup_id, shift, a, b)


def _trainee_ranks(data, policy):
    """A mandatory rule counts the pairings of today's trainees, as a new draft does. A safety kind keeps either list."""
    if policy['definition']['severity'] != 'mandatory' or '_duty_categories' not in data:
        return data
    return {**data, 'categories': data['_duty_categories'], '_categories_cache': {}}


def evaluate_supervision_continuity(data, shifts, focus, policies, add, check):
    """Evaluate active ``supervision_continuity`` rules across continuing rotation windows."""
    from .validation import effective_type_definition, policy_applies, qualified_supervisor, trainee_intervals

    continuity_policies = [
        p for p in policies
        if p.get('status', 'active') == 'active'
        and p['definition']['rule']['kind'] == 'supervision_continuity'
    ]
    if not continuity_policies:
        return
    rota_start, rota_end = _rota_bounds(data, shifts, focus)
    if rota_start is None:
        return
    zone = data['organisation']['timezone']
    local_tz = ZoneInfo(zone)
    active_shifts = [s for s in shifts if not inactive(s)]

    for policy in continuity_policies:
        check()
        rule = policy['definition']['rule']
        minimum = int(rule.get('minimum_pairings', 1))
        period_days = int(rule.get('period_days', 28))
        same_supervisor = bool(rule.get('same_supervisor', True))
        mandatory = policy['definition']['severity'] == 'mandatory'
        subjects = _continuity_subjects(data, policy, rota_start, rota_end, zone)
        ranks = _trainee_ranks(data, policy)

        for pid in subjects:
            check()
            for span_start, span_end, windows in checked_continuity_spans(data, policy, pid, rota_start, rota_end):
                # Track per-window pairing counts per eligible supervisor.
                counts = [defaultdict(int) for _ in windows]
                for shift in active_shifts:
                    a, b = aware(shift['start']), aware(shift['end'])
                    day = a.astimezone(local_tz).date()
                    w_idx = _window_index(day, windows)
                    if w_idx is None:
                        continue
                    participant = next((p for p in shift['participants'] if p['person_id'] == pid), None)
                    if participant is None:
                        continue
                    sup_id = participant.get('supervisor_person_id')
                    if not sup_id or sup_id == pid:
                        continue
                    if not policy_applies(data, policy, pid, shift, a, b):
                        continue
                    definition = effective_type_definition(data, shift)
                    if not definition.get('supervision'):
                        continue
                    intervals = trainee_intervals(ranks, shift, participant)
                    if not intervals:
                        continue
                    sup_participant = next((p for p in shift['participants'] if p['person_id'] == sup_id), None)
                    if sup_participant is None:
                        continue
                    if not all(
                        qualified_supervisor(data, shift, sup_participant, lo, hi, definition=definition)
                        and _supervisor_matches(data, rule, sup_id, shift, lo, hi)
                        for lo, hi in intervals
                    ):
                        continue
                    counts[w_idx][sup_id] += 1

                if same_supervisor:
                    all_supervisors = sorted({sup_id for bucket in counts for sup_id in bucket})
                    satisfied = any(
                        all(counts[idx].get(sup_id, 0) >= minimum for idx in range(len(windows)))
                        for sup_id in all_supervisors
                    )
                    best_supervisor = max(
                        all_supervisors,
                        key=lambda sup_id: (
                            sum(counts[idx].get(sup_id, 0) >= minimum for idx in range(len(windows))),
                            sum(counts[idx].get(sup_id, 0) for idx in range(len(windows))),
                            sup_id,
                        ),
                    ) if all_supervisors else None
                    missing_windows = [
                        idx for idx in range(len(windows))
                        if (counts[idx].get(best_supervisor, 0) if best_supervisor else 0) < minimum
                    ]
                else:
                    missing_windows = [
                        idx for idx in range(len(windows))
                        if sum(counts[idx].values()) < minimum
                    ]
                    satisfied = not missing_windows
                    best_supervisor = None

                if not satisfied:
                    window_details = [
                        {
                            'starts_on': w_start.isoformat(),
                            'ends_on': w_end.isoformat(),
                            'pairings': dict(sorted(counts[idx].items())),
                            'total': sum(counts[idx].values()),
                        }
                        for idx, (w_start, w_end) in enumerate(windows)
                    ]
                    msg = (
                        f'Trainee needs at least {minimum} pairing'
                        f'{"s" if minimum != 1 else ""} with the same eligible supervisor '
                        f'every {period_days} days across the continuing rotation'
                        if same_supervisor else
                        f'Trainee needs at least {minimum} eligible supervision pairing'
                        f'{"s" if minimum != 1 else ""} every {period_days} days across the continuing rotation'
                    )
                    add(
                        'SUPERVISION_CONTINUITY',
                        msg,
                        person=pid,
                        a=local_midnight(span_start, zone),
                        b=local_midnight(span_end, zone),
                        severity='error' if mandatory else 'warning',
                        rule=policy,
                        extra={
                            'minimum_pairings': minimum,
                            'period_days': period_days,
                            'same_supervisor': same_supervisor,
                            'span_start': span_start.isoformat(),
                            'span_end': span_end.isoformat(),
                            'windows': window_details,
                            'missing_windows': len(missing_windows),
                            **({'best_supervisor_id': best_supervisor} if best_supervisor else {}),
                        },
                    )


def add_supervision_continuity_constraints(
    model, data, shifts, choices, participants, pairings, focus, editable, penalise,
    strict_constraints, diagnostic_domains, variable_minima, feasibility_only, check,
):
    """Compile mandatory and advisory ``supervision_continuity`` rules into CP-SAT."""
    from .validation import effective_type_definition, policy_applies, qualified_supervisor, trainee_intervals

    raw_policies = [
        p for p in data['policies']
        if p.get('status', 'active') == 'active'
        and p['definition']['rule']['kind'] == 'supervision_continuity'
        and (p['definition']['severity'] == 'mandatory' or not feasibility_only)
    ]
    if not raw_policies:
        return
    policies = counting_views(data, raw_policies)
    rota_start, rota_end = _rota_bounds(data, shifts, focus)
    if rota_start is None:
        return
    zone = data['organisation']['timezone']
    local_tz = ZoneInfo(zone)
    active_shifts = [s for s in shifts if not inactive(s)]

    # Index candidate pairing variables by (shift_id, trainee_id) -> {supervisor_id: var}
    pairs_by_shift_trainee = defaultdict(dict)
    for (sid, tid, sup_id), pair_var in pairings.items():
        pairs_by_shift_trainee[sid, tid][sup_id] = pair_var

    for policy in policies:
        check()
        rule = policy['definition']['rule']
        minimum = int(rule.get('minimum_pairings', 1))
        same_supervisor = bool(rule.get('same_supervisor', True))
        mandatory = policy['definition']['severity'] == 'mandatory'
        subjects = _continuity_subjects(data, policy, rota_start, rota_end, zone)
        ranks = _trainee_ranks(data, policy)

        for pid in subjects:
            check()
            for span_start, span_end, windows in checked_continuity_spans(data, policy, pid, rota_start, rota_end):
                # Map (sup_id, w_idx) -> list of pairing expressions (bool vars or constant 1s).
                window_terms = defaultdict(list)
                candidate_supervisors = set()
                touched_sessions = set()

                for shift in active_shifts:
                    sid = shift['id']
                    a, b = aware(shift['start']), aware(shift['end'])
                    day = a.astimezone(local_tz).date()
                    w_idx = _window_index(day, windows)
                    if w_idx is None:
                        continue
                    if not policy_applies(data, policy, pid, shift, a, b):
                        continue
                    definition = effective_type_definition(data, shift)
                    if not definition.get('supervision'):
                        continue
                    if sid in editable:
                        participant = participants.get((sid, pid))
                        if participant is None:
                            continue
                        intervals = trainee_intervals(ranks, shift, participant)
                        if not intervals:
                            continue
                        if (sid, pid) in pairs_by_shift_trainee:
                            for sup_id, pair_var in sorted(pairs_by_shift_trainee[sid, pid].items()):
                                if sup_id == pid:
                                    continue
                                sup_part = participants.get((sid, sup_id))
                                if sup_part is None:
                                    continue
                                if not all(
                                    qualified_supervisor(data, shift, sup_part, lo, hi, definition=definition)
                                    and _supervisor_matches(data, rule, sup_id, shift, lo, hi)
                                    for lo, hi in intervals
                                ):
                                    continue
                                window_terms[sup_id, w_idx].append(pair_var)
                                candidate_supervisors.add(sup_id)
                                touched_sessions.add(sid)
                        else:
                            sup_id = participant.get('supervisor_person_id')
                            sup_part = participants.get((sid, sup_id)) if sup_id else None
                            if sup_id and sup_id != pid and sup_part is not None and all(
                                qualified_supervisor(data, shift, sup_part, lo, hi, definition=definition)
                                and _supervisor_matches(data, rule, sup_id, shift, lo, hi)
                                for lo, hi in intervals
                            ):
                                window_terms[sup_id, w_idx].append(choices[sid, pid])
                                candidate_supervisors.add(sup_id)
                                touched_sessions.add(sid)
                    else:
                        participant = next((p for p in shift['participants'] if p['person_id'] == pid), None)
                        if participant is None:
                            continue
                        sup_id = participant.get('supervisor_person_id')
                        if not sup_id or sup_id == pid:
                            continue
                        intervals = trainee_intervals(ranks, shift, participant)
                        if not intervals:
                            continue
                        sup_part = next((p for p in shift['participants'] if p['person_id'] == sup_id), None)
                        if sup_part is None:
                            continue
                        if all(
                            qualified_supervisor(data, shift, sup_part, lo, hi, definition=definition)
                            and _supervisor_matches(data, rule, sup_id, shift, lo, hi)
                            for lo, hi in intervals
                        ):
                            window_terms[sup_id, w_idx].append(1)
                            candidate_supervisors.add(sup_id)
                            touched_sessions.add(sid)

                start_dt = local_midnight(span_start, zone)
                end_dt = local_midnight(span_end, zone)
                name = policy_name(
                    policy, data=data, person_ids=[pid], session_ids=sorted(touched_sessions),
                    start=start_dt, end=end_dt,
                )

                if same_supervisor:
                    anchors = []
                    for sup_id in sorted(candidate_supervisors):
                        met_windows = []
                        possible = True
                        for w_idx in range(len(windows)):
                            terms = window_terms.get((sup_id, w_idx), [])
                            if len(terms) < minimum:
                                possible = False
                                break
                            if all(isinstance(t, int) for t in terms):
                                if sum(terms) < minimum:
                                    possible = False
                                    break
                                continue
                            expr = cp_model.LinearExpr.sum(terms)
                            met = model.new_bool_var('continuity_window_met')
                            model.add(expr >= minimum).only_enforce_if(met)
                            model.add(expr < minimum).only_enforce_if(met.Not())
                            met_windows.append(met)
                        if not possible:
                            continue
                        if not met_windows:
                            anchors.append(1)
                        elif len(met_windows) == 1:
                            anchors.append(met_windows[0])
                        else:
                            anchor = model.new_bool_var('continuity_supervisor_anchor')
                            model.add_min_equality(anchor, met_windows)
                            anchors.append(anchor)

                    already_met = any(isinstance(a, int) and a == 1 for a in anchors)
                    if mandatory:
                        if already_met:
                            continue
                        if variable_minima:
                            deficit = model.new_bool_var('continuity_deficit')
                            diagnostic_domains[deficit.index] = 1
                            constraint = model.add(cp_model.LinearExpr.sum(anchors) + deficit >= 1).with_name(name)
                            strict_constraints.add(constraint.index)
                            penalise(deficit, policy, subject=pid)
                        else:
                            constraint = model.add(cp_model.LinearExpr.sum(anchors) >= 1).with_name(name)
                            strict_constraints.add(constraint.index)
                    else:
                        if already_met:
                            continue
                        breach = model.new_bool_var('advisory_continuity_breach')
                        if not anchors:
                            model.add(breach == 1)
                        elif len(anchors) == 1:
                            model.add(breach == 1 - anchors[0])
                        else:
                            satisfied = model.new_bool_var('advisory_continuity_satisfied')
                            model.add_max_equality(satisfied, anchors)
                            model.add(breach == 1 - satisfied)
                        penalise(breach, policy, subject=pid)
                else:
                    met_windows = []
                    impossible = False
                    for w_idx in range(len(windows)):
                        terms = [t for sup_id in sorted(candidate_supervisors) for t in window_terms.get((sup_id, w_idx), [])]
                        if all(isinstance(t, int) for t in terms):
                            if sum(terms) >= minimum:
                                continue
                            if mandatory:
                                if variable_minima:
                                    deficit = model.new_int_var(0, minimum, 'continuity_window_deficit')
                                    diagnostic_domains[deficit.index] = minimum
                                    constraint = model.add(sum(terms) + deficit >= minimum).with_name(name)
                                    strict_constraints.add(constraint.index)
                                    penalise(deficit, policy, subject=pid)
                                else:
                                    constraint = model.add(cp_model.LinearExpr.sum([]) + sum(terms) >= minimum).with_name(name)
                                    strict_constraints.add(constraint.index)
                            else:
                                impossible = True
                            continue
                        expr = cp_model.LinearExpr.sum(terms)
                        if mandatory:
                            if variable_minima:
                                deficit = model.new_int_var(0, minimum, 'continuity_window_deficit')
                                diagnostic_domains[deficit.index] = minimum
                                constraint = model.add(expr + deficit >= minimum).with_name(name)
                                strict_constraints.add(constraint.index)
                                penalise(deficit, policy, subject=pid)
                            else:
                                constraint = model.add(expr >= minimum).with_name(name)
                                strict_constraints.add(constraint.index)
                        else:
                            met = model.new_bool_var('continuity_any_window_met')
                            model.add(expr >= minimum).only_enforce_if(met)
                            model.add(expr < minimum).only_enforce_if(met.Not())
                            met_windows.append(met)
                    if not mandatory:
                        if impossible:
                            breach = model.new_bool_var('advisory_continuity_breach')
                            model.add(breach == 1)
                            penalise(breach, policy, subject=pid)
                        elif met_windows:
                            breach = model.new_bool_var('advisory_continuity_breach')
                            if len(met_windows) == 1:
                                model.add(breach == 1 - met_windows[0])
                            else:
                                satisfied = model.new_bool_var('advisory_continuity_satisfied')
                                model.add_min_equality(satisfied, met_windows)
                                model.add(breach == 1 - satisfied)
                            penalise(breach, policy, subject=pid)

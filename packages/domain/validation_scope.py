"""Conservative dependency closure; rule applicability stays in the canonical validator."""
from bisect import bisect_left
from datetime import date, timedelta
from itertools import accumulate
from zoneinfo import ZoneInfo
from .quotas import MAX_ROWS, applicable_policies
from .time import aware

# The session fields an assignment-only edit may change; any other difference is a session edit.
ASSIGNMENT_FIELDS = frozenset({'participants', 'revision', 'series_modified'})


def affected_sessions(shifts, changed, *, spans=None):
    """Include simultaneous peers on either side of an edit (cover, supervision and resources)."""
    changed_spans = sorted((aware(row['start']), aware(row['end'])) for row in changed)
    if not changed_spans:
        return set()
    starts, ends = zip(*changed_spans)
    latest_end = list(accumulate(ends, max))
    spans = spans if spans is not None else ((aware(row['start']), aware(row['end']), row['id']) for row in shifts)
    result = set()
    for start, end, sid in spans:
        index = bisect_left(starts, end) - 1
        if index >= 0 and start < latest_end[index]:
            result.add(sid)
    return result


def assignment_scope(data, before, after):
    people = {p['person_id'] for row in [*before, *after] for p in row['participants']}
    shifts = affected_sessions(data['shifts'], [*before, *after]) | {row['id'] for row in after}
    zone = ZoneInfo(data['organisation']['timezone'])
    dates = set()
    for row in [*before, *after]:
        start = aware(row['start']).astimezone(zone).date()
        end = aware(row['end']).astimezone(zone).date()
        dates.update((start + timedelta(days=offset)).isoformat()
                     for offset in range((end - start).days + 1))
    return {'shifts': shifts, 'people': people, 'dates': dates, 'include_resources': True}


def bounded_assignment_scope(data, before, after, *, masks=None):
    """Close an assignment edit over the canonical rule-map reach.

    An unscoped map row is unknown by design.  Returning ``None`` lets the
    caller use its full or asynchronous preview path instead of guessing at
    a safe subset. `masks`: the rota's per-person rule mask store (rule_map).
    """
    scope = assignment_scope(data, before, after)
    try:
        from .rule_map import rule_map
        mapped = rule_map(data, reach_only=True, masks=masks)
        rows = data['shifts']
        focused = set(data.get('focus_ids') or ())
        by_index = {index: row['id'] for index, row in enumerate(rows)
                    if row['id'] in focused}
        ids, people, dates = set(scope['shifts']), set(scope['people']), set(scope['dates'])
        zone = ZoneInfo(data['organisation']['timezone'])
        first = date.fromisoformat(str(data['workspace']['starts_on']))
        changed_indexes = {index for index, row in enumerate(rows) if row['id'] in ids}
        changed_days = set()
        for row in [*before, *after]:
            start = aware(row['start']).astimezone(zone).date()
            end = aware(row['end']).astimezone(zone).date()
            changed_days.update((start + timedelta(days=offset) - first).days
                                for offset in range((end - start).days + 1))
        for rule in mapped.get('rules') or ():
            sessions = set(rule.get('sessions') or ())
            reached_people = set(rule.get('people') or {})
            reached_days = set(rule.get('days') or ())
            if not sessions and not reached_people and not reached_days:
                return None
            if not (changed_indexes & sessions or people & reached_people or changed_days & reached_days):
                continue
            ids.update(by_index[index] for index in sessions if index in by_index)
            people.update(reached_people)
            dates.update((first + timedelta(days=index)).isoformat() for index in reached_days)
    except (KeyError, TypeError, ValueError, AssertionError):
        return None
    scope.update(shifts=ids, people=people, dates=dates)
    return scope


def evaluate_assignments(data, scope, *, explain_findings=True, draft_assignment_save=False):
    """The existing trial validator retains all duties and rules, including institutional person windows."""
    from .validation import evaluate, ENGINE_VERSION, check_contracts
    parts = evaluate({**data, '_partial': scope}, explain_findings=explain_findings,
                     draft_assignment_save=draft_assignment_save)
    findings = parts['session_findings'] + parts['person_findings']
    errors = sum(f['severity'] == 'error' for f in findings)
    return {'engine_version': ENGINE_VERSION, 'contracts': check_contracts(),
            'fingerprint': data['fingerprint'], 'scope': 'command_changes',
            'valid': errors == 0, 'error_count': errors,
            'warning_count': sum(f['severity'] == 'warning' for f in findings),
            'findings': findings, 'coverage': parts['coverage'], '_command_scope': scope,
            **({'quota_report': parts['quota_report']} if parts['quota_report'] is not None else {})}


# The two manifest views cover blocking duties and rotation leave separately.
AVAILABILITY_SOURCES = frozenset({'availability', 'rotation_leave_availability'})
# Availability kinds whose reach is judged here. External work can reach institutional workload and rest checks, and
# any other kind is unknown: both send a review back.
AWAY_KINDS = frozenset({'recorded_leave', 'approved_leave', 'actual_absence', 'off_duty'})
TIME_KINDS = frozenset({'protected_time', 'weekly_unavailable'})
STAFFING_RULE_KINDS = frozenset({'minimum_cover', 'supervision_limit', 'team_lead_requirement'})


def checked_availability(source):
    """The facts of one saved availability source, or ValueError when its reach cannot be judged."""
    if source.get('kind') not in AVAILABILITY_SOURCES or not isinstance(source.get('facts'), dict):
        raise ValueError('Unknown availability source')
    row = source['facts']
    if row.get('kind') not in AWAY_KINDS | TIME_KINDS:
        raise ValueError('Availability kind with unknown reach')
    if not row.get('person_id') or not row.get('id'):
        raise ValueError('Availability without a person')
    a, b = aware(row['start']), aware(row['end'])
    if a >= b or row.get('retracted'):
        raise ValueError('Expected active availability with a known interval')
    return row, a, b


def _isolated(data, rows):
    from .validation import index_person_rows
    side = {**data, 'availability': rows}
    side['_person_rows'] = index_person_rows(side)
    return side


def availability_reach(data, changed):
    """Return (source, day, dependency, on_duty) for the first duty or rule input the changed rows reach, else None.

    `dependency` is None for the person's own duty; `on_duty` says whether `day` is a duty's day. Each check reuses the
    canonical validator: requirement windows and qualification, rule applicability and the quota proration."""
    from .conditions import active_rules
    from .quotas import MAX_SUBJECT_CONTEXTS, quota_context_bounds, quota_window_amount, window_proration
    from .recurrence import inactive, usual_assignee_ids
    from .time import overlaps
    from .validation import (applicable_restriction_intervals, capabilities_for, effective_type_definition,
                             named_people, policy_applies, qualified, requirement_window, rotation_leave_findings)

    # Every row is checked before any early answer: an unknown kind never hides behind an earlier reach.
    rows = [(source, *checked_availability(source)) for source in changed]
    zone = ZoneInfo(data['organisation']['timezone'])
    scope = set(data['focus_ids'])
    shifts = [row for row in data['shifts'] if not inactive(row)]
    own = [row for row in shifts if row['id'] in scope]
    peers = affected_sessions([row for row in shifts if row['id'] not in scope], own)
    shifts = [row for row in shifts if row['id'] in scope or row['id'] in peers]
    rules = active_rules(data['policies'], context=data)
    staffing = [policy for policy in rules if policy['definition']['rule']['kind'] in STAFFING_RULE_KINDS]
    quotas = None

    def local(moment):
        return moment.astimezone(zone).date()

    for source, row, a, b in rows:
        pid = row['person_id']
        if source['kind'] == 'rotation_leave_availability':
            findings = rotation_leave_findings({**data, 'rotation_leave_availability': [row]})
            if findings:
                return source, local(aware(findings[0]['start'])), 'the rotation leave policy', False
            continue
        hit = affected_sessions(shifts, [row])
        for duty in shifts:
            if duty['id'] not in hit:
                continue
            lo, hi = max(a, aware(duty['start'])), min(b, aware(duty['end']))
            if (pid in usual_assignee_ids(duty) or any(p['person_id'] == pid
                    and overlaps(a, b, aware(p['start']), aware(p['end'])) for p in duty['participants'])):
                return source, local(lo), None, True
            if duty['id'] not in scope:
                continue
            definition = effective_type_definition(data, duty)
            for requirement in definition['requirements']:
                start, end = requirement_window(duty, requirement)
                start, end = max(lo, start), min(hi, end)
                if start >= end:
                    continue
                seats = {clause['capability_id'] for clause in requirement.get('capabilities') or ()}
                if seats and not seats & set(capabilities_for(data, pid, duty, start, end)):
                    continue
                if qualified(data, pid, duty, definition, start, end):
                    return source, local(start), 'staffing requirements', True
            if any(policy_applies(data, policy, pid, duty, lo, hi) for policy in staffing):
                return source, local(lo), 'a staffing rule', True
        if row['kind'] in TIME_KINDS:
            continue
        one_source, no_source = _isolated(data, [row]), _isolated(data, [])
        if quotas is None:
            policies = applicable_policies(data)
            if len(policies) > MAX_ROWS or (data.get('quota_context') or {}).get('limit_exceeded'):
                raise ValueError('Quota reach is incomplete')
            quotas = [p for p in policies if p['definition']['rule']['comparison'] != 'maximum']
        quota_subjects = data.get('quota_subjects')
        if quota_subjects is None or pid in quota_subjects:
            for policy in quotas:
                lo, hi = quota_context_bounds(policy, zone.key)
                named = named_people(policy['definition']['scope'])
                if not overlaps(a, b, lo, hi) or named is not None and pid not in named:
                    continue
                amount = quota_window_amount(policy)
                try:
                    with_row, without = (window_proration(side, policy, pid, amount, {}, [MAX_SUBJECT_CONTEXTS])
                                         for side in (one_source, no_source))
                except Exception as exc:  # an unresolved proration cannot prove the window unchanged
                    raise ValueError('Quota reach is unresolved') from exc
                if with_row != without:
                    return source, max(local(a), local(lo)), 'a quota window', False
        if row['kind'] not in {'approved_leave', 'recorded_leave'}:
            continue
        for policy in rules:
            rule = policy['definition']['rule']
            if rule['kind'] != 'restriction' or not rule.get('leave_buffer_days'):
                continue
            for duty in shifts:
                intervals = [(aware(p['start']), aware(p['end'])) for p in duty['participants'] if p['person_id'] == pid]
                if pid in usual_assignee_ids(duty) or duty['id'] in scope and (
                        staffing or effective_type_definition(data, duty)['requirements']):
                    intervals.append((aware(duty['start']), aware(duty['end'])))
                for start, end in intervals:
                    blocked = next(applicable_restriction_intervals(one_source, policy, pid, duty, start, end), None)
                    if blocked is not None:
                        return source, local(blocked[0]), 'a leave-buffer restriction', True
    return None

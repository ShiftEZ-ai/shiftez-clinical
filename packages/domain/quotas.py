"""Fixed-block department commitments: one calculation for validation and reports.

Only candidate work plus current internal publications are counted. Unknown external
work, attendance, payroll and unconfigured pro-rating are deliberately not inferred.
Counts are NOT evidence of qualification, cover or completed education.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, timedelta
from fractions import Fraction
import copy
import json
import math
from typing import get_args
from zoneinfo import ZoneInfo
from pydantic import ValidationError
from packages.contracts.schemas import (DEFAULT_QUOTA_PRORATION_BASIS, ParticipationKind, TypeDefinition,
                                        WEEKEND_START_DEFAULT, WEEKEND_DAYS_DEFAULT, WHOLE_COUNT_METRICS, _canonical_tree,
                                        line_rule)
from .draft_assignment_rules import defer_draft_assignment_rule
from .recurrence import active_absence_closure_policies, counts_in_workload_targets, fixed_schedule_people, inactive
from .participation import presence_intervals
from .weekends import presence_weekends
from .conditions import (LINES, NOTHING, PERSON, absolute_values, active_rules, bind_level_window, conditions_match, evaluate as matches_conditions,
                         freeze_key, has_session_lines, reported_rule_id, scope_tree, counting_key, counting_views, flat_scope_values,
                         personal_count_bucket, personal_scope_visible,
                         quota_target_scope, safety_scope_inputs, scope_matches_throughout, scope_has_duty_witness, ScopeContextLimit, SCOPE_CONTEXT_BUDGET)
from .input_manifest import digest
from .time import aware, local_midnight, local_stamp, overlaps, union_hours, duration_hours, zone_info

METRIC_VERSION = "block-quota-v6"
_ALL_PARTICIPATION = frozenset(get_args(ParticipationKind))
QUOTA_DEVIATION_CODES = {
    "above_maximum": "QUOTA_ABOVE_MAXIMUM",
    "above_target": "QUOTA_ABOVE_TARGET",
    "below_minimum": "QUOTA_BELOW_MINIMUM",
    "below_target": "QUOTA_BELOW_TARGET",
}
_PRORATION_REASON_LABELS = {
    'missing_schedule_data': 'missing schedule data in slice',
    'unprojected_duty_type': 'duty type not projected in loaded schedule',
    'no_eligible_days_in_slice': 'no eligible duty days in slice',
    'no_matching_sessions_in_slice': 'no matching sessions in slice',
    'incomplete_quota_context': 'incomplete quota context',
}


class ProrationUnresolvedError(ValueError):
    """Structured proration failure carrying a machine-readable reason and window metrics."""

    def __init__(self, message, *, reason='proration_error', context=None):
        super().__init__(message)
        self.reason = reason
        self.context = dict(context or {})


def global_quota_error(finding):
    """A quota failure with no person or session to anchor its scope."""
    return (finding['code'].startswith('QUOTA_') and finding['severity'] == 'error'
            and finding.get('person_id') is None and finding.get('shift_id') is None)


def quota_deviation_direction(finding):
    """Orient a quota observation toward satisfaction, including approved exceptions."""
    code = finding.get('code')
    if code in QUOTA_DEVIATION_CODES.values():
        return 1 if code.startswith('QUOTA_BELOW_') else -1
    detail = finding.get('detail') or {}
    if code == 'RULE_EXCEPTION' and detail.get('exception_id') and {'amount', 'actual', 'difference'} <= detail.keys():
        comparison = detail.get('comparison')
        if comparison == 'minimum':
            return 1
        if comparison == 'maximum':
            return -1
        if comparison == 'target':
            difference = detail['difference']
            return 1 if isinstance(difference, (int, float)) and difference < 0 else -1
    return None


# Departmental monthly limits and four-week targets overlap (121 in the baseline).
# shortcut: bounded evaluation; partition planning scope if 256 quotas are exceeded.
MAX_POLICIES = 256
MAX_SUBJECTS = 2000
MAX_SHIFTS = 10000
MAX_PARTICIPANTS = 40000
MAX_ROWS = 10000
FEWER_ROWS = "What helps: count limits each calendar week instead of over any 7 days, plan a shorter rota, or remove limits that overlap."
DATE_FIELDS = {'date', 'date_set_ids'}
MAX_SUBJECT_CONTEXTS = SCOPE_CONTEXT_BUDGET  # one report-wide ceiling, not multiplied by people or quota windows
DEPARTMENT_PRORATION_TEXT = ("Partial minimums and targets use department weekend days or the selected operating calendar "
                             "override and round up; maxima are unchanged.")
BASIS = ("Minimums and maximums include current department publications over the complete block; targets count the effective rota overlap. "
         "other drafts, other departments, external work and attendance are excluded. "
         f"{DEPARTMENT_PRORATION_TEXT} "
         "Approved leave, recorded leave and actual absence reduce the in-scope working days for minimums and targets; maxima are unchanged. Credits are planned, not completed training or pay.")


def window_blocks(start, stop, alignment, window_days=None, week_start=0, anchor_on=None):
    """The back-to-back blocks of a repeating quota over [start, stop): each `window_days` from the start (fixed), each
    week from the department's first weekday (0 = Monday … 6 = Sunday), or each calendar month, cut at both ends."""
    # The anchor fixes a block's phase independently of the interval's effective dates.
    cursor = (anchor_on + timedelta(days=((start - anchor_on).days // window_days) * window_days)
              if alignment == 'fixed' and anchor_on is not None else start)
    while cursor < stop:
        if alignment == 'fixed':
            end = cursor + timedelta(days=window_days)
        elif alignment == 'calendar_week':
            end = cursor + timedelta(days=((week_start - cursor.weekday() - 1) % 7) + 1)
        else:
            end = date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1)
        yield max(start, cursor), min(end, stop)
        cursor = min(end, stop)


def quota_window_amount(policy, fallback=None):
    """Read the shared report's exact final amount without applying proration twice."""
    rule = policy['definition']['rule']
    # The shared report has already resolved this person's working-day bound.
    return Fraction(str(rule['amount'] if fallback is None else fallback))


def dated(policy, **window):
    """One window of a quota: the rule with its own dates; everything else is shared with the rule (read only). A deep
    copy per window per check was a sixth of a department-sized rota check."""
    rule = {**policy['definition']['rule'], **window}
    return {**policy, 'definition': {**policy['definition'], 'rule': rule,
            'scope': bind_level_window(policy['definition']['scope'], rule['starts_on'], rule['ends_on'])},
            **({'_count_scope': bind_level_window(policy['_count_scope'], rule['starts_on'], rule['ends_on'])}
               if '_count_scope' in policy else {})}


def quota_loss_terms(comparison, difference):
    if comparison == 'target':
        return (-difference, difference)
    return (-difference if comparison == 'minimum' else difference,)


def quota_row_deficit(row):
    if row['status'] == 'unresolved':
        return None
    if row['status'] in {'met', 'excepted'}:
        return 0.0
    difference = row.get('difference', row['actual'] - row['amount'])
    return max(0.0, *quota_loss_terms(row['comparison'], difference))


def allocation_quality_limits(data):
    # Ordinary runs do not pay to resolve quota windows again.
    if not any(line.get('apply_max_deficit') is not None
               for policy in data.get('policies', ())
               if policy['status'] == 'active' and policy.get('active', True)
               for line in policy['definition']['rule'].get('lines') or ()):
        return {}
    from .fill_priority import allocation_order_rules, round_metric

    limits = {}
    workspace = data['workspace']
    for policy in allocation_order_rules(active_rules(data['policies'], context=dict(data))):
        source = policy.get('_apply_quality')
        if (not source or policy['department_id'] != workspace['department_id']
                or policy.get('starts_on') and policy['starts_on'] >= workspace['ends_on']
                or policy.get('ends_on') and policy['ends_on'] <= workspace['starts_on']):
            continue
        metric = round_metric(policy)
        limits[_quality_key(source, metric)] = {**source, 'metric': metric, 'scope': 'allocation_round'}
    for policy in applicable_policies(dict(data)):
        if (source := policy.get('_apply_quality')) is not None:
            metric = policy['definition']['rule']['metric']
            limits[_quality_key(source, metric)] = {**source, 'metric': metric, 'scope': 'person_window'}
    return limits


def _quality_key(line, metric):
    return line['policy_id'], line['policy_revision'], line['line_id'], metric


def _quality_measurements(report):
    if not report or report.get('complete') is not True:
        return {}
    return {_quality_key(row, row['metric']): row for row in report.get('_allocation_quality_measurements', ())}


def allocation_quality_receipt(limits, report, *, rounds=(), baseline_report=None):
    """Round limits are absolute. Quotas also allow a later pass that does not worsen the deficit."""
    if not limits:
        return []
    worst = _quality_measurements(report)
    worst.update((_quality_key(row, row['metric']), row) for row in rounds)
    baseline = None if baseline_report is None else _quality_measurements(baseline_report)
    receipts = []
    for key, limit in limits.items():
        measured = worst.get(key, {})
        deficit = measured.get('worst_deficit')
        decision = 'passed'
        if deficit is None:
            decision = 'missing_measurement'
        elif deficit > limit['apply_max_deficit']:
            if baseline is None or limit['scope'] == 'allocation_round':
                decision = 'over_limit'
            elif key not in baseline:
                decision = 'missing_measurement'
            elif deficit > baseline[key]['worst_deficit']:
                decision = 'over_limit'
        receipts.append({**limit, 'worst_deficit': deficit, 'worst_row': measured.get('worst_row'), 'decision': decision})
    return receipts


def quota_identity(row):
    """The exact expanded bound: source lines, slots and inherited levels may share a policy id."""
    return tuple(row.get(k) for k in ('policy_id', 'starts_on', 'ends_on', 'line_id', 'line', 'slot',
                                     'comparison', 'severity', 'strength')) + (counting_key(row),)


def _counting_conditions(tree, person):
    """Bind immutable person predicates while leaving dated and counting-bucket predicates in the scope."""
    if 'conditions' not in tree:
        if (person is not None and tree['field'] == 'person_ids' and tree.get('count') != 'each'
                and absolute_values(tree) is not None):
            return matches_conditions(tree, lambda _: {person})
        return tree
    if tree.get('count') == 'each':
        return tree
    children = [_counting_conditions(child, person) for child in tree['conditions']]
    if not children:
        return False
    all_of = tree.get('match', 'all') == 'all'
    if (not all_of) in children:
        return not all_of
    remaining = [child for child in children if child is not all_of]
    if not remaining:
        return all_of
    return remaining[0] if len(remaining) == 1 else {**tree, 'conditions': remaining}


def quota_bound(policy, person=None):
    """Identify an expanded quota's counting obligation independently of its citation and measured load."""
    rule = policy['definition']['rule']
    scope = policy.get('_count_scope', policy['definition']['scope'])
    # A finding already binds its person. A broad and a named line can count exactly the same duties for them.
    flat_scope = {key: sorted(value) if isinstance(value, list) else value
                  for key, value in scope.items() if key not in {'conditions', 'person_id', 'person_ids'}}
    for single in ('service_id', 'category_id'):
        many = single + 's'
        if not flat_scope.get(many) or not flat_scope.get(single):
            flat_scope[many] = flat_scope_values(flat_scope, many, single)
            flat_scope.pop(single, None)
    if flat_scope.get('tags'):
        flat_scope['tags'] = sorted(tag.lower() for tag in flat_scope['tags'])
    first, last = rule['starts_on'], rule['ends_on']
    clips = rule['comparison'] != 'maximum' or policy.get('_live_zero') or explicit_proration(rule)
    span = (max(first, policy.get('starts_on') or first), min(last, policy.get('ends_on') or last)) if clips else (first, last)
    tree = scope.get('conditions')
    if tree is not None:
        tree = _counting_conditions(tree, person)
        if isinstance(tree, dict) and 'conditions' not in tree:
            tree = {'conditions': [tree]}
        if tree is True:
            tree = None
    participation = set(rule['participation'])
    proration = None
    if rule['comparison'] != 'maximum' or explicit_proration(rule):
        proration = [policy.get('_quota_full_window') or (first, last),
                     rule.get('proration_basis', DEFAULT_QUOTA_PRORATION_BASIS),
                     (rule['reference_days'], rule['rounding']) if rule.get('prorate_department_days') else None]
        if rule.get('proration_weekdays') is not None:
            proration.append(sorted(rule['proration_weekdays']))
    if explicit_proration(rule):
        # Legacy identities stay byte-identical; an explicit policy is a different obligation.
        proration.append([rule['proration_bounds'], rule['rounding'], rule.get('workload_mode')])
    return digest([rule['metric'], flat_scope, False if tree is False else _canonical_tree(tree), span,
                   sorted(rule['assignment_type_ids']),
                   [] if participation == _ALL_PARTICIPATION else sorted(participation), rule['overtime'],
                   (rule.get('weekend_start', WEEKEND_START_DEFAULT), rule.get('weekend_days', WEEKEND_DAYS_DEFAULT))
                   if rule['metric'] == 'weekends' else None,
                   proration])


def workspace_quotas(w, active):
    return [p for p in active
            if p["department_id"] == w["department_id"]
            and p["definition"]["rule"]["kind"] == "block_quota"
            and p["definition"]["rule"]["starts_on"] < w["ends_on"]
            and (not p["definition"]["rule"].get("ends_on") or w["starts_on"] < p["definition"]["rule"]["ends_on"])]


def mandatory_minimum(policy):
    return policy['definition']['severity'] == 'mandatory' and policy['definition']['rule']['comparison'] == 'minimum'


def applicable_policies(data):
    w = data["workspace"]
    policies = workspace_quotas(w, active_rules(data.get("policies", []), context=data))
    result = []
    for policy in counting_views(data, policies):
        rule = policy['definition']['rule']
        repeat = rule.get('repeat', False)
        if repeat:
            first = max(rule['starts_on'], policy.get('starts_on') or rule['starts_on'])
            ends = [end for end in (rule.get('ends_on'), policy.get('ends_on')) if end]
            last = min(ends) if ends else None
            if last and (first >= last or last <= w['starts_on']):
                continue
            policy = dated(policy, starts_on=first, ends_on=last)
            rule = policy['definition']['rule']
        if rule.get('prorate_department_days') and not explicit_proration(rule):
            full = policy.get('_quota_full_window') or (rule['starts_on'], rule['ends_on'])
            window = dated(policy, starts_on=max(rule['starts_on'], w['starts_on']), ends_on=min(rule['ends_on'], w['ends_on']))
            window['_quota_full_window'] = full
            if rule['comparison'] == 'target':
                # The rota window clips the evaluation without changing the accepted rule.
                window['_target_rule_fingerprint'] = digest([
                    policy.get('_source_policy_id', policy['id']),
                    (rule if rule['metric'] == 'weekends' else
                     {k: v for k, v in rule.items() if k not in {'weekend_start', 'weekend_days'}}), full, policy.get('starts_on'), policy.get('ends_on'),
                    quota_target_scope(policy['definition']['scope'])])
            result.append(window)
            continue
        alignment = rule.get('window_alignment', 'rolling')
        if alignment in ('fixed', 'calendar_week', 'calendar_month'):
            # Back-to-back windows (each week from the start date, or each calendar month) that meet this rota.
            lo, hi = date.fromisoformat(w['starts_on']), date.fromisoformat(w['ends_on'])
            original_first = (policy.get('_quota_full_window') or (rule['starts_on'],))[0]
            anchor = date.fromisoformat(str(rule.get('window_anchor_on') or original_first)) if alignment == 'fixed' else None
            first, last = date.fromisoformat(rule['starts_on']), date.fromisoformat(rule['ends_on']) if rule.get('ends_on') else None
            if repeat:
                if alignment == 'fixed':
                    anchor = anchor or first
                    nearby = anchor + timedelta(days=((max(first, lo) - anchor).days // rule['window_days']) * rule['window_days'])
                    first = max(first, nearby)
                    horizon = hi + timedelta(days=rule['window_days'])
                elif alignment == 'calendar_week':
                    first = max(first, lo - timedelta(days=(lo.weekday() - data['organisation'].get('week_start', 0)) % 7))
                    horizon = hi + timedelta(days=7)
                else:
                    first = max(first, date(lo.year, lo.month, 1))
                    final = hi - timedelta(days=1)
                    horizon = date(final.year + final.month // 12, final.month % 12 + 1, 1)
                last = min(last, horizon) if last else horizon
            for start, end in window_blocks(first, last, alignment,
                                            rule.get('window_days'), data['organisation'].get('week_start', 0), anchor):
                if start < hi and lo < end:
                    window = dated(policy, starts_on=start.isoformat(), ends_on=end.isoformat(), window_days=None, window_alignment='rolling',
                                 **({'window_anchor_on': None, 'prorate_partial_windows': False}
                                    if anchor is not None or rule.get('prorate_partial_windows') else {}),
                                 **({'repeat': False} if repeat else {}))
                    if alignment == 'fixed':
                        full_start = anchor + timedelta(days=((start - anchor).days // rule['window_days']) * rule['window_days'])
                        full_end = full_start + timedelta(days=rule['window_days'])
                    elif alignment == 'calendar_week':
                        full_start = start - timedelta(days=(start.weekday() - data['organisation'].get('week_start', 0)) % 7)
                        full_end = full_start + timedelta(days=7)
                    else:
                        full_start = start.replace(day=1)
                        full_end = date(start.year + start.month // 12, start.month % 12 + 1, 1)
                    window['_quota_full_window'] = (full_start.isoformat(), full_end.isoformat())
                    result.append(window)
                    if len(result) > MAX_ROWS:
                        return result
            continue
        days = rule.get('window_days')
        if not days:
            result.append(policy)
            continue
        # Every complete local-date window intersecting the candidate; no truncated
        # boundary windows or fixed-calendar-block substitute for a rolling rule.
        first = max(date.fromisoformat(rule['starts_on']), date.fromisoformat(w['starts_on']) - timedelta(days=days-1))
        last = date.fromisoformat(w['ends_on']) - timedelta(days=1)
        if rule.get('ends_on'):
            last = min(date.fromisoformat(rule['ends_on']) - timedelta(days=days), last)
        for offset in range((last-first).days+1):
            start = first + timedelta(days=offset)
            window = dated(policy, starts_on=start.isoformat(), ends_on=(start+timedelta(days=days)).isoformat(),
                           **({'repeat': False} if repeat else {}))
            result.append({**window, '_quota_full_window': (start.isoformat(), (start+timedelta(days=days)).isoformat())})
            if len(result) > MAX_ROWS:
                return result  # The caller rejects this bound; never certify a prefix.
    return result


def period_bounds(policy, zone):
    rule = policy["definition"]["rule"]
    return (local_midnight(date.fromisoformat(rule["starts_on"]), zone),
            local_midnight(date.fromisoformat(rule["ends_on"]), zone))


def quota_context_bounds(policy, zone, *, effective=None):
    """The session-based denominator needs the entire nominal window in the snapshot."""
    rule = policy['definition']['rule']
    if rule.get('proration_basis') in {'countable_session_days', 'eligible_duty_days'} and rule['comparison'] != 'maximum':
        full = policy.get('_quota_full_window')
        if full:
            first, last = (date.fromisoformat(day) for day in full)
            return local_midnight(first, zone), local_midnight(last, zone)
    return effective or period_bounds(policy, zone)


def _period_days(rule):
    """The longest single period `applicable_policies` counts this rule over, in days."""
    window = rule.get('window_days')
    if window is not None and (isinstance(window, bool) or not isinstance(window, int) or window < 1):
        raise ValueError('window_days')
    starts_on = date.fromisoformat(rule['starts_on'])
    alignment = rule.get('window_alignment', 'rolling')
    if rule.get('prorate_department_days') or alignment not in ('fixed', 'calendar_week', 'calendar_month') and not window:
        span = (date.fromisoformat(rule['ends_on']) - starts_on).days  # The whole block is one period.
        if span < 1:
            raise ValueError('empty block')
        return max(span, window or 0)
    if rule.get('ends_on') is not None:
        date.fromisoformat(rule['ends_on'])
    if alignment in ('calendar_week', 'calendar_month'):
        return max(7 if alignment == 'calendar_week' else 31, window or 0)
    if not window:
        raise ValueError('fixed periods need window_days')
    return window


def stored_quota_reach_days(definition):
    """The longest period a stored direct quota rule or any of its person lines counts over, in days; None when the
    stored values cannot prove a finite period. Authoring bounds a quota to BLOCK_QUOTA_MAX_DAYS, but a direct rule is
    read at its stored width (catalogue and fact quotas are revalidated on read). Never changes `definition`."""
    try:
        rule = definition['rule']
        rows = definition.get('per_person') or []
        return max(_period_days(r) for r in [rule, *(line_rule(rule, row, None) for row in rows)])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def membership_overlaps(row, start, end):
    return row["starts_on"] < end and (not row.get("ends_on") or start < row["ends_on"])


def duty_witness(data, scope, person_id, a, b, department_id, *, budget=None):
    """Reuse an identical subject witness during this report's proration."""
    if budget is not None and budget[0] <= 0:
        raise ScopeContextLimit('The report-wide quota subject context budget is exhausted')
    cache = data.get('_quota_witness_cache')
    if cache is None:
        return scope_has_duty_witness(data, scope, person_id, a, b, department_id, budget=budget)
    from .validation import every_day_all_day
    canonical = {k: v for k, v in scope.items() if v is not None and (v != [] or k == 'weekdays')}
    clocks = ('weekdays', 'start_time', 'end_time')
    if every_day_all_day({k: canonical[k] for k in clocks if k in canonical}):
        canonical = {k: v for k, v in canonical.items() if k not in clocks}
    key = (department_id, person_id, a, b, freeze_key(canonical))
    if key not in cache:
        cache[key] = scope_has_duty_witness(data, scope, person_id, a, b, department_id, budget=budget)
    return cache[key]


def departmental_dates(data, person_id, scope, first, last, *, budget=None, reasons=None):
    """Return present department days, excluding every validator-away kind covering local noon.

    Approved leave, recorded leave, and actual absence use the same away-day meaning as UNAVAILABLE.
    `reasons`, when given, receives each excluded day's reason (a `QuotaExcludedDateReason`).
    """
    from .conditions import rule_holds, _condition_points
    from .fairness import AWAY
    from .validation import category_scope_ids, person_rows
    data = safety_scope_inputs(data, scope)
    ranks = category_scope_ids(scope)
    programme_id = scope.get('programme_id')
    tree, zone = scope_tree(scope), data['organisation']['timezone']
    budget = [MAX_SUBJECT_CONTEXTS] if budget is None else budget
    days = []
    a, b = local_midnight(date.fromisoformat(first), zone), local_midnight(date.fromisoformat(last), zone)
    points = set(_condition_points(data, scope.get('conditions'), person_id, a, b))
    # Keep this predicate correct even if a caller's condition points omit a dated person row.
    for name in ('memberships', 'rotations'):
        for row in person_rows(data, name, person_id):
            for field in ('starts_on', 'ends_on'):
                if row.get(field):
                    point = local_midnight(date.fromisoformat(str(row[field])), zone)
                    if a < point < b:
                        points.add(point)
    points = sorted(points)

    def exclude(reason, *days):
        if reasons is not None:
            for day in days:
                reasons.setdefault(day, reason)

    tz = zone_info(zone)
    for start, end in zip(points, points[1:] + [b]):
        first_day, last_day = start.astimezone(tz).date(), end.astimezone(tz).date()
        segment = [first_day + timedelta(days=n) for n in range((last_day - first_day).days)]
        held = rule_holds(data, person_id, None, start, end)
        categories = held('category_ids')
        if programme_id and programme_id not in held('programme_ids'):
            exclude('out_of_scope', *segment)
            continue
        rotation_type = scope.get('rotation_type_id')
        if rotation_type and rotation_type not in held('rotation_type_ids'):
            exclude('out_of_scope', *segment)
            continue
        if tree and not duty_witness(data, scope, person_id, start, end,
                                              data['workspace']['department_id'], budget=budget):
            exclude('out_of_scope', *segment)
            continue
        memberships = person_rows(data, 'memberships', person_id)
        rotations = person_rows(data, 'rotations', person_id)
        availability = person_rows(data, 'availability', person_id)
        for day in segment:
            day_text = day.isoformat()
            day_start = local_midnight(day, zone)
            day_end = local_midnight(day + timedelta(days=1), zone)
            if not any(m['department_id'] == data['workspace']['department_id']
                       and m['category_id'] in categories
                       and (not ranks or m['category_id'] in ranks)
                       and m['starts_on'] <= day_text and (not m.get('ends_on') or day_text < m['ends_on'])
                       for m in memberships):
                exclude('not_a_member', day)
                continue
            if any(not r.get('department_available', True)
                   and r['starts_on'] <= day_text and (not r.get('ends_on') or day_text < r['ends_on'])
                   for r in rotations):
                exclude('rotation_away', day)
                continue
            if any(r.get('kind') == 'off_duty' and r.get('counts_as_unavailable', True)
                   and aware(r['start']) < day_end and day_start < aware(r['end'])
                   for r in availability):
                exclude('off_duty', day)
                continue
            noon = local_stamp(day, '12:00', zone)
            if any(r.get('kind') in AWAY and aware(r['start']) <= noon < aware(r['end'])
                   for r in availability):
                exclude('leave', day)
                continue
            days.append(day)
    return tuple(days)


def departmental_days(data, person_id, scope, first, last, *, budget=None):
    """Calendar-day count retained for existing person-consistency readers."""
    return len(departmental_dates(data, person_id, scope, first, last, budget=budget))


def calendar_working_dates(data, calendar_id, first, last, cache, *, weekend=None):
    from .resources import closed_intervals

    # One report reads advice with the draft's calendars and a mandatory limit with today's.
    key = ('proration_calendar', '_working_days' in data, calendar_id, tuple(weekend) if weekend is not None else None, first, last)
    if key not in cache:
        working = set()
        calendar = data.get('operating_calendars', {}).get(calendar_id)
        zone = data['organisation']['timezone']
        for n in range((last - first).days):
            day = first + timedelta(days=n)
            if weekend is not None:
                if day.weekday() not in weekend:
                    working.add(day)
                continue
            a, b = local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)
            if sum(duration_hours(x, y) for x, y in closed_intervals(calendar, a, b, data=data)) < duration_hours(a, b):
                working.add(day)
        cache[key] = working
    return cache[key]


def rotation_working_days(data, pid, present, first, last, department_days, cache):
    from .validation import person_rows

    department_id = data['workspace']['department_id']
    rotations = [row for row in person_rows(data, 'rotations', pid)
                 if row['department_id'] == department_id and row.get('service_id')]
    result = set()
    for day in present:
        active = [data.get('services', {}).get(row['service_id']) for row in rotations
                  if row['starts_on'] <= day.isoformat() < row['ends_on']]
        if any(clinic is None or clinic['department_id'] != department_id for clinic in active):
            raise ValueError('A rotation clinic is unavailable in this quota window')
        calendars = {clinic.get('calendar_id') for clinic in active}
        if not calendars or None in calendars:
            if day in department_days:
                result.add(day)
        for calendar_id in calendars - {None}:
            calendar = data.get('operating_calendars', {}).get(calendar_id)
            if not calendar or calendar['department_id'] != department_id or not calendar.get('active', True):
                raise ValueError('A rotation clinic needs an active operating calendar in this department')
            if day in calendar_working_dates(data, calendar_id, first, last, cache):
                result.add(day)
    return result


def countable_session_days(data, policy, pid, present, first, last, cache, budget, *, working=None, eligible=False,
                           evidence_window=None, horizon=None, unresolved_info=None, return_dates=False):
    """Count present and nominal days. Return None for a zero numerator without the requested evidence."""
    from .conditions import (COUNT_BUCKET, INTERNAL, PERSON_FIELDS, _condition_points, _requirements,
                             absolute_values, evaluate, ever_matches)
    from .finding_causes import session_prefill_scope
    from .recurrence import series_candidate_allowed, usual_assignee_ids
    from .validation import effective_type_definition, every_day_all_day, person_rows, qualified, supervision_scope

    data = safety_scope_inputs(data, policy['definition']['scope'])
    rule = policy['definition']['rule']
    policy = {**policy, '_throughout': True}  # every day, and the proof that there is none
    full = dated(policy, starts_on=first.isoformat(), ends_on=last.isoformat(), comparison='maximum')
    session_scope = session_prefill_scope(full['definition']['scope'])
    selector = {**full, 'definition': {**full['definition'], 'scope': session_scope}}
    day_policy = full['definition']['rule']
    participation = day_policy['participation']
    weekend_shape = [rule.get('weekend_start'), rule.get('weekend_days')] if rule['metric'] == 'weekends' else None
    selector_sig = json.dumps([
        session_scope, policy.get('starts_on'), policy.get('ends_on'), bool(policy.get('_live_zero')), weekend_shape,
        {f: day_policy[f] for f in ('metric', 'assignment_type_ids', 'participation', 'overtime')}],
        sort_keys=True)
    # Usual assignees separate duties only when a line, or an internal selector's source lines, can read them.
    reads_usual = has_session_lines({'conditions': _requirements(full['definition']['scope'])},
                                    {'usual_assignee_ids', *(INTERNAL - {COUNT_BUCKET})})
    key = ('proration_sessions', eligible, first, last, selector_sig, reads_usual)
    zone = ZoneInfo(data['organisation']['timezone'])
    a, b = period_bounds(full, zone.key)
    dept_id = data['workspace']['department_id']

    def can_count(check, person, shift, *, bounds=(a, b), require_eligibility=eligible):
        budget[0] -= 1
        if budget[0] < 0:
            raise ScopeContextLimit('Countable session days exceed the quota scope budget')
        data.get('_check_budget', lambda: None)()
        if require_eligibility and person is not None and (not series_candidate_allowed(data, shift, person)
                or not qualified(data, person, shift, effective_type_definition(data, shift),
                                 aware(shift['start']), aware(shift['end']))):
            return False
        # Calendar demand uses the nominal session, independently of the forms available to the scheduler.
        return adds_to_count(rule['metric'], quota_opportunity(data, check, person, shift, *bounds, subject=pid, nominal=True))

    closure_policies = active_absence_closure_policies(data)
    if key not in cache:
        days = defaultdict(dict)
        trainee_ranks, supervisor_capabilities = set(), set()
        span_start, span_end = b, a
        for shift in data['shifts']:
            if data['types'][shift['assignment_type_id']]['department_id'] != dept_id:
                continue
            if (not counts_in_workload_targets(data, shift, policies=closure_policies)
                    and not (eligible and shift.get('closed') and not shift.get('cancelled')
                             and shift.get('closure_reason') == 'usual_assignees_unavailable')):
                continue
            start, end = aware(shift['start']), aware(shift['end'])
            day = start.astimezone(zone).date()
            if not first <= day < last or not can_count(selector, None, shift):
                continue
            if eligible:
                # Two duties at the same time can have different issued qualifications and fixed assignees.
                days[day][shift['id']] = shift
                continue
            supervision = effective_type_definition(data, shift).get('supervision') if participation else None
            role = supervision_scope(supervision) if supervision else None
            if role:
                capability, ranks = role
                supervisor_capabilities.add(capability)
                trainee_ranks.update(ranks)
            # The anonymous pass proved credit. The representative retains every input to the person check.
            context = (start, end, shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'),
                       usual_assignee_ids(shift) if reads_usual else None, shift.get('_date_projection', False),
                       shift.get('_quota_subject_context', False), role)
            days[day].setdefault(context, shift)
            span_start, span_end = min(span_start, start), max(span_end, end)
        cache[key] = days, trainee_ranks, supervisor_capabilities, span_start, span_end
    days, trainee_ranks, supervisor_capabilities, span_start, span_end = cache[key]
    if working is not None:
        days = {day: sessions for day, sessions in days.items() if day in working}

    def zero_evidence_reason():
        qctx = data.get('quota_context') or {}
        if qctx.get('complete') is not True or qctx.get('limit_exceeded'):
            return 'incomplete_quota_context'
        try:
            ctx_a, ctx_b = aware(qctx['start']), aware(qctx['end'])
            need_a, need_b = quota_context_bounds(policy, zone.key, effective=period_bounds(policy, zone.key))
            if ctx_a > need_a or ctx_b < need_b:
                return 'incomplete_quota_context'
        except (KeyError, ValueError, TypeError, AttributeError):
            return 'incomplete_quota_context'
        # Only a partial plan needs a witness from the schedule. A complete plan can
        # have no matches while still owing the configured minimum or target.
        if horizon is None or not present or horizon[0] == 0:
            return None
        start, stop = evidence_window
        bounds = (local_midnight(start, zone.key), local_midnight(stop, zone.key))
        # (b) Existing #3400 proof: an in-slice matching shift establishes zero eligible credit.
        if any(can_count(policy, pid, shift, bounds=bounds, require_eligibility=False)
               for day, sessions in days.items() if start <= day < stop for shift in sessions.values()):
            return None
        # (c) Snapshot-level proof: duty type is scheduled on other weekdays in this snapshot,
        # slice has active dept shifts, and no in-slice present day matches the duty type's
        # active weekdays (or configured proration/scope weekdays).
        dept_dates_key = ('dept_active_shift_dates', dept_id, zone.key)
        if dept_dates_key not in cache:
            cache[dept_dates_key] = frozenset(
                aware(shift['start']).astimezone(zone).date()
                for shift in data['shifts']
                if counts_in_workload_targets(data, shift, policies=closure_policies) and data['types'][shift['assignment_type_id']]['department_id'] == dept_id
            )
        dept_active_shift_dates = cache[dept_dates_key]
        proration_weekdays = tuple(sorted(rule['proration_weekdays'])) if rule.get('proration_weekdays') is not None else None
        selector_weekdays_key = ('selector_match_weekdays', dept_id, zone.key, selector_sig, proration_weekdays)
        if selector_weekdays_key not in cache:
            matched_weekdays = set()
            policy_start, policy_end = policy.get('starts_on'), policy.get('ends_on')
            for shift in data['shifts']:
                if not counts_in_workload_targets(data, shift, policies=closure_policies) or data['types'][shift['assignment_type_id']]['department_id'] != dept_id:
                    continue
                shift_day = aware(shift['start']).astimezone(zone).date()
                if proration_weekdays is not None and shift_day.weekday() not in proration_weekdays:
                    continue
                if policy_start and shift_day.isoformat() < policy_start:
                    continue
                if policy_end and shift_day.isoformat() >= policy_end:
                    continue
                day_bounds = (local_midnight(shift_day, zone.key),
                              local_midnight(shift_day + timedelta(days=1), zone.key))
                day_selector = dated(selector, starts_on=shift_day.isoformat(),
                                     ends_on=(shift_day + timedelta(days=1)).isoformat(), comparison='maximum')
                if can_count(day_selector, None, shift, bounds=day_bounds, require_eligibility=False):
                    matched_weekdays.add(shift_day.weekday())
            cache[selector_weekdays_key] = frozenset(matched_weekdays)
        selector_match_weekdays = cache[selector_weekdays_key]
        present_in_slice = [day for day in present if start <= day < stop]
        slice_has_dept_shifts = bool(dept_active_shift_dates.intersection(present_in_slice))
        if selector_match_weekdays and slice_has_dept_shifts:
            dept_working, _ = department_working_dates(data, first, last, cache, allow_empty=True)
            rule_weekdays = session_scope.get('weekdays')
            allowed_days = dept_working
            if rule_weekdays is not None:
                allowed_days = {day for day in allowed_days if day.weekday() in rule_weekdays}
            if proration_weekdays is not None:
                allowed_days = {day for day in allowed_days if day.weekday() in proration_weekdays}
            expected_weekdays = set(selector_match_weekdays)
            if proration_weekdays is not None:
                expected_weekdays &= set(proration_weekdays)
            if rule_weekdays is not None:
                expected_weekdays &= set(rule_weekdays)
            if all(day.weekday() not in expected_weekdays and day not in allowed_days for day in present_in_slice):
                return None
        if not selector_match_weekdays:
            return 'unprojected_duty_type'
        if not slice_has_dept_shifts:
            return 'missing_schedule_data'
        return 'no_eligible_days_in_slice' if eligible else 'no_matching_sessions_in_slice'

    def resolve_zero(full_dates):
        full_count = len(full_dates)
        if evidence_window is not None:
            reason = zero_evidence_reason()
            if reason is not None:
                if unresolved_info is not None:
                    unresolved_info.update(reason=reason, eligible_days=full_count)
                return (None, full_dates) if return_dates else (None, full_count)
        return (frozenset(), full_dates) if return_dates else (0, full_count)

    if eligible:
        # Availability must never remove a day from the denominator. Qualification is dated at the duty.
        personal = dated(full, starts_on=rule['starts_on'], ends_on=rule['ends_on'])
        scope = personal['definition']['scope']
        person_key = ('eligible_duty_days', key, pid, json.dumps(scope, sort_keys=True), rule['starts_on'],
                      rule['ends_on'], frozenset(working) if working is not None else None)
        if person_key not in cache:
            cache[person_key] = frozenset(day for day, sessions in days.items()
                if any(can_count(personal, pid, shift) for shift in sessions.values()))
        eligible_days = cache[person_key]
        present_dates = eligible_days.intersection(present)
        if not present_dates:
            return resolve_zero(eligible_days)
        return (present_dates, eligible_days) if return_dates else (len(present_dates), len(eligible_days))
    full_dates = frozenset(days)
    if not days or not present:
        return resolve_zero(full_dates)
    if participation and 'staff' not in participation:
        # Opportunity roles are inferred from membership and grants. Even expired records are kept as possibilities.
        trainee_possible = 'trainee' in participation and any(
            row['category_id'] in trainee_ranks for row in person_rows(data, 'memberships', pid))
        supervisor_possible = 'supervisor' in participation and any(
            row['capability_id'] in supervisor_capabilities for row in person_rows(data, 'grants', pid))
        if not trainee_possible and not supervisor_possible:
            return resolve_zero(full_dates)

    personal = dated(full, starts_on=rule['starts_on'], ends_on=rule['ends_on'])
    scope = personal['definition']['scope']
    person_key = ('proration_person_session_days', key, pid, json.dumps(scope, sort_keys=True), present)
    if person_key in cache:
        matched_dates = cache[person_key]
        if not matched_dates:
            return resolve_zero(full_dates)
        return (matched_dates, full_dates) if return_dates else (len(matched_dates), len(full_dates))

    tree = {'match': 'all', 'conditions': _requirements(scope)}

    def possible(line, holds):
        # A clinic-dependent or unknown predicate might be true on one of the duties.
        if line['field'] not in PERSON_FIELDS or line['field'] == 'capability_ids' or absolute_values(line) is None:
            return True
        return evaluate(line, holds)

    # Person reach: the same segment walk as a quota subject, but only a person fact can rule a duty out here.
    # An empty tree selects everyone; `evaluate` reads an empty group as no match.
    if tree['conditions'] and not ever_matches(data, tree, pid, span_start, span_end, match_line=possible):
        return resolve_zero(full_dates)

    def day_sensitive(node):
        # Internal selectors stay exact: their source lines can carry their own weekdays, clock times or dates, and
        # inherited levels resolve per duty day, so one segment answer would not hold for every day in it.
        if 'conditions' in node:
            return any(day_sensitive(child) for child in node['conditions'])
        return (node['field'] in {'date', 'date_set_ids'} or node['field'] in INTERNAL
                or absolute_values(node) is None)

    clocks = {field: scope[field] for field in ('weekdays', 'start_time', 'end_time') if field in scope}
    exact_times = not every_day_all_day(clocks) or day_sensitive(tree)
    points = None if exact_times else _condition_points(data, tree, pid, span_start, span_end)
    matches = {}

    def matches_person(context, shift):
        check = context
        if not exact_times:
            start, end = context[:2]
            # Start owns its boundary. A duty ending on a boundary does not enter the next segment.
            check = (*context[2:], bisect_right(points, start), bisect_left(points, end))
        if check not in matches:
            matches[check] = can_count(personal, pid, shift)
        return matches[check]

    cache[person_key] = frozenset(day for day in present if any(matches_person(context, shift)
                                  for context, shift in days.get(day, {}).items()))
    matched_dates = cache[person_key]
    if not matched_dates:
        return resolve_zero(full_dates)
    return (matched_dates, full_dates) if return_dates else (len(matched_dates), len(full_dates))


def planned_quota_days(data, first, last, cache, working=None):
    days = tuple(sorted(working)) if working is not None else None
    key = ('quota_planned_days', first, last, days)
    if key not in cache:
        w = data['workspace']
        intervals = [(w['starts_on'], w['ends_on']), *data.get('quota_context', {}).get('planned_publication_intervals', ())]
        planned, cursor = 0, first
        for start, end in sorted((date.fromisoformat(start), date.fromisoformat(end)) for start, end in intervals):
            start = max(cursor, start)
            end = min(last, end)
            if start < end:
                planned += ((end - start).days if days is None else
                            bisect_left(days, end) - bisect_left(days, start))
                cursor = end
        cache[key] = planned
    return cache[key]


def rounded_quota_amount(raw, rounding, metric):
    """The one rounding of a calculated quota amount: whole counts follow the rule's rounding (nearest rounds a half
    up); other units keep four decimal places."""
    if metric not in WHOLE_COUNT_METRICS:
        return round(float(raw), 4)
    return math.floor(raw) if rounding == 'down' else math.ceil(raw) if rounding == 'up' else math.floor(raw + Fraction(1, 2))


def explicit_proration(rule):
    """A rule version that chose a per-bound proration policy; every other rule keeps the legacy reading."""
    return rule.get('proration_bounds') is not None


def prorated_bound(rule):
    """Whether this bound copy prorates in a partial period. Legacy: minimums and targets do, maximums never."""
    bounds = rule.get('proration_bounds')
    if bounds is None:
        return rule['comparison'] != 'maximum'
    return bounds in ('both', 'maximum' if rule['comparison'] == 'maximum' else 'minimum')


def planned_spans(data, start, stop):
    """The planned parts of [start, stop): this rota, the department's planned publications and the context draft."""
    w = data['workspace']
    intervals = sorted((str(a), str(b)) for a, b in [
        (w['starts_on'], w['ends_on']), *data.get('quota_context', {}).get('planned_publication_intervals', ())])
    spans = []
    for a, b in intervals:
        a, b = max(a, start), min(b, stop)
        if a >= b:
            continue
        if spans and a <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], b))
        else:
            spans.append((a, b))
    return spans


def freed_days(data, policy, pid, present, spans, cache):
    """Presence without the days another line took over, and how many of the line's own days are left: (days, (kept, own)).

    "No minimum" for somebody, or a nearer line, frees days of a line. A line for some weekdays or dates counts on those
    days only, so freeing any other day takes nothing away from it: its amount follows the share of its own days that is
    left. Leave and a late start stay measured by the department's days, and a day away is no longer there to be freed.
    A line that counts on every day of these `spans` means the same as one without weekdays or dates and is measured the
    same way, by the department's days without the freed ones: (days, None). None: nothing changes.
    """
    from .conditions import chosen_scope, quota_day_scope, without_replacements
    scope = policy['definition']['scope']
    own_scope = without_replacements(scope)
    weekdays = set(range(7) if scope.get('weekdays') is None else scope['weekdays'])
    dated = own_scope is not scope and has_session_lines(scope_tree(chosen_scope(own_scope)), DATE_FIELDS)
    if own_scope is scope or not dated and len(weekdays) == 7:
        return None
    # Presence with the replacements was found within the report's budget. The questions here look at no more duties than
    # that one did, and are not taken from the budget: a report that was complete without them stays complete.
    there = {day for a, b in spans for day in departmental_dates(data, pid, quota_day_scope(own_scope), a, b)}
    if not dated and len(there) == len(present):
        return None
    listed = _date_reader(data, own_scope.get('conditions'), cache)

    def counts(day):  # A night belongs to the day it starts on.
        return day.weekday() in weekdays and listed(day)
    own = {day for day in there if counts(day)}
    kept = _kept_days(data, scope, pid, sorted(own), cache) if dated else own.intersection(present)
    if all(counts(date.fromisoformat(a) + timedelta(days=n)) for a, b in spans
           for n in range((date.fromisoformat(b) - date.fromisoformat(a)).days)):
        return kept, None
    if len(kept) == len(own) and len(there) == len(present):
        return None
    return there, (len(kept), len(own))


def _date_reader(data, conditions, cache):
    """Whether these conditions let a line count something on a day, whoever it is for and whatever the duty is."""
    from .conditions import scope_applies
    if not conditions:
        return lambda day: True
    # One report reads advice with the draft's date sets and a mandatory limit with today's: each keeps its own answers.
    known = cache.setdefault(('counts_on', id(data.get('date_sets')), json.dumps(conditions, sort_keys=True)), {})

    def read(day):
        if day not in known:
            zone = data['organisation']['timezone']
            a, b = local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)
            known[day] = scope_applies(data, {'conditions': conditions}, None, {'_date_projection': True, 'start': a, 'end': b}, a, b)
        return known[day]
    return read


def _kept_days(data, scope, pid, days, cache):
    """Those of a line's own days on which no other line takes it over.

    Which line holds can hang on the date itself, so it is asked with the date known, and once for all days that cannot
    differ: they lie between the same two dates on which a record of the person or a line begins or ends, and every date
    condition of the line and of those it gives way to answers alike on them."""
    from .conditions import _condition_points, _has_relative, and_scope_conditions, quota_day_scope, selector_scopes
    if not days:
        return set()
    zone, department = data['organisation']['timezone'], data['workspace']['department_id']
    key = ('freed_days_lines', json.dumps(scope, sort_keys=True))
    if key not in cache:
        scopes = selector_scopes(data.get('policies', []), [scope], data.get('_line_index_cache'))
        dates = list({json.dumps(line, sort_keys=True): line for item in scopes for line in _date_lines(item.get('conditions'))}.values())
        cache[key] = scopes, [_date_reader(data, {'match': 'all', 'conditions': [line]}, cache) for line in dates], any(
            _has_relative(line.get('value')) for line in dates)
    scopes, readers, relative = cache[key]
    a, b = local_midnight(days[0], zone), local_midnight(days[-1] + timedelta(days=1), zone)
    points = sorted({point for item in scopes for point in _condition_points(data, item.get('conditions'), pid, a, b)})
    asked, answers, kept = quota_day_scope(scope), {}, set()
    for day in days:
        start = local_midnight(day, zone)
        alike = (bisect_right(points, start), *(read(day) for read in readers), *([day] if relative else []))
        if alike not in answers:
            on_day = and_scope_conditions(asked, [{'field': 'date', 'op': 'on_or_after', 'value': day.isoformat()}])
            answers[alike] = duty_witness(data, on_day, pid, start, local_midnight(day + timedelta(days=1), zone), department)
        if answers[alike]:
            kept.add(day)
    return kept


def _date_lines(node):
    """The date conditions anywhere in a tree, those of "Count: Each" included."""
    from .conditions import COUNT_BUCKET, _bucket_descriptor
    for line in (node or {}).get('conditions') or ():
        if 'conditions' in line:
            yield from _date_lines(line)
        elif line['field'] == COUNT_BUCKET:
            for value in absolute_values(line) or []:
                yield from _date_lines(_bucket_descriptor(value)[0])
        elif line['field'] in DATE_FIELDS:
            yield line


def _explicit_days(data, policy, pid, cache, budget):
    """Counted and full working/session days of a bound's planned period, shared by both bounds of one line."""
    from .conditions import quota_day_scope
    rule = policy['definition']['rule']
    first, last = policy.get('_quota_full_window') or (rule['starts_on'], rule['ends_on'])
    start = max(first, rule['starts_on'], policy.get('starts_on') or first)
    stop = min(last, rule['ends_on'], policy.get('ends_on') or last)
    basis = rule.get('proration_basis', DEFAULT_QUOTA_PRORATION_BASIS)
    weekdays = rule.get('proration_weekdays')
    scope = quota_day_scope(policy['definition']['scope'])
    spans = planned_spans(data, start, stop)
    session_based = basis in {'countable_session_days', 'eligible_duty_days'}
    session_key = (
        rule['metric'], tuple(rule['assignment_type_ids']), tuple(rule['participation']), rule['overtime'],
        policy.get('starts_on'), policy.get('ends_on'), bool(policy.get('_live_zero')),
        json.dumps(policy['definition']['scope'], sort_keys=True),
    ) if session_based else None
    key = ('explicit_proration', pid, json.dumps(scope, sort_keys=True), first, last, tuple(spans), basis,
           tuple(weekdays) if weekdays is not None else None, session_key,
           json.dumps(policy['definition']['scope'], sort_keys=True))
    if key in cache:
        return cache[key]
    lo, hi = date.fromisoformat(first), date.fromisoformat(last)
    reasons, present = {}, set()
    for a, b in spans:
        present.update(departmental_dates(data, pid, scope, a, b, budget=budget, reasons=reasons))
    freed = None if session_based else freed_days(data, policy, pid, present, spans, cache)
    left = None
    if freed:
        present, left = freed
    inside = [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in spans]
    if session_based:
        working, calendar_id, excluded = None, None, []
        if weekdays is not None:
            working, calendar_id = department_working_dates(data, lo, hi, cache, allow_empty=True)
            nominal = (lo + timedelta(days=n) for n in range((hi - lo).days))
            excluded = [(day, 'calendar_closed') for day in nominal if day.weekday() in weekdays and day not in working]
            working = {day for day in working if day.weekday() in weekdays}
            present &= working
        present_sorted = tuple(sorted(present))
        eligible = basis == 'eligible_duty_days'
        planned = planned_quota_days(data, lo, hi, cache, working)
        nominal_days = (hi - lo).days if working is None else len(working)
        horizon = (planned, nominal_days) if planned < nominal_days else None
        evidence_window = (
            (date.fromisoformat(spans[0][0]), date.fromisoformat(spans[-1][1]))
            if spans else (date.fromisoformat(start), date.fromisoformat(stop))
        )
        unresolved_info = {}
        counted, full_dates = countable_session_days(
            data, policy, pid, present_sorted, lo, hi, cache, budget,
            working=working, eligible=eligible, evidence_window=evidence_window,
            horizon=horizon, unresolved_info=unresolved_info, return_dates=True,
        )
        if counted is None:
            reason = unresolved_info.get('reason') or ('no_eligible_days_in_slice' if eligible else 'no_matching_sessions_in_slice')
            base = ('No eligible duty days are loaded in the planned part of this workload window' if eligible
                    else 'No matching sessions are planned in the loaded part of this workload window')
            reason_label = _PRORATION_REASON_LABELS.get(reason, reason.replace('_', ' '))
            raise ProrationUnresolvedError(
                f'{base} ({start} to {stop}; {reason_label})',
                reason=reason,
                context={'starts_on': start, 'ends_on': stop, 'full_starts_on': first, 'full_ends_on': last,
                         'planned_days': planned, 'window_days': nominal_days, 'present_days': len(present_sorted),
                         'eligible_days': unresolved_info.get('eligible_days', len(full_dates))},
            )
        for day in full_dates - counted:
            planned_day = any(a <= day < b for a, b in inside)
            excluded.append((day, reasons.get(day, 'out_of_scope') if planned_day else 'outside_planned_period'))
        cache[key] = ([day.isoformat() for day in sorted(counted)], len(full_dates),
                      [{'date': day.isoformat(), 'reason': reason} for day, reason in sorted(excluded)],
                      calendar_id, first, last, horizon, None)
        return cache[key]
    # A calendar that resolves to no working days is a verified zero-day period; a missing one stays unresolved.
    working, calendar_id = department_working_dates(data, lo, hi, cache, allow_empty=True)
    excluded = []
    if weekdays is not None:
        nominal = (lo + timedelta(days=n) for n in range((hi - lo).days))
        excluded = [(day, 'calendar_closed') for day in nominal if day.weekday() in weekdays and day not in working]
        working = {day for day in working if day.weekday() in weekdays}
    if basis == 'rotation_weekdays':
        if weekdays is not None:
            present &= working
        counted = rotation_working_days(data, pid, sorted(present), lo, hi, working, cache)
        reasons.update({day: 'rotation_calendar_closed' for day in present - counted})
    else:
        counted = working & present
    for day in working - counted:
        planned_day = any(a <= day < b for a, b in inside)
        excluded.append((day, reasons.get(day, 'out_of_scope') if planned_day else 'outside_planned_period'))
    # Both exact sides and their findings share the same read-only date evidence.
    cache[key] = ([day.isoformat() for day in sorted(counted)], len(working),
                  [{'date': day.isoformat(), 'reason': reason} for day, reason in sorted(excluded)],
                  calendar_id, first, last, None, left)
    return cache[key]


def explicit_window_proration(data, policy, pid, amount, cache, budget):
    """One effective amount for a bound under an explicit per-bound proration policy.

    The counted period is the planned part of the full window: this rota plus published work and the context draft.
    A block split across adjacent drafts is therefore prorated once over every planned day and rounded once, its
    published work counts once, and a first fragment's rounded amount never stays a cap on the whole block. The amount
    reads dated records only (calendar, membership, rotation, leave, scope, nominal sessions), never solver choices.
    """
    rule = policy['definition']['rule']
    counted, full, excluded, calendar_id, first, last, horizon, freed = _explicit_days(data, policy, pid, cache, budget)
    days = len(counted)
    configured = Fraction(str(amount))
    if not prorated_bound(rule):
        status, raw, effective = 'fixed', configured, amount
    elif days and not full:
        raise ValueError('Rotation days are open but the department calendar has no working days for proration')
    elif not days or freed and freed[1] and not freed[0]:
        status, raw, effective = 'zero', Fraction(0), 0
    elif not horizon and days >= full and _left(freed) == 1:
        status, raw, effective = 'full', configured, amount  # Full periods retain even fractional amounts.
    else:
        share = Fraction(min(days, full), full)
        if horizon:
            share *= Fraction(*horizon)
        raw = configured * share * _left(freed)
        status, effective = 'prorated', min(max(0, rounded_quota_amount(raw, rule['rounding'], rule['metric'])), amount)
    exact = rule.get('workload_mode') == 'exact'
    side = rule['comparison']
    basis = rule.get('proration_basis', DEFAULT_QUOTA_PRORATION_BASIS)
    weekdays = rule.get('proration_weekdays')
    return effective, {
        'configured_amount': amount, 'amount': effective, 'working_days': days, 'full_working_days': full,
        'starts_on': first, 'ends_on': last, 'calendar_id': calendar_id, 'rounding': rule['rounding'],
        **({'basis': basis} if basis != DEFAULT_QUOTA_PRORATION_BASIS else {}),
        **({'weekdays': weekdays} if weekdays is not None else {}),
        **({'planned_days': horizon[0], 'window_days': horizon[1]} if horizon else {}),
        **_freed_fields(freed),
        'status': status, 'bounds': rule['proration_bounds'], **({'workload_mode': 'exact'} if exact else {}),
        'numerator': raw.numerator, 'denominator': raw.denominator, 'unrounded_amount': round(float(raw), 4),
        'eligible_dates': counted, 'excluded_dates': excluded,
        **({'effective_minimum': effective} if exact or side == 'minimum' else {}),
        **({'effective_maximum': effective} if exact or side == 'maximum' else {})}


def window_proration(data, policy, pid, amount, cache, budget):
    """Resolve a person's lower bound once, before any scheduler consumes the report."""
    from .conditions import quota_day_scope
    data = safety_scope_inputs(data, policy['definition']['scope'])
    rule = policy['definition']['rule']
    if explicit_proration(rule):
        return explicit_window_proration(data, policy, pid, amount, cache, budget)
    if rule['comparison'] == 'maximum':
        return amount, None
    first, last = policy.get('_quota_full_window') or (rule['starts_on'], rule['ends_on'])
    lo, hi = date.fromisoformat(first), date.fromisoformat(last)
    w = data['workspace']
    start, stop = max(first, rule['starts_on'], w['starts_on']), min(last, rule['ends_on'], w['ends_on'])
    start = max(start, policy.get('starts_on') or start)
    stop = min(stop, policy.get('ends_on') or stop)
    scope = quota_day_scope(policy['definition']['scope'])
    key = ('proration_scope', pid, json.dumps(scope, sort_keys=True), start, stop)
    if key not in cache:
        cache[key] = departmental_dates(data, pid, scope, start, stop, budget=budget)
    present = cache[key]
    basis = rule.get('proration_basis', DEFAULT_QUOTA_PRORATION_BASIS)
    weekdays = rule.get('proration_weekdays')
    freed = None
    if basis not in {'countable_session_days', 'eligible_duty_days'}:
        key = ('proration_freed', pid, json.dumps(policy['definition']['scope'], sort_keys=True), start, stop)
        if key not in cache:
            cache[key] = freed_days(data, policy, pid, present, [(start, stop)], cache)
        freed = cache[key]
        if freed:
            present, freed = freed
    if not freed and weekdays is None and basis == DEFAULT_QUOTA_PRORATION_BASIS and len(present) == (hi-lo).days:
        return amount, None  # Full windows retain even fractional configured amounts.
    working, calendar_id = None, None
    session_based = basis in {'countable_session_days', 'eligible_duty_days'}
    if weekdays is not None or not session_based:
        working, calendar_id = department_working_dates(data, lo, hi, cache)
        if weekdays is not None:
            working = {day for day in working if day.weekday() in weekdays}
            present = tuple(day for day in present if day in working)
    if session_based:
        eligible = basis == 'eligible_duty_days'
        planned = planned_quota_days(data, lo, hi, cache, working)
        nominal = (hi - lo).days if working is None else len(working)
        horizon = (planned, nominal) if planned < nominal else None
        evidence_window = date.fromisoformat(start), date.fromisoformat(stop)
        unresolved_info = {}
        days, full_days = countable_session_days(data, policy, pid, present, lo, hi, cache, budget,
                                                 working=working, eligible=eligible, evidence_window=evidence_window,
                                                 horizon=horizon, unresolved_info=unresolved_info)
        if days is None:
            reason = unresolved_info.get('reason') or ('no_eligible_days_in_slice' if eligible else 'no_matching_sessions_in_slice')
            base = ('No eligible duty days are loaded in the planned part of this workload window' if eligible
                    else 'No matching sessions are planned in the loaded part of this workload window')
            reason_label = _PRORATION_REASON_LABELS.get(reason, reason.replace('_', ' '))
            raise ProrationUnresolvedError(
                f'{base} ({start} to {stop}; {reason_label})',
                reason=reason,
                context={'starts_on': start, 'ends_on': stop, 'full_starts_on': first, 'full_ends_on': last,
                         'planned_days': planned, 'window_days': nominal, 'present_days': len(present),
                         'eligible_days': unresolved_info.get('eligible_days', full_days)},
            )
        # Presence already includes calendar selection, scope and absence. For a
        # partial plan, resolve_zero has also required evidence for zero credit.
        zero_confirmed = not present or (horizon is not None and days == 0)
        return prorated_window(amount, days, full_days, first, last, calendar_id, basis, horizon=horizon,
                               weekdays=weekdays, zero_confirmed=zero_confirmed)
    days = (len(rotation_working_days(data, pid, present, lo, hi, working, cache)) if basis == 'rotation_weekdays'
            else len(working.intersection(present)))
    return prorated_window(amount, days, len(working), first, last, calendar_id, basis, weekdays=weekdays,
                           zero_confirmed=not working, freed=freed)


def department_working_dates(data, lo, hi, cache, *, allow_empty=False):
    department = data.get('department', {})
    calendar_id = department.get('operating_calendar_id')
    calendar = data.get('operating_calendars', {}).get(calendar_id)
    if calendar_id is not None:
        if not calendar or calendar.get('department_id') != data['workspace']['department_id'] or not calendar.get('active', True):
            raise ValueError('The selected department operating calendar must be active and belong to this department')
        weekend = None
    else:
        weekend = department.get('weekend_days', [4, 5])
        if not isinstance(weekend, list) or any(type(day) is not int or not 0 <= day <= 6 for day in weekend):
            raise ValueError('Department weekend days cannot be resolved')
    working = calendar_working_dates(data, calendar_id, lo, hi, cache, weekend=weekend)
    if not working and not allow_empty:
        raise ValueError('The department working-day definition has no working days in this quota window')
    return working, calendar_id


def _left(freed):
    """The share of a line's own days that another line did not take over."""
    return Fraction(*freed) if freed and freed[1] else 1


def _freed_fields(freed):
    return {'kept_days': freed[0], 'counted_days': freed[1]} if freed and freed[0] < freed[1] else {}


def prorated_window(amount, days, full_days, first, last, calendar_id, basis, *, zero_confirmed, horizon=None, weekdays=None, freed=None):
    prorated = amount
    if zero_confirmed:
        prorated = 0
    elif weekdays is None and basis != 'eligible_duty_days' and not horizon and days >= full_days and _left(freed) == 1:
        return amount, None
    elif full_days and (horizon or days < full_days or freed):
        share = Fraction(min(days, full_days), full_days)
        if horizon:
            share *= Fraction(*horizon)
        share *= _left(freed)
        prorated = min(amount, max(0, math.ceil(Fraction(str(amount)) * share)))
    return prorated, {'configured_amount': amount, 'amount': prorated, 'working_days': days,
        'full_working_days': full_days, 'starts_on': first, 'ends_on': last, 'calendar_id': calendar_id, 'rounding': 'up',
        **({'basis': basis} if basis != DEFAULT_QUOTA_PRORATION_BASIS else {}),
        **({'weekdays': weekdays} if weekdays is not None else {}),
        **({'planned_days': horizon[0], 'window_days': horizon[1]} if horizon else {}), **_freed_fields(freed)}


_VAL_MOD = None
_GEN_MOD = None


def _val():
    global _VAL_MOD
    if _VAL_MOD is None:
        from . import validation as mod
        _VAL_MOD = mod
    return _VAL_MOD


def _gen():
    global _GEN_MOD
    if _GEN_MOD is None:
        from . import generation as mod
        _GEN_MOD = mod
    return _GEN_MOD


def quota_opportunity(data, policy, pid, shift, a, b, *, subject, nominal=False, original=None, can_lead=None):
    v = _val()
    _effective_type_definition_view, participation_for = v._effective_type_definition_view, v.participation_for

    rule = policy['definition']['rule']
    participant = {'id': 'opportunity', 'person_id': pid or subject, 'start': shift['start'], 'end': shift['end'],
                   'participation': participation_for(data, pid, shift, aware(shift['start']), aware(shift['end']))
                       if pid is not None else (rule['participation'] or ['staff'])[0],
                   'overtime': rule['overtime'] == 'only' or (
                       not nominal and _effective_type_definition_view(data, shift).get('extra_cover', False)),
                   'team_lead': rule['metric'] == 'lead_turns'}
    if original and original.get('segments'):
        participant.update({k: original[k] for k in ('start', 'end', 'segments')})
    credit = quota_contribution(data, policy, pid, shift, participant, [], a, b)
    # Nominal calendar demand and session selectors are independent of a person's current offers.
    if credit and participant['overtime'] and not nominal and pid is not None:
        allocation_overtime_allowed = _gen().allocation_overtime_allowed
        if not allocation_overtime_allowed(data, shift, pid, participant={**participant, 'team_lead': False}):
            if not (can_lead and can_lead(pid, shift) and allocation_overtime_allowed(
                    data, shift, pid, participant={**participant, 'team_lead': True})):
                return None
    return credit


class InvalidQuotaPresence(ValueError):
    """Only invalid participant data can make a recorded contribution unknowable."""


def quota_contribution(data, policy, pid, shift, participant, members, a, b):
    """Shared attribution of one whole assignment to one canonical quota window.

    Returns None when not counted. Invalid planned presence raises InvalidQuotaPresence so
    callers cannot accidentally treat malformed source data as zero contribution.
    """
    ancestor_ids = _val().ancestor_ids
    rule, scope = policy['definition']['rule'], policy['definition']['scope']
    # An explicit per-bound policy counts every bound like a legacy minimum: this rota's days, plus published work and
    # the context draft across the window, so both bounds of an exact line measure the same period.
    explicit = explicit_proration(rule)
    if rule.get('comparison') in {'minimum', 'target'} or explicit:
        zone = data['organisation']['timezone']
        first, last = data['workspace']['starts_on'], data['workspace']['ends_on']
        if ((rule['comparison'] == 'minimum' or explicit)
                and shift.get('workspace_id', data['workspace']['id']) != data['workspace']['id']):
            if (shift['workspace_id'] != (data.get('context_draft') or {}).get('id')
                    and not any(source['workspace_id'] == shift['workspace_id']
                                for source in data.get('quota_context', {}).get('publications', []))):
                return None
            first, last = rule['starts_on'], rule['ends_on']
        a = max(a, local_midnight(date.fromisoformat(max(first, policy.get('starts_on') or first)), zone))
        b = min(b, local_midnight(date.fromisoformat(min(last, policy.get('ends_on') or last)), zone))
        if a >= b:
            return None
    p = participant
    if (rule['assignment_type_ids'] and shift['assignment_type_id'] not in rule['assignment_type_ids']
            or rule['participation'] and p.get('participation', 'staff') not in rule['participation']
            or rule['overtime'] == 'exclude' and p.get('overtime', False)
            or rule['overtime'] == 'only' and not p.get('overtime', False)
            or rule['metric'] == 'lead_turns' and not p.get('team_lead')
            or scope.get('service_id') and scope['service_id'] not in shift['service_ids']
            or scope.get('location_id') and scope['location_id'] not in ancestor_ids(
                safety_scope_inputs(data, scope), shift['location_id'])):
        return None
    start, end = aware(p['start']), aware(p['end'])
    if policy.get('_live_zero'):
        zone = data['organisation']['timezone']
        if policy.get('starts_on'):
            a = max(a, local_midnight(date.fromisoformat(policy['starts_on']), zone))
        if policy.get('ends_on'):
            b = min(b, local_midnight(date.fromisoformat(policy['ends_on']), zone))
        if a >= b:
            return None
    if not overlaps(a, b, start, end):
        return None
    # A duty counts whole, on the day it starts. What makes a limit stricter is read when the duty starts; what makes it
    # milder counts only when it holds for the whole duty. So a maximum counts the duty for what the person is at its start,
    # and a minimum or a target gives credit for a rank, group or skill only if it lasts through the duty. Nobody stops
    # being part of "everyone" at midnight: their minimum has the credit unless a narrower line has the duty at its start.
    # Whatever holds for the whole duty counts against a maximum too: a line for some hours, over before a night reaches
    # them, does not take that night from everyone.
    # This decides which duties count against a limit, never how large a limit given as a share is: a day of a share, for
    # every bound and every line, is one on which everything holds for the whole duty (`_throughout`).
    at_start = NOTHING if policy.get('_throughout') else PERSON if rule.get('comparison') == 'maximum' else LINES
    readings = (PERSON, NOTHING) if at_start == PERSON else (at_start,)
    if not any(scope_matches_throughout(data, scope, pid, shift, start, end, rotation_at=start, at_start=reading) for reading in readings):
        return None
    try:
        presence = presence_intervals(p)
    except ValidationError as error:
        raise InvalidQuotaPresence('Invalid planned presence for quota credit') from error
    windows = [(max(a, x), min(b, y)) for x, y in presence if overlaps(a, b, x, y)]
    definition = shift['type_snapshot']['definition']
    duty = a <= start < b
    units = definition.get('session_units', 1) if duty else 0
    if definition.get('session_unit_basis', 'fixed') == 'proportional':
        units = definition.get('session_units', 1) * union_hours(windows) / duration_hours(
            aware(shift['start']), aware(shift['end']))
    intervals = [(max(a, start), min(b, end))] if rule['metric'] == 'reserved_hours' else windows
    credits = (union_hours(windows) * definition.get(
        rule['metric'] + '_per_hour', TypeDefinition.model_fields[rule['metric'] + '_per_hour'].default)
               if rule['metric'] in {'workload_credit', 'training_credit'} else 0)
    weekends = (presence_weekends(windows, data['organisation']['timezone'], rule)
                if rule['metric'] == 'weekends' else ())
    return {'duty': duty, 'session_units': units, 'intervals': intervals,
            'presence': windows, 'credits': credits, 'weekends': weekends}


def _contributions(data, policy, pid, pairs, members, a, b):
    """Every counted contribution of (shift, participant) pairs plus per-assignment attribution."""
    metric = policy['definition']['rule']['metric']
    intervals, credits, duties, invalid = [], 0.0, set(), False
    session_units, weekends = {}, set()
    attributions = []
    for shift, p in pairs:
        try:
            contribution = quota_contribution(data, policy, pid, shift, p, members, a, b)
        except ValueError:
            invalid = True
            continue
        if contribution is None:
            continue
        if contribution['duty']:
            duties.add((shift['id'], p['id']))
        session_units[(shift['id'], p['id'])] = contribution['session_units']
        intervals.extend(contribution['intervals'])
        credits += contribution['credits']
        weekends.update(contribution['weekends'])
        if metric in {'duties', 'lead_turns'}:
            piece = 1 if contribution['duty'] else 0
        elif metric == 'session_units':
            piece = round(contribution['session_units'], 4)
        elif metric == 'weekends':
            piece = len(contribution['weekends'])
        elif metric.endswith('credit'):
            piece = round(contribution['credits'], 4)
        else:
            piece = round(union_hours(contribution['intervals']), 4)
        if piece > 0:
            attributions.append((shift['start'], shift['id'], p['id'], piece))
    contributing = tuple(
        {'shift_id': sid, 'assignment_id': aid, 'contribution': value}
        for _, sid, aid, value in sorted(attributions)
    )
    return intervals, credits, duties, invalid, session_units, weekends, contributing


def adds_to_count(metric, credit):
    """Whether one contribution (`quota_contribution`, None when not counted) adds anything to a count of this metric."""
    if credit is None:
        return False
    if metric in {'duties', 'lead_turns'}:
        return credit['duty']
    if metric == 'weekends':
        return bool(credit['weekends'])
    if metric == 'session_units':
        return credit['session_units'] > 0
    if metric.endswith('credit'):
        return credit['credits'] > 0
    return bool(credit['intervals'])


def _rota_of(data, department_id, start, end):
    """The same facts for a rota of just the days of [start, end)."""
    zone = zone_info(data['organisation']['timezone'])
    return {**data, '_participation_cache': None, 'workspace': {
        'id': '', 'department_id': department_id, 'starts_on': start.astimezone(zone).date().isoformat(),
        'ends_on': ((end - timedelta(microseconds=1)).astimezone(zone).date() + timedelta(days=1)).isoformat()}}


def counted_periods(data, policy, pid, start, end):
    """The periods of this policy, cut as the check cuts them, that meet the days of [start, end) and in which this person
    is in its department at some time: the check has no row for others."""
    found = applicable_policies({**_rota_of(data, policy['department_id'], start, end), 'policies': [policy]})
    rows = [m for m in _val().person_rows(data, 'memberships', pid) if m['department_id'] == policy['department_id']]
    return [p for p in found if any(membership_overlaps(m, p['definition']['rule']['starts_on'], p['definition']['rule']['ends_on']) for m in rows)]


def session_contributes(data, periods, pid, session, start, end):
    """Whether this person's duty in this session adds to the count of one of these `counted_periods`. As in the planning
    (`quota_opportunity`), the person's own part decides; a policy of overtime or team lead turns is asked about one."""
    shift = {**session, 'id': session.get('id', ''), 'workspace_id': '', 'start': start, 'end': end,
             'type_snapshot': {'definition': data['types'][session['assignment_type_id']].get('definition') or {}}}
    rota, scope_intervals = _rota_of(data, periods[0]['department_id'], start, end), _val().scope_intervals
    for policy in periods:
        a, b = period_bounds(policy, data['organisation']['timezone'])
        if adds_to_count(policy['definition']['rule']['metric'], quota_opportunity(rota, policy, pid, shift, a, b, subject=pid, nominal=True)):
            # The check has a row only for whom the line takes at some time in the period; a duty from before it is no proof of that.
            scope = policy['definition']['scope']
            if start < a and not duty_witness(data, scope, pid, a, b, policy['department_id']):
                continue
            # With none of the line's days or hours in the period, it has no row for anybody. The duty itself mostly has some.
            if scope_intervals(data, scope, pid, max(a, start), min(b, end)) or scope_intervals(data, scope, pid, a, b):
                return True
    return False


def _measured(metric, duties, weekends, session_units, credits, intervals):
    return (len(duties) if metric in {"duties", "lead_turns"} else len(weekends) if metric == "weekends"
            else sum(session_units.values()) if metric == "session_units"
            else credits if metric.endswith("credit") else union_hours(intervals))


ROUNDING_WORDS = {'down': 'rounded down to', 'nearest': 'rounded to', 'up': 'rounded up to'}


def rounding_words(proration, metric):
    if proration.get('status') is not None and metric is not None and metric not in WHOLE_COUNT_METRICS:
        return 'to four decimal places'
    return ROUNDING_WORDS[proration.get('rounding', 'up')]


def _kept_words(proration):
    return f"{proration['kept_days']} of {proration['counted_days']} days this rule counts"


def explicit_display(actual, proration, metric):
    """The row text under an explicit policy: the effective amount and, when prorated, the arithmetic behind it."""
    amount = proration['amount']
    text = f"{actual:g} of {'exactly ' if proration.get('workload_mode') == 'exact' else ''}{amount:g}"
    days = f"{proration['working_days']} of {proration['full_working_days']} days"
    if proration.get('planned_days') is not None:
        days += f", {proration['planned_days']} of {proration['window_days']} planned days"
    if proration.get('counted_days') is not None:
        days += f", {_kept_words(proration)}"
    if proration['status'] == 'prorated':
        raw = Fraction(proration['numerator'], proration['denominator'])
        value = str(proration['unrounded_amount'])
        if Fraction(value) != raw:
            value = str(raw)
        rounding = rounding_words(proration, metric)
        formula = f"{proration['configured_amount']:g} × {proration['working_days']} / {proration['full_working_days']}"
        if proration.get('planned_days') is not None:
            formula += f" × {proration['planned_days']} / {proration['window_days']}"
        if proration.get('counted_days') is not None:
            formula += f" × {proration['kept_days']} / {proration['counted_days']}"
        text += f" (prorated: {days}, {formula} = {value}, {rounding} {amount:g})"
    elif proration['status'] == 'zero':
        text += f" (no counted days: {days})"
    else:
        text += f" ({proration['status']}, {days})"
    return text


def _quota_line_identity(policy):
    line = policy.get('template_line')
    if line is None:
        return ('default',)
    if line.get('id'):
        return 'id', line['id']
    if type(line.get('line')) is int and line['line'] >= 0:
        return 'index', line['line']
    return None


def _quota_source_identity(policy):
    return ('fact' if policy.get('_fact_source') else 'policy'), reported_rule_id(policy)


def _matching_exact_bounds(first, second):
    definition = first['definition']
    rule = definition['rule']
    other = second['definition']
    return ({rule['comparison'], other['rule']['comparison']} == {'minimum', 'maximum'}
            and _quota_source_identity(first) == _quota_source_identity(second)
            and definition['severity'] == 'mandatory' and rule.get('overtime') == 'exclude'
            and rule.get('proration_bounds') in ('both', 'none') and rule.get('amount') is not None
            and all(rule.get(k) is None for k in ('maximum_amount', 'target_amount', 'target_strength'))
            and all(first.get(k) == second.get(k) for k in (
                'revision', 'department_id', 'starts_on', 'ends_on', '_quota_full_window', '_count_scope',
                'target_calculation'))
            and definition == {**other, 'rule': {**other['rule'], 'comparison': rule['comparison']}})


def _invalid_exact_pairs(policies):
    """Validate expanded inputs too, before any audience restriction, scaling or credit."""
    if not any(p['definition']['rule'].get('workload_mode') == 'exact' for p in policies):
        return set()
    groups = defaultdict(list)
    for policy in policies:
        rule = policy['definition']['rule']
        groups[policy['id'], _quota_line_identity(policy), counting_key(policy),
               rule['starts_on'], rule['ends_on']].append(policy)
    invalid = set()
    for group in groups.values():
        if not any(p['definition']['rule'].get('workload_mode') == 'exact' for p in group):
            continue
        if len(group) != 2 or _quota_line_identity(group[0]) is None or not _matching_exact_bounds(*group):
            invalid.update(map(id, group))
    return invalid


def evaluate_quotas(data, add, ancestor_ids, exception_for, *, policy_ids=None, line_id=None, explain=None,
                    contribution_cache=None, person_shifts=None, include_evaluation_policy=False,
                    draft_assignment_save=False):
    """Report quotas, optionally carrying the exact policy for internal solver compilation.

    Draft admission checks source completeness for the affected people and leaves allowed limits to settle.
    """
    assert not draft_assignment_save or data.get('quota_subjects') is not None
    catalogue = data['_quota_policies'] if '_quota_policies' in data else applicable_policies(data)
    context = data.get("quota_context", {})
    # Expansion can stop before a requested rule or window is reached.
    catalogue_exceeded = context.get("limit_exceeded") or len(catalogue) > MAX_ROWS
    policies = [] if catalogue_exceeded else [
        policy for policy in catalogue if (policy_ids is None or policy['id'] in policy_ids)
        and (line_id is None or (policy.get('template_line') or {}).get('id') == line_id)]
    if data.get("quota_dates"):
        # Candidate checks: only quota windows that contain the session can change; full evaluations never set this.
        lo, hi = data["quota_dates"]
        policies = [p for p in policies if p["definition"]["rule"]["starts_on"] <= hi and lo < p["definition"]["rule"]["ends_on"]]
    if not policies and not catalogue_exceeded:
        return None
    basis = BASIS
    lower_rules = [p['definition']['rule'] for p in policies if p['definition']['rule']['comparison'] != 'maximum']
    if any(r.get('proration_weekdays') or r.get('proration_basis') == 'eligible_duty_days' for r in lower_rules):
        basis = BASIS.replace(DEPARTMENT_PRORATION_TEXT,
            "Minimums and targets round up using their selected basis and proration weekdays. Maximums stay fixed.")
    elif any(r.get('proration_basis', DEFAULT_QUOTA_PRORATION_BASIS) != DEFAULT_QUOTA_PRORATION_BASIS for r in lower_rules):
        basis = BASIS.replace(DEPARTMENT_PRORATION_TEXT,
            "Minimums and targets round up using their selected basis: department days, rotation weekdays or matching session days.")
    if any(explicit_proration(p['definition']['rule']) for p in policies):
        basis = ("Count this rota, published work and the context draft once. Explicit policies scale only the "
                 "selected bounds over planned working days. Fixed bounds and full periods keep the configured amount. "
                 "No counted days gives zero for a scaled bound. Whole counts use the selected rounding, other units "
                 "use four decimal places. Commitments are outside this draft. Remaining counts all scheduled work "
                 "and shows the minimum still needed or maximum still available.")
        if any(not explicit_proration(p['definition']['rule']) for p in policies):
            basis += " Without an explicit policy, partial minimums and targets round up and maximums stay fixed."
    report = {"metric_version": METRIC_VERSION, "timezone": data["organisation"]["timezone"],
              "basis": basis, "fingerprint": data.get("fingerprint"),
              "source_state": data["workspace"]["status"], "rows": [], "complete": True,
              "source_publications": copy.deepcopy(context.get("publications", [])),
              "candidate_workspace_id": data["workspace"]["id"],
              "empty_policy_ids": []}
    if draft := data.get('context_draft'):
        report['source_draft'] = {'workspace_id': draft['id'], 'content_revision': draft['content_revision']}

    def unresolved(code, message, policy=None, person=None, *, a=None, b=None, extra=None):
        report["complete"] = False
        add(code, message, person=person, a=a, b=b, rule=policy if policy is not None else None, extra=extra)

    def stale_target(override, rule_name, *, reconfirm):
        person = override['person_id']
        person_name = data['people'][person]['display_name']
        detail = {'adjustment_id': override.get('id'), 'person_name': person_name,
                  'rule_name': rule_name, 'amount': override['amount']}
        if reconfirm:
            reason = 'The rule content changed.' if override.get('rule_fingerprints') else 'Its accepted rule content needs verification.'
            message = f'Reconfirm the target adjustment for {person_name} under “{rule_name}”. {reason}'
            detail['reconfirm_command'] = 'workspace.target_override'
        else:
            message = f'Remove the target adjustment for {person_name} under “{rule_name}”. This rule has no adjustable target for this rota.'
        report['complete'] = False
        add('TARGET_OVERRIDE_STALE', message, person=person, rule=override['policy_id'], extra=detail)

    if catalogue_exceeded or len({p['id'] for p in policies}) > data.get("quota_policy_limit", MAX_POLICIES):
        unresolved("QUOTA_SCOPE_LIMIT", "This rota has too many limits and counting periods to check, so it stays undecided. " + FEWER_ROWS)
        return report
    if context.get("complete") is not True:
        unresolved("QUOTA_CONTEXT_MISSING", "The complete quota block was not loaded; compliance is unresolved")
        return report
    try:
        context_start, context_end = aware(context["start"]), aware(context["end"])
        if context_start >= context_end:
            raise ValueError("Non-positive quota context")
    except (KeyError, ValueError, TypeError, AttributeError):
        unresolved("QUOTA_CONTEXT_MISSING", "Quota source boundaries are missing or invalid; compliance is unresolved")
        return report
    participant_count = data.get('_quota_participant_count')
    if participant_count is None:
        participant_count = sum(len(s["participants"]) for s in data["shifts"])
    if len(data["shifts"]) > MAX_SHIFTS or participant_count > MAX_PARTICIPANTS:
        unresolved("QUOTA_SCOPE_LIMIT", "Quota source exceeds 10,000 sessions or 40,000 participants; narrow or separately reconcile the scope")
        return report
    from .generation_scope import planning_population_people
    planning_people = planning_population_people(data)
    overrides = {(row['policy_id'], row['person_id']): row
                 for row in reversed(data['workspace'].get('target_overrides') or ())}
    legacy_as_issued = report['source_state'] in {'submitted', 'approved', 'published', 'superseded'}
    requested = data.get('quota_subjects')
    requested = None if requested is None else set(requested)
    dept = data["workspace"]["department_id"]
    subject_context_budget = [MAX_SUBJECT_CONTEXTS]
    data = {**data, '_quota_subject_context_budget': subject_context_budget, '_quota_witness_cache': {}}
    proration_cache = data.get('_quota_cache', {})
    if person_shifts is None:
        person_shifts = data.get('_quota_person_shifts')
    by_person = defaultdict(list)
    closure_policies = active_absence_closure_policies(data)
    if person_shifts is None:
        for shift in data["shifts"]:
            if not counts_in_workload_targets(data, shift, policies=closure_policies) or data["types"][shift["assignment_type_id"]]["department_id"] != dept:
                continue
            for participant in shift["participants"]:
                if requested is None or participant["person_id"] in requested:
                    by_person[participant["person_id"]].append((shift, participant))
    else:
        for pid in requested:
            by_person[pid] = [(shift, p) for shift in person_shifts(pid)
                              if data['types'][shift['assignment_type_id']]['department_id'] == dept
                              for p in shift['participants'] if p['person_id'] == pid]
    from .validation import category_scope_ids, named_people, scope_intervals
    quality_measurements = {}
    measure_quality = not include_evaluation_policy and data.get('quota_subjects') is None
    deferred_rows = 0
    invalid_pairs = _invalid_exact_pairs(policies)
    fixed_people = None
    for policy in sorted(policies, key=lambda p: p["id"]):
        data.get('_check_budget', lambda: None)()
        source_kind, reported_id = _quota_source_identity(policy)
        policy_id = policy["id"] if data.get('_quota_evaluation_ids') else reported_id
        rule, scope = policy["definition"]["rule"], policy["definition"]["scope"]
        quality = policy.get('_apply_quality') if measure_quality else None
        quality_key = _quality_key(quality, rule['metric']) if quality is not None else None
        try:
            a, b = period_bounds(policy, report["timezone"])
            needed_start, needed_end = quota_context_bounds(policy, report["timezone"], effective=(a, b))
        except ValueError:
            unresolved("QUOTA_TIME_AMBIGUOUS", "The quota block has an ambiguous or nonexistent local-midnight boundary", policy)
            continue
        if context_start > needed_start or context_end < needed_end:
            unresolved("QUOTA_CONTEXT_MISSING", "The complete configured quota interval was not loaded", policy)
            continue
        competing = explicit_proration(rule) and (
            rule.get('prorate_department_days') or rule.get('target_calculation') is not None
            or policy.get('target_calculation') is not None)
        if competing or id(policy) in invalid_pairs:
            line = policy.get('template_line') or {}
            unresolved('QUOTA_PRORATION_UNRESOLVED',
                       'The quota bound conflicts with a separate target calculation' if competing else
                       'An exact workload needs matching mandatory minimum and maximum regular amounts',
                       policy, a=a, b=b, extra={
                           'reason': 'competing_target_calculation' if competing else 'inconsistent_exact_pair',
                           'starts_on': rule['starts_on'], 'ends_on': rule['ends_on'],
                           'line': line.get('line'), 'line_id': line.get('id'),
                           'proration_basis': rule.get('proration_basis', DEFAULT_QUOTA_PRORATION_BASIS)})
            continue
        # Cache individual witnesses across assignment-only trials. A bounded check can stop mid-audience;
        # only the people whose checks finished can be reused by a later report.
        cache_key = (id(scope), rule["starts_on"], rule["ends_on"])
        known = proration_cache.get(cache_key)
        if known is not None and known[0] is scope:
            members, eligible, witnesses = known[1:]
        else:
            categories = category_scope_ids(scope)
            members = [m for m in data["memberships"] if m["department_id"] == dept
                       and membership_overlaps(m, rule["starts_on"], rule["ends_on"])
                       and (not categories or m["category_id"] in categories)]
            named = named_people(scope)
            eligible = {m["person_id"] for m in members if named is None or m["person_id"] in named}
            witnesses = {}
            proration_cache[cache_key] = (scope, members, eligible, witnesses)
        audience = eligible if requested is None else eligible & requested
        if rule.get('exclude_fixed_schedule'):
            if fixed_people is None:
                fixed_people = fixed_schedule_people(data)
            audience = audience - fixed_people
        if planning_people is not None and rule["comparison"] in {"minimum", "target"}:
            audience = audience & planning_people
        try:
            for pid in sorted(audience):
                if pid not in witnesses:
                    witnesses[pid] = bool(scope_intervals(data, scope, pid, a, b)) and duty_witness(
                        data, scope, pid, a, b, dept, budget=subject_context_budget)
        except ScopeContextLimit:
            unresolved('QUOTA_SCOPE_LIMIT', 'Clinic-scoped quota conditions exceed the bounded scope check; '
                       'narrow the rule scope or separately reconcile this quota before claiming compliance', policy)
            if subject_context_budget[0] <= 0:
                return report
            continue
        subjects = {pid for pid in audience if witnesses[pid]}
        if len(subjects) > MAX_SUBJECTS or deferred_rows + len(report["rows"]) + len(subjects) > MAX_ROWS:
            unresolved("QUOTA_SCOPE_LIMIT", f"This limit could not be checked: at most {MAX_SUBJECTS:,} people for one limit, and {MAX_ROWS:,} results (people × counting periods) for one rota. " + FEWER_ROWS, policy)
            continue
        if not subjects:
            report["empty_policy_ids"].append(policy_id)
            if quality_key is not None:
                quality_measurements.setdefault(quality_key, {
                    **quality, 'metric': rule['metric'], 'worst_deficit': 0.0, 'worst_row': None})
            continue
        rule_fingerprint = policy.get('_target_rule_fingerprint')
        person_predicate = has_session_lines(policy.get('_count_scope', scope).get('conditions'), {'person_ids'})
        bound = None
        for pid in sorted(subjects):
            data.get('_check_budget', lambda: None)()
            # Assignment-only trial cache: targets, exceptions, bounds and report completeness stay fresh below.
            signature = (a, b, tuple((id(s), repr(p)) for s, p in by_person[pid])) if contribution_cache is not None else None
            known = contribution_cache.get((id(policy), pid)) if contribution_cache is not None else None
            if known is not None and known[0] is policy and known[1] == signature:
                intervals, credits, duties, invalid, session_units, weekends, contributing = known[3]
            else:
                intervals, credits, duties, invalid, session_units, weekends, contributing = _contributions(
                    data, policy, pid, by_person[pid], members, a, b)
                if contribution_cache is not None:
                    contribution_cache[id(policy), pid] = (policy, signature, tuple(s for s, _ in by_person[pid]),
                        (intervals, credits, duties, invalid, session_units, weekends, contributing))
            metric, comparison, amount = rule["metric"], rule["comparison"], rule["amount"]
            calculation = None
            if rule.get('prorate_department_days'):
                full_start, full_end = policy.get('_quota_full_window') or (rule['starts_on'], rule['ends_on'])
                full_days = (date.fromisoformat(full_end) - date.fromisoformat(full_start)).days
                raw = amount * full_days / rule['reference_days']
                amount = rounded_quota_amount(raw, rule['rounding'], metric)
                calculation = {'default_amount': rule['amount'], 'reference_days': rule['reference_days'],
                               'department_days': full_days, 'unrounded_amount': round(raw, 4), 'rounding': rule['rounding'],
                               'calculated_amount': amount, 'rule_fingerprint': rule_fingerprint}
            override = overrides.get((policy['id'], pid)) if calculation and comparison == 'target' else None
            fingerprints = (override or {}).get('rule_fingerprints') or ()
            stale_override = bool(override and (fingerprints or not legacy_as_issued)
                                  and rule_fingerprint not in fingerprints)
            person_name = data['people'][pid]['display_name']
            if stale_override:
                stale_target(override, policy['name'], reconfirm=True)
                calculation['override_stale'] = True
            proration = None
            try:
                if override:
                    amount = override['amount']
                    calculation.update(override_amount=amount, override_reason=override['reason'])
                else:
                    amount, proration = window_proration(data, policy, pid, amount, proration_cache, subject_context_budget)
            except ScopeContextLimit:
                unresolved('QUOTA_SCOPE_LIMIT', 'Quota proration exceeds the bounded condition scope; narrow or reconcile this quota', policy)
                if subject_context_budget[0] <= 0:
                    return report
                continue
            except ValueError as error:
                full_start, full_end = policy.get('_quota_full_window') or (rule['starts_on'], rule['ends_on'])
                tline = policy.get('template_line') or {}
                err_ctx = error.context if isinstance(error, ProrationUnresolvedError) else {}
                detail = {
                    'starts_on': err_ctx.get('starts_on', rule['starts_on']),
                    'ends_on': err_ctx.get('ends_on', rule['ends_on']),
                    'full_starts_on': err_ctx.get('full_starts_on', full_start),
                    'full_ends_on': err_ctx.get('full_ends_on', full_end),
                    'policy_revision': policy.get('revision'),
                    'source_kind': source_kind,
                    'line_id': tline.get('id'),
                    'line': tline.get('line'),
                    'slot': tline.get('slot'),
                    'comparison': comparison,
                    'metric': metric,
                    'configured_amount': rule['amount'],
                    'proration_basis': rule.get('proration_basis', DEFAULT_QUOTA_PRORATION_BASIS),
                    'proration_weekdays': rule.get('proration_weekdays'),
                    'planned_days': err_ctx.get('planned_days'),
                    'window_days': err_ctx.get('window_days'),
                    'present_days': err_ctx.get('present_days'),
                    'eligible_days': err_ctx.get('eligible_days'),
                    'reason': error.reason if isinstance(error, ProrationUnresolvedError) else 'proration_error',
                }
                help_text = (f'. So the share of “{policy["name"]}” for {person_name} cannot be worked out. Plan the missing duties in these '
                             'dates, or choose other “Days counted for partial periods” in the rule.' if isinstance(error, ProrationUnresolvedError) else '')
                unresolved('QUOTA_PRORATION_UNRESOLVED', f'{error}{help_text}', policy, pid, a=a, b=b, extra=detail)
                continue
            counted = policy
            if comparison == 'maximum' and proration and proration.get('status') == 'zero':
                # A line with no day of the period has no part in it: only a duty that is its own throughout is too many.
                counted = {**policy, '_throughout': True}
                intervals, credits, duties, invalid, session_units, weekends, contributing = _contributions(
                    data, counted, pid, by_person[pid], members, a, b)
            if not invalid and draft_assignment_save and defer_draft_assignment_rule(policy['definition'], quota_amount=amount):
                # Scope, proration and malformed-presence refusals still belong to admission.
                deferred_rows += 1
                continue
            actual = _measured(metric, duties, weekends, session_units, credits, intervals)
            if proration and proration.get('status') is not None:
                # Outside the planning population only the cap applies.
                if comparison == 'maximum' and planning_people is not None and pid not in planning_people:
                    proration.pop('effective_minimum', None)
                    proration.pop('workload_mode', None)
                current = data['workspace']['id']
                outside = [(shift, p) for shift, p in by_person[pid] if shift.get('workspace_id', current) != current]
                fixed = _contributions(data, counted, pid, outside, members, a, b)
                commitments = round(_measured(metric, fixed[2], fixed[5], fixed[4], fixed[1], fixed[0]), 4)
                proration.update(commitments=commitments, remaining=round(max(0, amount - actual), 4))
            delta = actual - amount
            state = "met"
            if invalid:
                state = "unresolved"
                unresolved("QUOTA_PRESENCE_INVALID", "A counted duty has invalid planned-presence data; quota compliance is unresolved", policy, pid, a=a, b=b)
            elif stale_override:
                state = "unresolved"
            elif delta > 1e-9 and comparison in {"maximum", "target"}:
                state = "above_" + comparison
            elif delta < -1e-9 and comparison in {"minimum", "target"}:
                state = "below_" + comparison
            exc = exception_for(data, policy, pid, a, b) if state not in {"met", "unresolved"} else None
            row = {"policy_id": policy_id, "policy_revision": policy["revision"], "policy_name": policy["name"],
                   "person_id": pid, "display_name": person_name,
                   "starts_on": rule["starts_on"], "ends_on": rule["ends_on"], "metric": metric,
                   "comparison": comparison, "amount": amount, "actual": round(actual, 4),
                   "difference": round(delta, 4), "status": "excepted" if exc else state,
                   "severity": policy["definition"]["severity"], "strength": policy["definition"].get("strength", "medium"),
                   "balance_between_people": policy["definition"].get("balance_between_people", True),
                   "overtime": rule["overtime"],
                   "assignment_type_ids": list(rule["assignment_type_ids"]), "participation": list(rule["participation"]),
                   # Which lists it was read with is no part of a report.
                   "scope": {key: value for key, value in policy.get('_count_scope', scope).items() if key != '_current_safety_scope'},
                   "exception_id": exc["id"] if exc else None,
                   "line": (policy.get("template_line") or {}).get("line"), "line_id": (policy.get("template_line") or {}).get("id"),
                   "slot": (policy.get("template_line") or {}).get("slot"),
                   **({'count_bucket': policy['count_bucket']} if 'count_bucket' in policy else {})}
            if quality_key is not None and (deficit := quota_row_deficit(row)) is not None:
                prior = quality_measurements.get(quality_key)
                if prior is None or prior['worst_row'] is None or deficit > prior['worst_deficit']:
                    quality_measurements[quality_key] = {**quality, 'metric': metric, 'worst_deficit': deficit,
                        'worst_row': {key: row.get(key) for key in
                                      ('person_id', 'starts_on', 'ends_on', 'comparison', 'count_bucket')}}
            if include_evaluation_policy:
                row['_evaluation_policy'] = counted
            report["rows"].append(row)
            row['display'] = f"{row['actual']:g} of {amount:g}"
            if proration and proration.get('status') is not None:
                row['proration'] = proration
                row['display'] = explicit_display(row['actual'], proration, metric)
            elif proration:
                row['proration'] = proration
                days = f"{proration['working_days']} of {proration['full_working_days']} days"
                if proration.get('basis') == 'eligible_duty_days':
                    days = f"{proration['working_days']} of {proration['full_working_days']} eligible duty days"
                elif 'planned_days' in proration:
                    days = f"{proration['working_days']} of {proration['full_working_days']} matching session days"
                if 'planned_days' in proration:
                    days += f", {proration['planned_days']} of {proration['window_days']} planned days"
                if 'weekdays' in proration:
                    days += ' on selected weekdays'
                if proration.get('counted_days') is not None:
                    days += f", {_kept_words(proration)}"
                if not proration['full_working_days'] and amount == proration['configured_amount']:
                    row['display'] += f" ({days}, configured amount retained)"
                elif ('weekdays' in proration or proration.get('basis') == 'eligible_duty_days') and amount == proration['configured_amount']:
                    row['display'] += f" ({days})"
                else:
                    row['display'] += f" (prorated: {days})"
            if calculation is not None:
                row['target_calculation'] = calculation
            if comparison == 'target' or state not in {"met", "unresolved"}:
                if bound is None or person_predicate:
                    bound = quota_bound(policy, pid if person_predicate else None)
                if (comparison == 'target' or include_evaluation_policy) and state != 'unresolved':
                    row['quota_bound'] = bound
            if state not in {"met", "unresolved"}:
                code = "RULE_EXCEPTION" if exc else QUOTA_DEVIATION_CODES[state]
                affected_shift_ids = list(dict.fromkeys(item['shift_id'] for item in contributing))
                single_shift = affected_shift_ids[0] if not exc and len(affected_shift_ids) == 1 else None
                overridden = False
                if (state == 'above_maximum' and not exc and row["severity"] == "mandatory"):
                    from packages.contracts.schemas import safety_rule
                    if not safety_rule(policy['definition']):
                        from .assignment_override import limit_excuse
                        excused = limit_excuse(data, policy, code, data.get('_overlap_pairs') or ())
                        unoverridden_pairs = [(s_row, p_row) for s_row, p_row in by_person[pid]
                                              if not excused(s_row['id'], p_row)]
                        if len(unoverridden_pairs) < len(by_person[pid]):
                            base_contrib = _contributions(data, counted, pid, unoverridden_pairs, members, a, b)
                            base_actual = _measured(metric, base_contrib[2], base_contrib[5],
                                                    base_contrib[4], base_contrib[1], base_contrib[0])
                            overridden = base_actual <= amount + 1e-9
                severity = "warning" if exc or overridden or comparison == "target" or row["severity"] == "advisory" else "error"
                add(code, "Approved full-block quota exception applies" if exc else policy["name"],
                    shift=single_shift, person=pid, a=a, b=b, severity=severity, rule=policy, extra={
                        "actual": row["actual"], "amount": amount, "metric": metric,
                        "comparison": comparison, "difference": row["difference"], "exception_id": row["exception_id"],
                        'display': row['display'], **({'proration': proration} if proration else {}),
                        'rule_severity': row['severity'], 'rule_strength': row['strength'],
                        'quota_bound': bound,
                        'affected_shift_ids': affected_shift_ids,
                        'contributing_assignments': [dict(item) for item in contributing],
                        **({'override_applied': True} if overridden else {}),
                        **({'slot': row['slot']} if row['slot'] is not None else {}),
                        **({'count_bucket': row['count_bucket']} if 'count_bucket' in row else {}),
                        # Keep each line's observation when the validator groups the visible issue.
                        **({"line": row["line"]} if row["line"] is not None else {})},
                    **({'explanation': explain(policy, pid, a, b, amount, state=state, actual=row['actual'], proration=proration)}
                       if explain is not None and not exc else {}))
    if overrides and policy_ids is None and line_id is None and data.get('quota_subjects') is None and not data.get('quota_dates'):
        # Scoped checks cannot establish that every applicable copy was examined.
        source_ids = {p['id']: p['_source_policy_id'] for p in policies if p.get('_source_policy_id')}
        used, unused, policy_names = set(), {}, {}
        for row in report['rows']:
            policy_id = source_ids.get(row['policy_id'], row['policy_id'])
            policy_names.setdefault(policy_id, row['policy_name'])
            key = policy_id, row['person_id']
            if key not in overrides:
                continue
            if 'override_amount' in row.get('target_calculation', {}):
                used.add(key)
            else:
                unused.setdefault(key, row['policy_name'])
        for key, override in overrides.items():
            policy_id, person = key
            if key in used or policy_id not in policy_names or person not in data['people']:
                continue
            if planning_people is not None and person not in planning_people:
                continue
            if legacy_as_issued and not override.get('rule_fingerprints'):
                continue
            stale_target(override, unused.get(key, policy_names[policy_id]), reconfirm=False)
    # A template's default copy may match nobody while its per-person lines do.
    counted = {r["policy_id"] for r in report["rows"]}
    report["empty_policy_ids"] = [i for i in report["empty_policy_ids"] if i not in counted]
    report["rows"].sort(key=lambda row: (row["display_name"].casefold(), row["person_id"], row["policy_id"], counting_key(row)))
    if quality_measurements:
        report['_allocation_quality_measurements'] = list(quality_measurements.values())
    return report


def project_report(report, person_id=None):
    """Personal exports never expose other people or cross-workspace source IDs."""
    if report.get("metric_version") not in {"block-quota-v1", "block-quota-v2", "block-quota-v3", "block-quota-v4", "block-quota-v5", METRIC_VERSION}:
        raise ValueError("Unsupported quota report version")
    result = {k: v for k, v in report.items() if k != '_allocation_quality_measurements'}
    if person_id:
        result["rows"] = [row for row in report["rows"] if row["person_id"] == person_id]
        result.pop("source_publications", None)
        result.pop("source_draft", None)
        result.pop("empty_policy_ids", None)
    result = copy.deepcopy(result)
    if person_id:
        for row in result['rows']:
            row.get('target_calculation', {}).pop('override_reason', None)
            if not personal_scope_visible(row.get('scope') or {}, person_id):
                row.pop('scope', None)
            if bucket := row.pop('count_bucket', None):
                if visible := personal_count_bucket(bucket):
                    row['count_bucket'] = visible
    return result


def quota_csv(report, publication_id, sequence):
    from .reports import CsvWriter
    writer = CsvWriter()
    columns = ["policy_id", "policy_revision", "policy_name", "person_id", "display_name", "starts_on", "ends_on",
               "metric", "comparison", "amount", "actual", "difference", "status", "severity", "overtime",
               "assignment_type_ids", "participation", "scope", "exception_id"]
    if any('count_bucket' in row for row in report['rows']):
        columns.append('count_bucket')
    note = [report['rules_note']] if report.get('rules_note') else []
    calculation_columns = ['default_amount', 'reference_days', 'department_days', 'calculated_amount', 'rounding', 'override_amount', 'override_reason']
    # Explicit-policy provenance, the same values the row and its finding carry; absent rows keep the legacy columns.
    explicit = any((row.get('proration') or {}).get('status') is not None for row in report['rows'])
    proration_columns = EXPLICIT_PRORATION_COLUMNS if explicit else ()
    writer.row(["publication_id", "publication_sequence", "metric_version", "timezone", "basis", "complete", *columns, *calculation_columns,
                *(f'proration_{k}' for k in proration_columns), *(['rules_note'] if note else [])])
    for row in report["rows"]:
        proration = row.get('proration') or {}
        writer.row([publication_id, sequence, report["metric_version"], report["timezone"], report["basis"], report["complete"],
                    *[row.get(k, '') for k in columns], *[row.get('target_calculation', {}).get(k, '') for k in calculation_columns],
                    *(_csv_proration(proration, k) for k in proration_columns), *note])
    return writer.take()


EXPLICIT_PRORATION_COLUMNS = ('status', 'workload_mode', 'bounds', 'basis', 'weekdays', 'calendar_id',
                              'configured_amount', 'working_days', 'full_working_days', 'kept_days', 'counted_days',
                              'numerator', 'denominator', 'unrounded_amount', 'rounding', 'amount', 'effective_minimum',
                              'effective_maximum', 'commitments', 'remaining', 'eligible_dates', 'excluded_dates',
                              'starts_on', 'ends_on')


def _csv_proration(proration, key):
    if proration.get('status') is None:
        return ''
    if key == 'basis':
        return proration.get('basis') or DEFAULT_QUOTA_PRORATION_BASIS
    if proration.get(key) is None:
        return ''
    if key in ('eligible_dates', 'weekdays'):
        return ' '.join(map(str, proration[key]))
    if key == 'excluded_dates':
        return ' '.join(f"{item['date']}:{item['reason']}" for item in proration[key])
    return proration[key]

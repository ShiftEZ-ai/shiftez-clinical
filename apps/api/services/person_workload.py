"""Person workload from effective departmental publications and shared scheduled metrics."""

from packages.domain.recurrence import inactive
from collections import defaultdict
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import record
from apps.api.snapshots import domain_snapshot, inactive_series_shift_ids, project_series_shifts, workspace_shifts
from packages.contracts.schemas import ConsecutiveWeekends, TIGHT_TURNAROUND_DEFAULT_HOURS
from packages.domain.conditions import active_rules, change_points, scope_tree, selector_sources, with_tags, scope_matches_throughout
from packages.domain.fairness import local_day, offered_amounts
from packages.domain.overlap import overlap_dates
from packages.domain.quotas import applicable_policies, evaluate_quotas, project_report, quota_context_bounds, quota_contribution
from packages.domain.reports import workload
from packages.domain.time import aware, duration_hours, local_midnight, now, overlaps, union_hours
from packages.domain.weekends import participant_weekends
from packages.domain.validation import (
    _policy_scope_key, ancestor_ids, evaluate, exception_for, index_person_rows, person_scope_ids,
    within_dates, workload_day_runs, workload_predecessors, workload_selected, workload_windows,
)
from .common import local_date_span, scoped
from .fairness import READERS, department_data, period_records, viewer
from .person_record import require_person
from .planning import adjusted_rules
from .schedule import (acknowledged, counted_publications, counted_with_archived, current_publications, in_force_shifts,
                       planned_publication_interval, until, window)
from apps.api.services.common import neutral_rota_name


TIGHT_TURNAROUND_MARGIN_HOURS = 2.0
TURNAROUND_CONTEXT_DAYS = 31


def tight_turnaround_threshold(min_rest_hours: float | None = None) -> float:
    """Legal rest gaps at or below this threshold read as tight turnarounds without relaxing any rule."""
    if min_rest_hours is None:
        return TIGHT_TURNAROUND_DEFAULT_HOURS
    return max(TIGHT_TURNAROUND_DEFAULT_HOURS, float(min_rest_hours) + TIGHT_TURNAROUND_MARGIN_HOURS)


def department_min_rest_hours(db, department_id: str) -> float | None:
    """Strictest active minimum-rest rule in this department, across direct and catalogue rules."""
    hours = []
    for definition in db.scalars(select(m.Policy.definition).where(
            m.Policy.department_id == department_id, m.Policy.status == 'active')):
        rule = (definition or {}).get('rule') or {}
        if rule.get('kind') == 'min_rest' and isinstance(rule.get('hours'), (int, float)):
            hours.append(float(rule['hours']))
        elif rule.get('kind') == 'catalogue' and rule.get('id') in {'duty_spacing', 'rest_between_duties'}:
            for line in rule.get('lines') or ():
                val = ((line.get('numbers') or {}).get('min') or {}).get('value')
                if isinstance(val, (int, float)):
                    hours.append(float(val))
    return max(hours) if hours else None


def own_published_duties(db, department_id: str, person_id: str, start: date, end: date, zone: str) -> list[dict]:
    """One person's own published duties that count (`schedule.counted_publications`) and overlap [start, end) in this
    department: withdrawn ones and those of a rota nobody worked are no rest before or after another duty."""
    lo, hi = local_date_span(start, end, zone)
    reach = start - timedelta(days=3) if start > date.min + timedelta(days=3) else None  # a duty begun before the window
    counted = {pub.workspace_id: until(pub) for pub in counted_publications(db, [department_id], reach, end, light=True)}
    query = (
        select(
            m.Assignment.id,
            m.Assignment.shift_id,
            m.Assignment.start,
            m.Assignment.end,
            m.Assignment.overtime,
            m.Shift.start.label('shift_start'),
            m.Shift.workspace_id,
        )
        .join(m.Shift, m.Shift.id == m.Assignment.shift_id)
        .where(
            m.Shift.workspace_id.in_(list(counted)),
            m.Shift.cancelled.is_(False),
            m.Assignment.person_id == person_id,
            m.Assignment.start < hi,
            m.Assignment.end > lo,
        )
    )
    inactive_ids = inactive_series_shift_ids(db, query.with_only_columns(m.Shift.id, maintain_column_froms=True))
    if inactive_ids:
        query = query.where(m.Shift.id.not_in(inactive_ids))
    duties = []
    for aid, sid, a_start, a_end, overtime, shift_start, workspace_id in db.execute(
            query.order_by(m.Assignment.start, m.Assignment.id)):
        if aware(shift_start) >= local_midnight(counted[workspace_id], zone):
            continue
        duties.append({
            'id': aid,
            'shift_id': sid,
            'start': aware(a_start),
            'end': aware(a_end),
            'overtime': bool(overtime),
        })
    return duties


def duty_turnarounds(duties, zone: str, *, tight_threshold_hours: float = TIGHT_TURNAROUND_DEFAULT_HOURS) -> dict[str, dict]:
    """Exact adjacent rest-hour gaps and consecutive-duty streak lengths using shared domain helpers.

    Pure function: never mutates caller duty records.
    """
    selected = sorted(
        (
            ({'id': str(d['id'])}, {'overtime': bool(d.get('overtime', False))}, aware(d['start']), aware(d['end']))
            for d in duties
        ),
        key=lambda row: (row[2], row[3], row[0]['id']),
    )
    if not selected:
        return {}
    before_hours: dict[str, float] = {}
    for previous, current in workload_predecessors(selected):
        before_hours[current[0]['id']] = round(max(0.0, duration_hours(previous[3], current[2])), 2)
    after_hours: dict[str, float] = {}
    for index in range(len(selected) - 1):
        current, following = selected[index], selected[index + 1]
        after_hours[current[0]['id']] = round(max(0.0, duration_hours(current[3], following[2])), 2)
    day_streak: dict[date, int] = {}
    for run in workload_day_runs(selected, zone):
        length = len(run)
        for day in run:
            day_streak[day] = length
    tz = ZoneInfo(zone)
    result: dict[str, dict] = {}
    for shift_stub, _, start_dt, _ in selected:
        did = shift_stub['id']
        rest_before = before_hours.get(did)
        rest_after = after_hours.get(did)
        streak = day_streak.get(start_dt.astimezone(tz).date(), 1)
        tight = any(gap is not None and gap <= tight_threshold_hours for gap in (rest_before, rest_after))
        result[did] = {
            'rest_before_hours': rest_before,
            'rest_after_hours': rest_after,
            'consecutive_duty_days': streak,
            'tight_turnaround': tight,
        }
    return result


def turnaround_for_candidate(
    own_duties,
    zone: str,
    start,
    end,
    *,
    exclude_ids=(),
    candidate_id: str = '__candidate__',
    tight_threshold_hours: float = TIGHT_TURNAROUND_DEFAULT_HOURS,
) -> dict:
    """Compute a viewer's resulting rest gaps and streak if they take a candidate duty (dropping any excluded duties)."""
    excluded = set(exclude_ids)
    combined = [d for d in own_duties if str(d['id']) not in excluded]
    combined.append({'id': candidate_id, 'start': aware(start), 'end': aware(end), 'overtime': False})
    return duty_turnarounds(combined, zone, tight_threshold_hours=tight_threshold_hours)[candidate_id]


def _period_data(data, first, last):
    return {**data, 'workspace': {**data['workspace'], 'starts_on': first.isoformat(), 'ends_on': last.isoformat()}}


def _applies_during(data, policy, person_id, a, b):
    zone = data['organisation']['timezone']
    sources = [policy, *selector_sources(data['policies'], scope_tree(policy['definition']['scope']))]
    points = sorted(set(change_points(data, person_id, a, b)) | {
        point for source in sources for field in ('starts_on', 'ends_on') if source.get(field)
        if a < (point := local_midnight(date.fromisoformat(source[field]), zone)) < b})
    return any(within_dates(policy, lo, hi, data['organisation']['timezone'])
               and scope_matches_throughout(data, policy['definition']['scope'], person_id, None, lo, hi)
               for lo, hi in zip(points, points[1:] + [b]))


def _totals(data, person_id, first, last):
    zone = data['organisation']['timezone']
    a, b = local_midnight(first, zone), local_midnight(last, zone)
    snapshot = {'shifts': data['shifts'], 'people': data['people'], 'workspace': data['workspace'],
                'timezone': zone, 'metric_version': 'scheduled-v2',
                'input_revision': data['organisation']['input_revision'],
                'availability_revision': data['organisation']['availability_revision']}
    rows = workload(snapshot, person_id, a, b)['rows']
    row = rows[0] if rows else {}
    policy = {'definition': {'scope': {}, 'rule': {'metric': 'session_units', 'assignment_type_ids': [],
                                                'participation': [], 'overtime': 'include'}}}
    units = 0.0
    for shift in data['shifts']:
        if inactive(shift):
            continue
        for participant in shift['participants']:
            if participant['person_id'] == person_id:
                contribution = quota_contribution(data, policy, person_id, shift, participant, [], a, b)
                if contribution:
                    units += contribution['session_units']
    return {'duties': row.get('assignments', 0), 'hours': row.get('scheduled_hours', 0),
            'reserved_hours': row.get('reserved_hours', 0), 'session_units': round(units, 4),
            'overtime_duties': row.get('planned_overtime_assignments', 0),
            'overtime_hours': row.get('planned_overtime_hours', 0),
            'overtime_offered_hours': offered_amounts(data, first, last, people=[person_id]).get(person_id, 0.0),
            'lead_turns': row.get('lead_turns', 0),
            'nights': None}


def _weekends(data, person_id, first, last):
    data = {**data, 'policies': active_rules(data['policies'], context=data)}
    zone = data['organisation']['timezone']
    a, b = local_midnight(first, zone), local_midnight(last, zone)
    definitions = set()
    defaults = ConsecutiveWeekends(kind='max_consecutive_weekends')
    for policy in data['policies']:
        rule = policy['definition']['rule']
        if (rule['kind'] == 'max_consecutive_weekends' or rule.get('metric') == 'weekends') and (
                _applies_during(data, policy, person_id, a, b)):
            definitions.add((rule.get('weekend_start', defaults.weekend_start), rule.get('weekend_days', defaults.weekend_days)))
    definitions = definitions or {(defaults.weekend_start, defaults.weekend_days)}
    worked = [p for shift in data['shifts'] if not inactive(shift)
              for p in shift['participants'] if p['person_id'] == person_id and first <= local_day(p['start'], zone) < last]
    return [{'weekend_start': start, 'weekend_days': length,
             'value': len(set().union(*(participant_weekends(p, zone, {'weekend_start': start, 'weekend_days': length})
                                        for p in worked)))}
            for start, length in sorted(definitions)]


def _limit_usage(data, policy, person_id, entries, a, b):
    if not _applies_during(data, policy, person_id, a, b):
        return
    rule = policy['definition']['rule']
    zone = data['organisation']['timezone']
    week_start = data['organisation']['week_start']
    selected, _ = workload_selected(data, policy, person_id, entries)
    windows = workload_windows(a, b, rule, zone, week_start) | {pair for _, _, c, d in selected
               for pair in workload_windows(c, d, rule, zone, week_start) if overlaps(a, b, *pair)}
    for start, end in sorted(windows):
        if not _applies_during(data, policy, person_id, start, end):
            continue
        if rule['kind'] == 'max_hours':
            yield start, end, None, union_hours([(max(start, c), min(end, d)) for _, _, c, d in selected
                                                 if overlaps(start, end, c, d)])
        else:
            groups = defaultdict(set)
            group_by = rule.get('group_by', 'all')
            for shift, participant, c, _ in selected:
                if start <= c < end:
                    key = (participant.get('supervisor_person_id') if group_by == 'supervisor' else
                           c.astimezone(ZoneInfo(zone)).weekday() if group_by == 'weekday' else None)
                    groups[key].add(shift['id'])
            for group, duties in groups.items():
                yield start, end, group, len(duties)
            if not groups:
                yield start, end, None, 0


def _limits(data, person_id, first, last):
    """Show the actual canonical limit windows; never scale a weekly ceiling to the displayed period."""
    data = {**data, 'policies': active_rules(data['policies'], context=data)}
    zone, result = data['organisation']['timezone'], []
    a, b = local_midnight(first, zone), local_midnight(last, zone)
    entries = [(s, p, aware(p['start']), aware(p['end'])) for s in data['shifts'] if not inactive(s)
               for p in s['participants'] if p['person_id'] == person_id]
    # Selector sources and rule adjustments can differ between periods.
    usage = {}
    for policy in data['policies']:
        rule = policy['definition']['rule']
        if rule['kind'] not in {'max_hours', 'max_duties'}:
            continue
        people = person_scope_ids(policy['definition']['scope'])
        if people and person_id not in people:
            continue
        key = (_policy_scope_key(policy), rule['kind'], rule.get('window'), rule.get('window_days'),
               rule.get('group_by', 'all'), rule.get('include_overtime', True))
        if key not in usage:
            usage[key] = list(_limit_usage(data, policy, person_id, entries, a, b))
        for start, end, group, actual in usage[key]:
            result.append({'policy_id': policy['id'], 'policy_revision': policy['revision'],
                           'policy_name': policy['name'], 'kind': rule['kind'],
                           'severity': policy['definition']['severity'],
                           'strength': policy['definition'].get('strength', 'medium'),
                           'start': start.isoformat(), 'end': end.isoformat(),
                           'actual': round(actual, 4), 'maximum': rule.get('hours', rule.get('maximum')),
                           'group_by': rule.get('group_by', 'all'), 'group': group,
                           'line_id': (policy.get('template_line') or {}).get('id')})
    return result


def read(db, actor, person_id, on: date | None = None, workspace_id=None):
    viewer(actor)
    require_person(db, actor, person_id, READERS)
    department = db.get(m.Department, actor.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    on = on or now().astimezone(ZoneInfo(organisation.timezone)).date()
    chosen = None
    if workspace_id:
        require(actor.permits(*READERS), 'FORBIDDEN', 'Drafts are visible to planners only', 403)
        chosen = scoped(db, m.Workspace, workspace_id, actor)
        require(chosen.status in {'draft', 'submitted', 'approved'}, 'VALUE_INVALID', 'Choose a current planning rota')
    base = current_publications(db, [actor.department_id], light=True, as_query=True).add_columns(m.Workspace)
    base = base.order_by(None).order_by(m.Publication.starts_on.desc()).limit(1)
    context = db.execute(base.where(m.Publication.starts_on <= on,
                                   func.coalesce(m.Publication.effective_until, m.Publication.ends_on) > on)).first()
    context = context or db.execute(base).first()
    rota, published_workspace = context if context else (None, None)
    workspace = chosen or published_workspace
    week = on - timedelta(days=(on.weekday() - organisation.week_start) % 7)
    month = on.replace(day=1)
    periods = [('this_week', week, week + timedelta(days=7)),
               ('this_month', month, date(month.year + month.month // 12, month.month % 12 + 1, 1)),
               ('rolling_12_weeks', on - timedelta(days=83), on + timedelta(days=1))]
    if workspace:
        lo, hi = window(db, chosen) if chosen else (rota.starts_on, until(rota))
        periods.insert(2, ('this_rota', lo, hi))
    first, last = min(p[1] for p in periods), max(p[2] for p in periods)
    data = department_data(db, actor, first, last, include_offers=True, workspace_id=chosen.id if chosen else None,
                           include_period_facts=False)
    data['workspace'].update(id=workspace.id if workspace else None, status=chosen.status if chosen else 'published',
                             target_overrides=workspace.target_overrides if workspace else [])
    data['policies'] = [p for p in with_tags(data)['policies'] if p['status'] == 'active']
    current_policies = data['policies']
    if chosen and chosen.rule_adjustments:
        data['policies'] = [q for q in (adjusted_rules(p, chosen.rule_adjustments)
                                       for p in data['policies']) if q is not None]
    bounds = [(local_midnight(first - timedelta(days=32), organisation.timezone),
               local_midnight(last + timedelta(days=32), organisation.timezone))]
    for key, start, end in periods:
        if chosen and key == 'this_rota':
            continue
        for policy in applicable_policies(_period_data({**data, 'policies': current_policies}, start, end)):
            try:
                bounds.append(quota_context_bounds(policy, organisation.timezone))
            except ValueError:
                pass  # The quota evaluator returns an explicit incomplete result for an ambiguous boundary.
    start, end = min(a for a, _ in bounds), max(b for _, b in bounds)
    data['exceptions'] = [record(e) for e in db.scalars(select(m.PolicyException).where(
        m.PolicyException.department_id == actor.department_id, m.PolicyException.person_id == person_id))]
    shifts, planned_intervals = [], []
    counted = counted_with_archived(db, [actor.department_id], *overlap_dates(start, end, organisation.timezone))
    publications = [pub for pub, _ in counted]
    for pub, archived in counted:
        if chosen and pub.id == chosen.base_publication_id:
            continue
        if chosen and not archived and pub.starts_on < chosen.ends_on and chosen.starts_on < until(pub):
            require(acknowledged(chosen, pub), 'SCHEDULE_OVERLAP',
                    'Resolve this draft\'s overlap with the published schedule before comparing workload', 409)
        before = chosen.starts_on if chosen and pub.id == chosen.replaces_publication_id else None
        planned_intervals.append(planned_publication_interval(pub, before))
        rows = in_force_shifts(pub, pub.snapshot['shifts'], organisation.timezone, before)
        for shift in rows:
            # issued-v1 hours counted the envelope even if later source records gain segments.
            if pub.snapshot.get('metric_version', 'scheduled-v1') == 'scheduled-v1':
                shift = {**shift, 'participants': [{k: v for k, v in p.items() if k != 'segments'} for p in shift['participants']]}
            shifts.append(shift)
    if chosen:
        planned_intervals.append((chosen.starts_on.isoformat(), chosen.ends_on.isoformat()))
        own_shifts = workspace_shifts(db, chosen.id)
        shifts.extend(project_series_shifts(db, chosen, own_shifts))
    # Quota and limit windows can extend beyond the displayed periods, including edge duties' full envelopes.
    data.update(period_records(db, actor.department_id, *overlap_dates(start, end, organisation.timezone)))
    data.update(shifts=shifts, focus_ids=[s['id'] for s in shifts], quota_subjects={person_id},
                quota_context={'start': start.isoformat(), 'end': end.isoformat(), 'complete': True,
                    'planned_publication_intervals': planned_intervals,
                    'publications': [{'publication_id': pub.id, 'sequence': pub.sequence, 'workspace_id': pub.workspace_id}
                                     for pub in publications if not chosen or pub.id != chosen.base_publication_id]})
    data.update(_person_rows=index_person_rows(data), _person_dates_cache={},
                _scope_interval_cache={}, _line_index_cache={})
    result = []
    for key, first, last in periods:
        period_data = _period_data(data, first, last)
        if key != 'this_rota':
            period_data['policies'] = current_policies
            period_data['workspace']['target_overrides'] = []
        period_data['policies'] = active_rules(period_data['policies'], context=period_data)
        if chosen and key == 'this_rota':
            # The response exposes rule fingerprints on quota rows but no snapshot fingerprint.
            draft = domain_snapshot(db, chosen, own_shifts=own_shifts, include_fairness=False,
                                    include_objectives=False, include_manifest=False)
            quota = evaluate({**draft, 'quota_subjects': {person_id}}, quota_only=True, explain_findings=False)['quota_report']
        else:
            quota = evaluate_quotas(period_data, lambda *args, **kwargs: None, ancestor_ids, exception_for)
        result.append({'key': key, 'starts_on': first.isoformat(), 'ends_on': last.isoformat(),
                       'totals': _totals(period_data, person_id, first, last),
                       'weekends': _weekends(period_data, person_id, first, last),
                       'quotas': project_report(quota, person_id)['rows'] if quota else [],
                       'limits': _limits(period_data, person_id, first, last), 'complete': quota['complete'] if quota else True})
    return {'person_id': person_id, 'on': on.isoformat(), 'timezone': organisation.timezone,
            'basis': 'Planned departmental work only. Hours split at local boundaries; duties count at their start. '
                     'Current publications, and archived ones as far as they were worked; a selected draft replaces its acknowledged publication. '
                     'Rota adjustments and target overrides apply only to the rota comparison. '
                     'Limit windows count reserved duty time, and external commitments where a limit does not depend on the kind of work.',
            'rule_basis': 'captured_rota_quotas' if chosen else 'current_rules', 'unsupported_metrics': ['nights'],
            'workspace': ({'id': workspace.id, 'name': neutral_rota_name(workspace.name), 'status': workspace.status,
                           'starts_on': workspace.starts_on.isoformat(), 'ends_on': (hi if chosen else until(rota)).isoformat()}
                          if workspace else None), 'periods': result}

"""Publication deltas share the draft validator and the ordinary independent review workflow."""
import copy
import json
from collections import defaultdict
from datetime import timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import Text, and_, cast, func, or_, select
from sqlalchemy.orm import aliased

from apps.api import input_changes, models as m
from apps.api.auth import department_roles, require_role
from apps.api.db import current_request_parent
from apps.api.errors import require
from apps.api.serialization import json_value, record
from apps.api.snapshots import (COVER_AUTHORITY_KEYS, COVER_EVIDENCE_FIELDS, COVER_EVIDENCE_FORMAT,
                                 FAIRNESS_QUALIFICATION_KEYS,
                                 domain_snapshot, issued_type_definition, project_series_shifts, snapshot_hash,
                                 workspace_content, workspace_shifts)
from packages.contracts import schemas as s
from packages.domain.time import DEFAULT_TIME_ZONE, aware, local_midnight
from packages.domain.participation import replaced_participants
from packages.domain.assignment_override import assignment_override_allowed
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.validation import STAFFING_RULE_KINDS
from .common import bump_inputs, expected, history, outbox, scoped
from .workspace_access import access_record
from . import former_staff, notification_audience, planning, pwa, reviews, schedule, swaps, wishes
from .planning_preparation import command_id
from .leave_disclosure import leave_wording, with_leave_wording


PUBLISHED_CHECK_VERSION = 9
COVER_RULE_KINDS = STAFFING_RULE_KINDS | {'restriction', 'supervision_limit', 'spread_evenly', 'team_lead_requirement', 'handover_overlap'}


def slot(row):
    return (row['assignment_type_id'], row['location_id'], aware(row['start']), aware(row['end']),
            tuple(sorted(row['service_ids'])))


def pairs(before, after):
    """Identity first; legacy clones use recurrence/content before singleton slot fallback."""
    old, new = list(before), list(after)
    for key_of, identical in ((lambda r: r.get('lineage_id') or r['id'], False),
                   (lambda r: (r['series_id'], r.get('occurrence_on')) if r.get('series_id') else None, False),
                   (lambda r: snapshot_hash([swaps.semantic_content([r]), r.get('series_snapshot')]), True),
                   (slot, False)):
        a, b = defaultdict(list), defaultdict(list)
        for row in old:
            key = key_of(row)
            if key is not None:
                a[key].append(row)
        for row in new:
            key = key_of(row)
            if key is not None:
                b[key].append(row)
        matched_old, matched_new = set(), set()
        for key in sorted(a.keys() & b.keys(), key=str):
            # Identical legacy duplicates are interchangeable; ambiguous changed rows stay explicit.
            count = min(len(a[key]), len(b[key])) if identical else 0
            if len(a[key]) == len(b[key]) == 1:
                count = 1
            for left, right in zip(a[key][:count], b[key][:count]):
                matched_old.add(left['id'])
                matched_new.add(right['id'])
                yield left, right
        old = [r for r in old if r['id'] not in matched_old]
        new = [r for r in new if r['id'] not in matched_new]
    yield from ((r, None) for r in old)
    yield from ((None, r) for r in new)


def _duty_changed(a, b):
    return (a is None or b is None or swaps.semantic_content([a]) != swaps.semantic_content([b])
            or a.get('series_snapshot') != b.get('series_snapshot') or a.get('closed', False) != b.get('closed', False))


def delta(before, after):
    return [{'before': a, 'after': b} for a, b in pairs(before, after) if _duty_changed(a, b)]


def active_change(change):
    return change['status'] != 'withdrawn'


def change_list_owners(row):
    """Withdrawn entries still identify their workspace, but no longer exclude other amendments."""
    yield row.workspace_id
    for change in row.changes:
        yield change['workspace_id']


def has_active_changes(row):
    return any(active_change(c) for c in row.changes)


def publication_swap(workspace_id, publication_id):
    return select(m.SwapRequest.id).where(m.SwapRequest.workspace_id == workspace_id,
                                          m.SwapRequest.publication_id == publication_id)


def owns_publication_changes(db, workspace, publication):
    row = change_list(db, publication.id)
    if row and workspace.id in change_list_owners(row):
        return True
    if db.scalar(publication_swap(workspace.id, publication.id)):
        return True
    return (not row or not has_active_changes(row)) and (
        getattr(workspace, 'base_publication_id', None) == publication.id
        and getattr(workspace, 'archived_at', None) is None
        and getattr(workspace, 'status', None) in schedule.LIVE)


def _cover_policies(data, policies, department_id, shifts):
    from packages.domain.validation import session_matches, within_dates

    cover = [p for p in policies if p['department_id'] == department_id
             and p['definition']['rule']['kind'] in COVER_RULE_KINDS]
    if shifts is None:
        return cover
    if not shifts:
        return []
    zone = data['organisation']['timezone']
    duties = [(sh, aware(sh['start']), aware(sh['end'])) for sh in shifts]
    start = min(a for _, a, _ in duties)
    end = max(b for _, _, b in duties)
    # A cover obligation can reach a duty even if nobody on it matches Who.
    return [p for p in cover if within_dates(p, start, end, zone)
            and any(within_dates(p, a, b, zone) and session_matches(data, p['definition'].get('scope') or {}, sh)
                    for sh, a, b in duties)]


def cover_comparison_policies(data, department_id, shifts):
    from packages.domain.conditions import active_rules, scope_tree, selector_sources

    active = data.get('_active_policies')
    policies = [p for p in (active_rules(data) if active is None else active)
                if p['department_id'] == department_id]
    roots = _cover_policies(data, policies, department_id, shifts)
    # Legacy overrides can refer to a different kind. Catalogue selectors use the source descriptors on their copies.
    selected, source_keys, cache, pending = {id(p) for p in roots}, set(), {}, list(roots)
    while pending:
        tree = scope_tree(pending.pop()['definition'].get('scope') or {})
        for source in selector_sources(policies, tree, cache):
            if 'key' in source:
                source_keys.add(source['key'])
            elif 'rule' in source['definition'] and id(source) not in selected:
                selected.add(id(source))
                pending.append(source)
    fields = ('id', 'department_id', 'status', 'active', 'starts_on', 'ends_on', 'revision',
              'definition', 'template_line', '_legacy_own_lines', '_protected_interval')
    result, descriptors = [], {}
    for policy in policies:
        if id(policy) not in selected:
            continue
        row = {key: policy[key] for key in fields if key in policy}
        if sources := policy.get('_catalogue_sources'):
            if id(sources) not in descriptors:
                descriptors[id(sources)] = {key: source for key, source in sources.items() if key in source_keys}
            row['_catalogue_sources'] = descriptors[id(sources)]
        result.append(row)
    return result


def _cover_lines(policies):
    lines = defaultdict(list)
    for policy in policies:
        definition = policy['definition']
        rule, scope = definition['rule'], definition.get('scope') or {}
        key = json.dumps(json_value((policy.get('starts_on'), policy.get('ends_on'), scope, rule,
                                    definition.get('severity'), policy.get('_protected_interval'))), sort_keys=True)
        lines[key].append(policy)
    return lines


def _changed_cover_lines(data, previous, department_id, *, shifts=None):
    from packages.domain.validation import session_scope

    current, issued = (_cover_lines(_cover_policies(context, context['policies'], department_id, shifts))
                       for context in (data, previous))
    result = []
    for context, lines, other in ((previous, issued, current), (data, current, issued)):
        for key, policies in lines.items():
            matched = len(other.get(key, ()))
            for index, policy in enumerate(policies):
                definition = policy['definition']
                scope = definition.get('scope') or {}
                # A live safety selector can bind differently even when the published rule has the same settings.
                if index < matched and not (context is data and scope.get('_current_safety_scope')):
                    continue
                if definition['rule']['kind'] != 'restriction':
                    # Who selects who counts. Where still selects duties with nobody from Who or its trigger.
                    policy = {**policy, 'definition': {**definition, 'scope': session_scope(scope)}}
                result.append((context, policy))
    return result


def _duty_rule_changed(shift, definition, lines):
    from packages.domain.validation import policy_applies

    start, end = aware(shift['start']), aware(shift['end'])
    for context, policy in lines:
        rule = policy['definition']['rule']
        if rule['kind'] == 'restriction':
            if any(policy_applies(context, policy, p['person_id'], shift, aware(p['start']), aware(p['end']))
                   for p in shift['participants']):
                return True
        elif ((rule['kind'] not in {'supervision_limit', 'spread_evenly'} or definition.get('supervision'))
              and policy_applies(context, policy, None, shift, start, end)):
            return True
    return False


def _issued_cover_context(db, workspace, publication, issued, data):
    from apps.api.snapshots import policies_as_of, scheduling_inputs
    from packages.domain.conditions import active_rules, with_tags
    from packages.domain.validation import cover_role_context, index_person_rows

    qualifications = issued.get('fairness_qualification') or {}
    frozen = qualifications.get('cover')
    previous = {key: value for key, value in data.items() if key not in COVER_AUTHORITY_KEYS}
    previous.update({key: qualifications[key] for key in FAIRNESS_QUALIFICATION_KEYS if key in qualifications})
    if 'cover' in qualifications:
        if (not isinstance(frozen, dict) or frozen.get('format') not in (1, COVER_EVIDENCE_FORMAT)
                or any(not isinstance(qualifications.get(key), list) for key in FAIRNESS_QUALIFICATION_KEYS)
                or any(not isinstance(frozen.get(key), shape) for key, shape in COVER_EVIDENCE_FIELDS.items())
                or not issued.get('timezone') or 'week_start' not in issued):
            return None
        if (any(p['definition']['rule'].get('leave_buffer_days') for p in frozen['policies'])
                and any('leave_buffer' not in row for row in frozen['availability'])):
            return None
        if frozen['format'] == COVER_EVIDENCE_FORMAT:
            authority = frozen.get('authority')
            if (not isinstance(authority, dict)
                    or any(key not in COVER_AUTHORITY_KEYS or not isinstance(rows, dict) for key, rows in authority.items())):
                return None
            previous.update(authority)
        previous.update({key: frozen[key] for key in COVER_EVIDENCE_FIELDS})
        previous['organisation'] = {**data['organisation'], 'timezone': issued['timezone'],
                                    'week_start': issued['week_start']}
        previous['staffing_role_bindings'] = issued.get('staffing_role_bindings', {})
        previous['type_lead_ownership'] = issued.get('leadership', {}).get('type_lead_ownership', [])
        previous['date_sets'] = issued.get('date_sets', {})
        previous['locations'] = {**data['locations'], **issued.get('locations', {})}
        previous['_person_rows'] = index_person_rows(previous)
        commitments = {pid: [(sid, aware(a), aware(b)) for sid, a, b in rows]
                       for pid, rows in frozen['commitments'].items()}
        return cover_role_context(previous, previous['policies'], commitments=commitments)
    if getattr(publication, 'created_at', None) is None:
        return None
    previous['_person_rows'] = index_person_rows(previous)
    department_ids = [workspace.department_id]
    previous.update(scheduling_inputs(db, department_ids, publication.created_at))
    previous['policies'] = policies_as_of(db, None, publication.created_at, department_ids=department_ids,
                                         bindings=previous['source_bindings'])
    previous.pop('_active_policies', None)
    previous.pop('_catalogue_v2_materialized', None)
    previous['people'] = {pid: dict(person) for pid, person in previous.get('people', {}).items()}
    if leadership := issued.get('leadership'):
        previous['type_lead_ownership'] = leadership['type_lead_ownership']
        previous['policies'] = [policy for policy in previous['policies']
                                if policy['definition']['rule']['kind'] != 'team_lead_requirement'
                                and policy['definition']['rule'].get('id') != 'team_leads'] + leadership['policies']
    return cover_role_context(previous, active_rules(with_tags(previous)))


def _lead_demand(data, shift):
    from packages.domain.leadership import requirements

    return {(r['start'], r['end'], r['minimum'], r['maximum'], r['continuity'], r.get('count_scope', 'duty'))
            for r in requirements(data, shift, shift['start'], shift['end'])}


def _handover_changes(current, issued, own):
    """Compare who can actually meet on each transfer, holding the booked duties fixed."""
    from packages.domain.handover import handovers
    from packages.domain.recurrence import inactive
    from packages.domain.validation import TrialPresence

    if not any(p['definition']['rule']['kind'] == 'handover_overlap'
               for context in (current, issued) if context for p in context['policies']):
        return set()
    focus = {s['id'] for s in own}
    duties = {s['id']: s for s in current['shifts'] if s['id'] not in focus and not inactive(s)}
    duties.update((s['id'], s) for s in own if not inactive(s))
    presence = TrialPresence(duties)

    def attendees(duty):
        return ((p, presence[duty['id'], p['person_id']]) for p in duty['participants'])

    def qualifications(context):
        if context is None:
            return set()
        return {(t.ids, t.policy['id'], (t.policy.get('template_line') or {}).get('id'),
                 t.policy['definition']['rule']['service_id'], t.start, t.problem,
                 tuple(tuple(sorted(side)) for side in t.sides))
                for t in handovers(context, duties.values(), focus, focus, attendees)}

    return {sid for ids, *_ in qualifications(current) ^ qualifications(issued) for sid in ids}


def validation_scope(db, workspace, data, *, own=None, evidence=None):
    # Staffing trials change assignments only and share this request's publication and rule inputs.
    if not getattr(workspace, 'base_publication_id', None):
        return False
    evidence = {} if evidence is None else evidence
    if 'publication' not in evidence:
        publication = db.get(m.Publication, workspace.base_publication_id)
        if publication is None or publication.department_id != workspace.department_id:
            return False
        evidence.update(publication=publication, issued=schedule.in_force_snapshot(db, publication))
    publication, issued_snapshot = evidence['publication'], evidence['issued']
    before = issued_snapshot['shifts']
    preview = own is not None
    own = own if own is not None else [r for r in data['shifts'] if r.get('workspace_id') == workspace.id]
    matched = list(pairs(before, own))
    issued = {b['id'] for a, b in matched if a and b
              and a['type_revision'] == b['type_revision'] and a['type_snapshot'] == b['type_snapshot']}
    data['_issued_type_versions'] = issued
    if not preview and not owns_publication_changes(db, workspace, publication):
        return False
    changes = [(a, b) for a, b in matched if _duty_changed(a, b)]
    changed = {b['id'] for _, b in changes if b}
    affected = [sh for pair in changes for sh in pair if sh]
    people = {p['person_id'] for sh in affected for p in sh['participants']}
    from packages.domain.conditions import active_rules
    from packages.domain.leadership import ordered_group_memberships
    from packages.domain.recurrence import inactive
    from packages.domain.validation import (coverage_eligible, cover_role_changed, cover_role_context,
                                            effective_type_definition)
    unchanged = [(a, b) for a, b in matched if b and b['id'] not in changed and not inactive(b)]
    drift = any(issued_snapshot.get(key) != data['organisation'].get(key)
                for key in ('input_revision', 'availability_revision'))
    if unchanged and (drift or any(sh['participants'] for _, sh in unchanged)):
        if 'policies' not in evidence:
            policies = data.get('_active_policies')
            evidence['policies'] = active_rules(data) if policies is None else policies
        inputs = cover_role_context(data, evidence['policies'])
        if drift and 'previous' not in evidence:
            previous = _issued_cover_context(db, workspace, publication, issued_snapshot, inputs)
            evidence['previous'] = previous
            evidence['lines'] = (_changed_cover_lines(inputs, previous, workspace.department_id, shifts=before)
                                 if previous else [])
        previous = evidence.get('previous')
        has_cover = 'cover' in (issued_snapshot.get('fairness_qualification') or {})
        frozen = has_cover and previous is not None
        incomplete_cover = drift and has_cover and previous is None
        transfer_changes = _handover_changes(inputs, previous if frozen else None, own) if drift else set()
        line_reach = evidence.setdefault('line_reach', {})
        lines = evidence.get('lines', ())
        for old, sh in unchanged:
            definition = effective_type_definition(inputs, sh)
            issued_definition = issued_type_definition(old)
            legacy_role_duty = (drift and not has_cover and (
                definition.get('supervision') or any(r.get('capabilities') for r in definition['requirements'])
                or any(p.get('team_lead') for p in sh['participants'])
                or _lead_demand(inputs, sh)))
            affected_people = set()
            for p in sh['participants']:
                pid, start, end = p['person_id'], aware(p['start']), aware(p['end'])
                if (not coverage_eligible(inputs, sh, definition, pid, start, end)
                        or drift and frozen and (
                            cover_role_changed(inputs, previous, sh, p, definition, previous_shift=old)
                            or not coverage_eligible(previous, old, issued_definition, pid, start, end))):
                    affected_people.add(pid)
            if lines and sh['id'] not in line_reach:
                line_reach[sh['id']] = _duty_rule_changed(sh, definition, lines)
            if (affected_people or legacy_role_duty or incomplete_cover or sh['id'] in transfer_changes
                    or line_reach.get(sh['id'])
                    or any(definition.get(key) != issued_definition.get(key, default)
                           for key, default in (('requirements', []), ('supervision', None)))
                    or (drift and frozen and (
                        _lead_demand(inputs, sh) != _lead_demand(previous, old)
                        or ordered_group_memberships(inputs, sh) != ordered_group_memberships(previous, old)))):
                affected.append(sh)
                people.update(affected_people)
    # The person-rule pass does not replace per-participant session checks on other duties.
    affected_ids = {sh['id'] for sh in affected}
    other_duties = {a['id']: b for a, b in matched
                    if a and b and b['id'] not in affected_ids and not inactive(b)
                    and any(p['person_id'] in people for p in b['participants'])}
    if other_duties:
        flagged = {f['shift_id'] for f in publication.validation.get('findings', [])
                   if f.get('shift_id') in other_duties and f.get('person_id') in people}
        affected.extend(other_duties[sid] for sid in sorted(flagged))
    # Pooled cover and supervision also depend on sessions concurrent with an affected duty.
    from packages.domain.validation_scope import affected_sessions
    checks = changed | affected_sessions(own, affected)
    focus = checks | {row['id'] for row in data['shifts'] if any(p['person_id'] in people for p in row['participants'])}
    data.update(focus_ids=sorted(focus), person_rule_subjects=people, quota_subjects=people,
                _published_session_checks=checks)
    if affected:
        zone = ZoneInfo(data['organisation']['timezone'])
        data['quota_dates'] = (min(aware(sh['start']) for sh in affected).astimezone(zone).date().isoformat(),
                               max(aware(sh['end']) for sh in affected).astimezone(zone).date().isoformat())
    return True


def retain_issued_checks(db, workspace, data, result):
    """Carry the unchanged issued checks forward; never re-evaluate them under today's configuration."""
    publication = db.get(m.Publication, workspace.base_publication_id)
    # The next publication records its people by their current labels, so words carried forward have to name them alike.
    issued = former_staff.checked(db, publication.validation, publication.snapshot.get('people'))
    own = [r for r in data['shifts'] if r.get('workspace_id') == workspace.id]
    checks, people = data['_published_session_checks'], data['person_rule_subjects']
    mapping = {a['id']: b['id'] for a, b in pairs(publication.snapshot['shifts'], own)
               if a and b and b['id'] not in checks and swaps.semantic_content([a]) == swaps.semantic_content([b])
               and a.get('series_snapshot') == b.get('series_snapshot')}
    retained = [{**f, 'shift_id': mapping.get(f.get('shift_id'))} for f in issued.get('findings', [])
                if (f.get('shift_id') is None or f['shift_id'] in mapping) and f.get('person_id') not in people
                and f['code'] != 'TYPE_VERSION_CHANGED']
    findings = retained + result['findings']
    covered = {r['shift_id'] for r in result['coverage']}
    coverage = [{**r, 'shift_id': mapping[r['shift_id']]} for r in issued.get('coverage', [])
                if r['shift_id'] in mapping and mapping[r['shift_id']] not in covered] + result['coverage']
    from packages.domain.quotas import quota_identity
    old_report, new_report = issued.get('quota_report'), result.get('quota_report')
    report = copy.deepcopy(new_report or old_report)
    if report:
        fresh = {(quota_identity(r), r['person_id']) for r in (new_report or {}).get('rows', [])}
        lo, hi = data.get('quota_dates', (workspace.starts_on.isoformat(), workspace.ends_on.isoformat()))
        report['rows'] = [r for r in (old_report or {}).get('rows', [])
                          if (r['person_id'] not in people or r['ends_on'] <= lo or hi < r['starts_on'])
                          and (quota_identity(r), r['person_id']) not in fresh] + (new_report or {}).get('rows', [])
        result = {**result, 'quota_report': report}
    from packages.domain.fairness import goal_reports, quota_goal_reports
    return {**result, 'findings': findings, 'coverage': coverage,
            'published_check_version': PUBLISHED_CHECK_VERSION,
            # Inherited publication evidence stays intact, but it is not a new
            # amendment cause. The Fix list/toast describes only current checks.
            'change_findings': result['findings'],
            'goals': goal_reports({**data, 'focus_ids': [sh['id'] for sh in own]}) + quota_goal_reports(data, report or {}),
            'error_count': sum(f['severity'] == 'error' for f in findings),
            'warning_count': sum(f['severity'] == 'warning' for f in findings),
            'retained_checks': {'publication_id': publication.id, 'session_count': len(mapping)}}


def urgent_route(db, workspace):
    trial = SimpleNamespace(id=workspace.id, department_id=workspace.department_id,
        starts_on=workspace.starts_on, ends_on=workspace.ends_on, urgency='urgent')
    from apps.api.errors import Problem
    try:
        route = reviews.resolve_route(db, trial)
    except Problem:
        return {'active': False, 'approver_count': 0}
    roles = {step['role'] for step in route['steps']}
    holders = department_roles(db, workspace.department_id)
    ids = [key for key, held in holders.items() if held & roles]
    identities = db.scalars(select(m.Identity).where(m.Identity.id.in_(ids), m.Identity.disabled.is_(False)))
    count = len({person.person_id or person.id for person in identities})
    return {'active': True, 'approver_count': count, 'route_id': route['route_id'],
            'route_revision': route['route_revision']}


def _disclosed_change(change, db, actor):
    if 'absence_reason' not in change:
        return change
    if actor is None:
        return {key: value for key, value in change.items() if key not in {'absence_reason', 'reason'}}
    department = current_request_parent(db, m.Department, actor.department_id)
    row = SimpleNamespace(kind='absence_report', person_id=None, private_reason=change.get('absence_reason'),
                          details={'reporter_category': change.get('absence_reason')})
    wording = leave_wording(department, actor, row, own=False)
    return {key: value for key, value in change.items()
            if key not in {'absence_reason', 'reason'}} | (
        {'absence_reason': wording['absence_reason']} if wording.get('absence_reason') else {})


def review_payload(db, workspace, actor=None, *, projected_shifts=None):
    publication = db.get(m.Publication, workspace.base_publication_id) if workspace.base_publication_id else None
    sessions = []
    if publication:
        before = schedule.in_force_snapshot(db, publication)['shifts']
        after = (projected_shifts if projected_shifts is not None
                 else project_series_shifts(db, workspace, workspace_shifts(db, workspace.id)))
        sessions = delta(before, after)
        if projected_shifts is not None:
            # The full response decorates participants after projecting the review diff.
            sessions = copy.deepcopy(sessions)
    org = db.get(m.Organisation, db.get(m.Department, workspace.department_id).organisation_id)
    first = min((aware(sh['start']).astimezone(ZoneInfo(org.timezone)).date()
                 for row in sessions for sh in (row['before'], row['after']) if sh), default=None)
    week = first - timedelta(days=(first.weekday() - org.week_start) % 7) if first else None
    # ME-26: each changed session names the change(s) behind it (kind and the coordinator's reason, e.g. Sick), so the
    # approver reads why beside was/now. A submitted change's sessions are the candidate's (submitted_session_ids).
    row = change_list(db, publication.id) if publication else None
    why = {}
    for c in row.changes if row else []:
        if c.get('workspace_id') == workspace.id and active_change(c):
            for sid in {sh['id'] for sh in c['after']} | set(c.get('submitted_session_ids', {}).values()):
                disclosed = _disclosed_change(c, db, actor)
                why.setdefault(sid, []).append({'kind': disclosed['kind'], **(
                    {'absence_reason': disclosed['absence_reason']} if disclosed.get('absence_reason') else {}), **(
                    {'session_changed': True} if c.get('session_changed') else {})})
    sessions = [{**r, 'changes': why.get((r['after'] or {}).get('id'), [])} for r in sessions]
    return {'change_diff': {'base_publication_id': workspace.base_publication_id, 'sessions': sessions,
                            'first_changed_date': first.isoformat() if first else None,
                            'review_week_start': week.isoformat() if week else None} if publication else None,
            'urgent_route': urgent_route(db, workspace)}


def change_list(db, publication_id):
    return db.scalar(select(m.PublicationChangeList).where(m.PublicationChangeList.publication_id == publication_id))


def pending(db, actor, publication_id, *, settings=None):
    require_role(actor, 'coordinator', 'approver', 'programme_lead', 'auditor')
    publication = scoped(db, m.Publication, publication_id, actor)
    row = change_list(db, publication.id)
    workspace = db.get(m.Workspace, row.workspace_id) if row else db.get(m.Workspace, publication.workspace_id)
    projected = row
    if row:
        candidates = {c['workspace_id'] for c in row.changes if c['status'] in {'submitted', 'approved'}}
        # Older returns updated only the candidate. Read its authoritative note
        # without rewriting the already-recorded review or publication evidence.
        notes = dict(db.execute(select(m.Workspace.id, m.Workspace.return_note).where(
            m.Workspace.id.in_(candidates), m.Workspace.status == 'draft')).all()) if candidates else {}
        projected = SimpleNamespace(changes=[{**c, 'return_note': notes[c['workspace_id']]}
            if notes.get(c['workspace_id']) and c['status'] in {'submitted', 'approved'} else c for c in row.changes])
    from .common import visible_rota_name
    from .rota_summary import live_amendment, workspace_validation
    validation, workspace_record = None, None
    if row:
        validation = (workspace_validation(db, workspace) if live_amendment(workspace)
                      else former_staff.checked(db, workspace.validation))
        workspace_record = {**record(workspace, exclude=('validation',)), 'validation': validation,
                            'name': visible_rota_name(db, actor, workspace.id, workspace.name)}
    changes = public_changes(projected, validation, db=db, actor=actor)
    if settings is not None and row and publication.current and workspace.archived_at is None and actor.permits('coordinator'):
        access = access_record(db, workspace)
        if (access['visibility'] == 'shared' and access['purpose'] != 'sandbox') or workspace.created_by == actor.identity_id:
            reach = change_reach(db, actor, publication, workspace, row.changes, settings)
            for change in changes:
                if change['id'] in reach:
                    change['reach'] = reach[change['id']]
    return with_leave_wording(db, actor, {'workspace': workspace_record, 'changes': changes,
                                           'urgent_route': urgent_route(db, workspace)})


def _reach_change_sets(pending):
    """Changes sharing a session must be sent together. A submitted workspace is already one set."""
    keys = [[('session', sh['id']) for sh in change['after']] if change['status'] == 'draft'
            else [('review', change['workspace_id'])] for change in pending]
    peers = defaultdict(list)
    for index, change_keys in enumerate(keys):
        for key in change_keys:
            peers[key].append(index)
    remaining = set(range(len(pending)))
    for index in range(len(pending)):
        if index not in remaining:
            continue
        remaining.remove(index)
        group, work = [], [index]
        while work:
            current = work.pop()
            group.append(current)
            for key in keys[current]:
                connected = remaining.intersection(peers.pop(key, ()))
                remaining.difference_update(connected)
                work.extend(connected)
        yield [pending[i] for i in sorted(group)]


def change_reach(db, actor, publication, workspace, changes, settings):
    pending = [change for change in changes if change['status'] in {'draft', 'submitted', 'approved'}]
    if not pending:
        return {}
    snapshot = publication.snapshot
    zone = snapshot.get('timezone') or schedule.zone_of(db, publication.department_id)
    by_set = {}
    for change_set in _reach_change_sets(pending):
        before, after = {}, {}
        for change in change_set:
            for sh in change['before']:
                before.setdefault(sh['id'], sh)
            after.update((sh['id'], sh) for sh in change['after'])
        by_set[tuple(c['id'] for c in change_set)] = personal_shift_changes(
            schedule.in_force_shifts(publication, before.values(), zone),
            schedule.in_force_shifts(publication, after.values(), zone), snapshot, snapshot)
    department = db.get(m.Department, publication.department_id)
    roles = department_roles(db, department.id)
    if 'coordinator' not in roles.get(actor.identity_id, ()):
        return {}
    identities = {identity.id: identity for identity in db.execute(select(
        m.Identity.id, m.Identity.person_id, m.Identity.display_name).where(
            m.Identity.id.in_(roles), m.Identity.disabled.is_(False)))}
    # Estimate publication as the requesting coordinator. The eventual publisher may be someone else.
    context = SimpleNamespace(id=None, snapshot={'wishes': wishes.snapshot_wishes(
        db, [department.id], workspace, publication.effective_until)})
    cause = SimpleNamespace(department_id=department.id,
                            payload={'actor_id': actor.identity_id, 'supersedes_id': publication.id})
    audiences = {change_ids: notification_audience.publication_audience(db, context, roles, identities, event=cause,
        exclude_identity_id=actor.identity_id, person_changes=person_changes,
        audit=False).identities for change_ids, person_changes in by_set.items()}
    audience_ids = set().union(*audiences.values())
    channels = pwa.reach_channels(db, department, audience_ids, settings) if audience_ids else {}
    order = ('inbox_only', 'unknown', 'outside')
    result = {}
    for change_ids, affected_people in by_set.items():
        event = SimpleNamespace(kind='publication', payload={'person_changes': affected_people})
        reach_by_person = {}
        for identity_id in audiences[change_ids]:
            identity = identities[identity_id]
            category = channels.get((identity_id, pwa.classify_event(event, identity)))
            if category is not None:
                person = identity.person_id or identity.id
                reach_by_person[person] = max(reach_by_person.get(person, 0), order.index(category))
        counts = dict.fromkeys(order, 0)
        for category in reach_by_person.values():
            counts[order[category]] += 1
        reach = s.PublicationChangeReach(**counts).model_dump()
        result.update((change_id, reach) for change_id in change_ids)
    return result


def overtime_left(change):
    """Whether somebody was replaced who worked overtime there, and the new person does not."""
    if change['kind'] != 'replace':
        return False
    before, after = ({p['person_id']: p['overtime'] for sh in change[side] for p in sh['participants']} for side in ('before', 'after'))
    return any(overtime for person, overtime in before.items() if person not in after) and not after.get(change['person_id'])


def public_changes(row, validation=None, *, db=None, actor=None):
    from packages.domain.quotas import global_quota_error
    from packages.domain.rota_summary import rota_summary
    validation = validation or {}
    places = {r['shift_id']: r['places_open'] for r in rota_summary(validation)['sessions']} if validation else {}
    quota_report = validation.get('quota_report') or {}
    scope_errors = ([f for f in validation.get('change_findings', []) if global_quota_error(f)]
                    if quota_report.get('context_complete') is False else [])
    rows = []
    changes = row.changes if row else []
    notes = [change.get('return_note') for change in changes]
    for change, returned in zip(changes, former_staff.return_notes(db, notes) if db is not None else notes):
        change = _disclosed_change(change, db, actor) if db is not None else change
        sessions = []
        aliases = change.get('submitted_session_ids', {})
        old = {r['id']: r for r in change['before']}
        people = set()
        for sh in change['after']:
            before = old.get(sh['id']) or {}
            first = [p['person_id'] for p in before.get('participants', [])]
            last = [p['person_id'] for p in sh['participants']]
            people.update(first + last)
            definition = (sh.get('series_snapshot') or {}).get('definition') or issued_type_definition(sh)
            closure_configured = bool(definition.get('close_when_all_usual_unavailable'))
            # A session closes only through the explicit coordinator close/cancel
            # command. `closes_session` is the warning fact for an empty result,
            # so an absence keeps the place open even when the retired setting is on.
            explicitly_closed = bool(sh.get('cancelled', False))
            # A cancelled session retains assignment evidence, but nobody is still
            # on duty for it.  `closes_session` is the warning fact, never the
            # persisted closure state.
            closes = explicitly_closed or not last
            sessions.append({key: sh[key] for key in ('id', 'start', 'end', 'location_id', 'service_ids')} |
                            {'before_person_ids': first, 'after_person_ids': last, 'cancelled': sh['cancelled'],
                             'closed': bool(sh.get('closed', False)), 'closes_session': closes,
                             'closure_configured': closure_configured,
                             'closure_reason': sh.get('closure_reason'),
                             'removes_needed_place': explicitly_closed,
                             'open_places': 0 if explicitly_closed or sh.get('closed', False) else
                                 places.get(aliases.get(sh['id'], sh['id']), places.get(sh['id'], max(0, len(first) - len(last)))),
                             'replace_available': bool(first) and not explicitly_closed and not sh.get('closed', False)})
        ids = {sh['id'] for sh in change['after']} | set(aliases.values())
        context = validation.get('fix_list_context') or {}
        zone = ZoneInfo(context.get('timezone', DEFAULT_TIME_ZONE))
        shifts = {sh['id']: sh for sh in change['before'] + change['after']}
        shifts.update({candidate: shifts[hidden] for hidden, candidate in aliases.items() if hidden in shifts})
        findings = []
        for f in [*scope_errors, *(f for f in validation.get('findings', [])
                                   if f.get('shift_id') in ids or f.get('person_id') in people)]:
            detail = f.get('detail') or {}
            source = context.get('sources', {}).get(json.dumps([f.get('rule_id'), detail.get('line'), detail.get('slot')]), {})
            sh = shifts.get(f.get('shift_id'), {})
            start, end = f.get('start') or sh.get('start'), f.get('end') or sh.get('end')
            findings.append({**f, 'person_name': context.get('people', {}).get(f.get('person_id')),
                'starts_on': aware(start).astimezone(zone).date().isoformat() if start else context.get('workspace', {}).get('starts_on'),
                'ends_on': aware(end).astimezone(zone).date().isoformat() if end else context.get('workspace', {}).get('ends_on'),
                'level': 'must' if f['severity'] == 'error' else 'could', 'rule_name': source.get('name') or f.get('message')})
        status = change.get('status', 'draft')
        editable = status == 'draft' or status in {'submitted', 'approved'} and bool(returned)
        rows.append({key: val for key, val in change.items() if key not in {'before', 'after', 'availability_ids', 'absences', 'submitted_session_ids', 'return_note'}} |
                    {'status': 'submitted' if returned and status == 'draft' else status,
                     'returned': returned,
                     # The new person's role on this duty: decided here, so the coordinator reads it before sending.
                     'role': next((p['participation'] for sh in change['after'] for p in sh['participants']
                                   if p['person_id'] == change.get('person_id')), None),
                     # Said before sending: the first person's overtime did not go along, so these hours count.
                     'overtime_left': overtime_left(change),
                     'can_edit': editable, 'can_undo': editable, 'can_resubmit': editable,
                     'sessions': sessions, 'must_fix': [f for f in findings if f['severity'] == 'error'], 'findings': findings})
    return rows


def new_workspace(db, actor, publication):
    from .rota_adjustments import inherited_adjustments
    workspace = m.Workspace(department_id=actor.department_id, created_by=actor.identity_id,
        last_edited_by=actor.identity_id, name=db.get(m.Workspace, publication.workspace_id).name,
        starts_on=publication.starts_on, ends_on=publication.ends_on, base_publication_id=publication.id,
        target_overrides=inherited_adjustments(publication, 'target_overrides'),
        rule_adjustments=inherited_adjustments(publication, 'rule_adjustments'))
    db.add(workspace)
    db.flush()
    from apps.api.workspace_baselines import capture_draft_baseline
    capture_draft_baseline(db, workspace, actor.identity_id,
                           reason="Captured draft baseline for published-change workspace")
    planning.copy_snapshot_into(db, actor, workspace, schedule.in_force_snapshot(db, publication))
    return workspace


def mapped_shift(rows, issued):
    matches = [row for row in rows if (row.get('lineage_id') or row['id']) == (issued.get('lineage_id') or issued['id'])]
    if not matches and issued.get('series_id'):
        matches = [row for row in rows if row.get('series_id') == issued['series_id'] and row.get('occurrence_on') == issued.get('occurrence_on')]
    if not matches:
        matches = [row for row in rows if swaps.semantic_content([row]) == swaps.semantic_content([issued])]
    if not matches:
        matches = [row for row in rows if slot(row) == slot(issued)]
    require(len(matches) == 1, 'CHANGE_SESSION_AMBIGUOUS', 'This session changed; reload the current rota', 409)
    return matches[0]


def participant(rows, assignment):
    matches = [r for r in rows if r['person_id'] == assignment.person_id
               and aware(r['start']) == aware(assignment.start) and aware(r['end']) == aware(assignment.end)]
    require(len(matches) == 1, 'CHANGE_ASSIGNMENT_CHANGED', 'This assignment changed; reload the change list', 409)
    return matches[0]


def restore_rows(db, actor, workspace, rows):
    """Restore only owned draft rows, retaining their IDs and the existing shift writer's provenance."""
    for data in rows:
        row = db.get(m.Shift, data['id'])
        require(row is not None and row.workspace_id == workspace.id, 'NOT_FOUND', 'Session not found', 404)
        input_changes.bulk_delete(db, m.Assignment, m.Assignment.shift_id == row.id)
        db.flush()
        row.cancelled, row.cancellation_reason = data['cancelled'], data.get('cancellation_reason')
        row.closure_source_absences = data.get('closure_source_absences')
        row.closure_policy_id = data.get('closure_policy_id')
        row.auto_closed = bool(data.get('auto_closed', False))
        row.series_modified = data.get('series_modified', False)
        row.series_snapshot = data.get('series_snapshot')
        row.revision += 1
        for p in data['participants']:
            db.add(m.Assignment(**{key: val for key, val in p.items() if key in m.Assignment.__table__.columns
                                  and key not in {'created_at', 'start', 'end', 'source_at'}},
                                start=aware(p['start']), end=aware(p['end']), created_at=aware(p['created_at']),
                                source_at=aware(p['source_at']) if p.get('source_at') else None))
    db.flush()


def changed_sessions(db, change, kept, seats, data, origin):
    """`kept` (the session, then the target of a move or a swap) as this change leaves them.

    The one answer for a change that is made and for one that goes on after another publication, so both give the same:
    what the planner chose comes from `change`, everything else from the sessions as they are. `seats`: the places it takes
    somebody from. `data`: the checked inputs, for the role of who is added or replaces. `origin`: `assignment_source` of who comes."""
    changed = copy.deepcopy(kept)
    source = changed[0]
    selected = next(p for p in source['participants'] if p['id'] == seats[0]) if seats else None
    if change.kind == 'cancel':
        source.update(cancelled=True, cancellation_reason=change.reason)
    elif change.kind == 'absence':
        source['participants'].remove(selected)
    elif change.kind in {'replace', 'add'}:
        require(change.person_id not in {p['person_id'] for p in source['participants']}, 'DUPLICATE_PARTICIPATION', 'Already assigned')
        # Role, overtime and supervisor were decided for the person who was there: this one gets their own by `joining_fields`, and
        # a supervisor only by name and only as a trainee. Whether that person may supervise them is for the check.
        from packages.domain.validation import joining_fields, trainee_intervals
        joining = joining_fields(data, source, change.person_id, selected)
        if selected:
            source['participants'] = replaced_participants(source['participants'], {selected['id']: change.person_id})
        else:
            source['participants'].append({
                'id': command_id(db), 'shift_id': source['id'], 'person_id': change.person_id, 'revision': 1,
                'created_at': m.now().isoformat(), 'start': source['start'], 'end': source['end'],
                'fixed': False, 'supervisor_person_id': None, 'team_lead': False, 'segments': []})
        seat = next(p for p in source['participants'] if p['person_id'] == change.person_id)
        seat.update(**joining, supervisor_person_id=change.supervisor_person_id)
        require(change.supervisor_person_id is None or trainee_intervals(data, source, seat) and change.supervisor_person_id in {
            p['person_id'] for p in source['participants'] if p is not seat}, 'SUPERVISOR_SELECTION_INVALID',
            'Only a trainee gets a named supervisor, and only somebody on this duty', 422)
    elif change.kind == 'move':
        moved = {**selected, 'id': command_id(db), 'shift_id': changed[1]['id'], 'start': changed[1]['start'],
                 'end': changed[1]['end'], 'segments': [], 'team_lead': False}
        source['participants'].remove(selected)
        changed[1]['participants'].append(moved)
    elif change.kind == 'swap':
        other = next(p for p in changed[1]['participants'] if p['id'] == seats[1])
        replacements = {selected['id']: other['person_id'], other['id']: selected['person_id']}
        for sh in changed:
            sh['participants'] = replaced_participants(sh['participants'], replacements)
    # A typed reason and its author belong to one person on one duty: whoever comes to a duty starts without them.
    stays = {p['id']: p['person_id'] for sh in kept for p in sh['participants']}
    for sh in changed:
        for p in sh['participants']:
            if stays.get(p['id']) != p['person_id']:
                p.update(origin)
        # A recurring session that a change touched is its own from then on.
        sh['series_modified'] = bool(sh.get('series_id')) or sh.get('series_modified', False)
        if change.kind in {'replace', 'add', 'move', 'swap'} and sh.get('series_snapshot'):
            sh['series_snapshot'] = {**sh['series_snapshot'], 'definition': {**sh['series_snapshot']['definition'], 'close_when_all_usual_unavailable': False}}
    return changed


def change_assignment_blockers(data, before, after):
    old = {row['id']: {p['id']: p['person_id'] for p in row['participants']} for row in before}
    findings = []
    for row in after:
        previous = old.get(row['id'], {})
        for participant in row['participants']:
            if previous.get(participant['id']) == participant['person_id']:
                continue
            findings.extend(finding for finding in candidate_evidence(data, participant['person_id'], row)['exclusions']
                            if finding['code'] in {'UNAVAILABLE', 'EXTERNAL_ROTATION'}
                            and not assignment_override_allowed(data, finding, change_list=True))
    return findings


def command(db, actor, command, settings):
    if command.kind == 'absence_report.settings':
        return save_report_settings(db, actor, command)
    require_role(actor, 'coordinator')
    require(command.kind in {'publication.change', 'publication.change.undo', 'publication.changes.prepare',
            'publication.changes.submit', 'publication.changes.withdraw'}, 'UNKNOWN_COMMAND', 'Unsupported published change command')
    publication = scoped(db, m.Publication, command.target_id, actor)
    require(publication.current, 'SUPERSEDED_BASE', 'Open the current published rota', 409)
    row = change_list(db, publication.id)
    if row is None:
        require(command.kind in {'publication.change', 'publication.changes.prepare'}, 'NOT_FOUND', 'No changes have been started', 404)
        workspace = new_workspace(db, actor, publication)
        row = m.PublicationChangeList(department_id=actor.department_id, publication_id=publication.id,
                                     workspace_id=workspace.id, changes=[])
        db.add(row)
        db.flush()
    else:
        workspace = planning.draft(db, actor, row.workspace_id, command.expected_revision)
    if command.kind == 'publication.changes.prepare':
        s.Decision.model_validate(command.payload)
        return {**pending(db, actor, publication.id), 'shifts': workspace_shifts(db, workspace.id)}
    if command.kind == 'publication.changes.withdraw':
        value = s.Decision.model_validate(command.payload)
        submitted = {c['workspace_id'] for c in row.changes if c['status'] in {'submitted', 'approved'}}
        returned = {c['workspace_id'] for c in row.changes if c.get('return_note') and c['status'] == 'draft'}
        candidates = submitted | returned
        require(len(candidates) == 1, 'CHANGE_IN_REVIEW', 'There is no submitted or returned change set', 409)
        candidate = db.get(m.Workspace, next(iter(candidates)))
        if candidate.status != 'draft':
            planning.lifecycle(db, actor, s.Command(kind='workspace.reopen', target_id=candidate.id,
                expected_revision=candidate.revision, payload={'reason': value.reason}))
        candidate.archived_at = m.now()
        candidate.revision += 1  # also when it was already returned, and so not reopened above
        row.changes = [{**c, 'status': 'draft', 'workspace_id': workspace.id, 'urgency': None, 'submitted_at': None,
                        'return_note': None}
                       if c['workspace_id'] == candidate.id else c for c in row.changes]
        row.revision += 1
        workspace.revision += 1
        history(db, actor, 'publication_change_lists', row, value.reason)
        return pending(db, actor, publication.id)
    if command.kind == 'publication.changes.submit':
        return submit(db, actor, row, workspace, command)
    if command.kind == 'publication.change.undo':
        return undo(db, actor, row, workspace, command)
    value = s.PublicationChangeInput.model_validate(command.payload)
    issued = next((r for r in schedule.in_force_snapshot(db, publication)['shifts'] if r['id'] == value.shift_id), None)
    require(issued is not None and aware(issued['end']) > m.now(), 'NOT_FOUND', 'Choose a current published session', 404)
    rows = workspace_shifts(db, workspace.id)
    source = mapped_shift(rows, issued)
    require(not source['locked'] and not source['cancelled'], 'ASSIGNMENT_LOCKED', 'This session cannot be changed', 409)
    target = None
    if value.kind in {'move', 'swap'}:
        destination = next((r for r in publication.snapshot['shifts'] if r['id'] == value.target_shift_id), None)
        require(destination is not None, 'NOT_FOUND', 'Choose a target session on this publication', 404)
        target = mapped_shift(rows, destination)
        require(target['id'] != source['id'] and not target['locked'] and not target['cancelled'],
                'INVALID_CHANGE', 'Choose a different open, unlocked session', 409)
    ids = {source['id']} | ({target['id']} if target else set())
    require(not any(c['status'] in {'submitted', 'approved'} and ids & {r['id'] for r in c['after']} for c in row.changes),
            'CHANGE_IN_REVIEW', 'Withdraw the submitted change before editing its sessions', 409)
    before = workspace_content(db, workspace)
    kept = copy.deepcopy([source, *([target] if target else [])])
    seats, data = [], None
    require(value.supervisor_person_id is None or value.kind in {'replace', 'add'}, 'SUPERVISOR_SELECTION_INVALID',
            'Only Replace and Add name a supervisor', 422)
    if value.kind in {'replace', 'absence', 'move', 'swap'}:
        assignment = db.get(m.Assignment, value.assignment_id)
        require(assignment is not None and assignment.shift_id == issued['id'], 'NOT_FOUND', 'Choose a person on this session', 404)
        seats.append(participant(source['participants'], assignment)['id'])
    if value.kind == 'cancel':
        require(value.assignment_id is None, 'SESSION_ACTION_REQUIRED', 'Cancel session is a session-level action')
    elif value.kind in {'replace', 'add'}:
        require(value.person_id is not None, 'PERSON_REQUIRED', 'Choose a replacement')
        from apps.api.auth import person_access
        person_access(db, actor, value.person_id)
    elif value.kind == 'swap':
        other = db.get(m.Assignment, value.target_assignment_id)
        require(other is not None and other.shift_id == destination['id'], 'NOT_FOUND', 'Choose a target assignment', 404)
        seats.append(participant(target['participants'], other)['id'])
    if value.kind in {'replace', 'add', 'move', 'swap'}:
        data = domain_snapshot(db, workspace)
    changed = changed_sessions(db, value, kept, seats, data,
                               planning.assignment_source(actor, 'swap' if value.kind == 'swap' else 'manual'))
    if value.kind in {'replace', 'add', 'move', 'swap'}:
        blockers = change_assignment_blockers(data, kept, changed)
        require(not blockers, 'PERSON_UNAVAILABLE',
                'A published change cannot assign someone during leave or an external rotation', 409,
                {'findings': blockers})
    restore_rows(db, actor, workspace, changed)
    if value.supervisor_person_id:
        planning.require_pairing_authority(db, actor, workspace, [
            row for row in workspace_shifts(db, workspace.id) if row['id'] == source['id']], planning.saved_sessions(before))
    absences = []
    if value.kind == 'absence' or value.kind == 'replace' and value.absence_reason:
        old = db.get(m.Assignment, value.assignment_id)
        absences.append({'id': command_id(db), 'person_id': old.person_id, 'start': aware(old.start).isoformat(),
                         'end': aware(old.end).isoformat(), 'kind': 'actual_absence',
                         'private_reason': value.absence_reason or value.reason})
    change = {'id': command_id(db), **value.model_dump(mode='json'), 'status': 'draft', 'workspace_id': workspace.id,
              'created_at': m.now().isoformat(), 'actor_id': actor.identity_id, 'before': kept, 'after': workspace_shifts(db, workspace.id),
              'availability_ids': [], 'absences': absences}
    change['after'] = [r for r in change['after'] if r['id'] in ids]
    row.changes = [*row.changes, change]
    states = {sh['id']: sh for sh in project_series_shifts(db, workspace, workspace_shifts(db, workspace.id))}
    change['after'] = [states[sh['id']] for sh in change['after']]
    row.changes = [*row.changes[:-1], change]
    row.revision += 1
    # Record the final change-list revision before the check captures catalogue currency.
    history(db, actor, 'publication_change_lists', row, value.reason)
    result = planning.changed(db, actor, workspace, before, value.reason)
    return {**result, 'change': public_changes(SimpleNamespace(changes=[change]), result['validation'], db=db, actor=actor)[0],
            'changes': public_changes(row, result['validation'], db=db, actor=actor),
            'urgent_route': urgent_route(db, workspace), **review_payload(db, workspace, actor)}


def undo(db, actor, row, workspace, command):
    value = s.PublicationChangeUndo.model_validate(command.payload)
    changes = copy.deepcopy(row.changes)
    change = next((c for c in changes if c['id'] == value.change_id), None)
    if change is not None and change.get('ended'):
        # An ended change is already off the rota; this only takes its line off the list.
        change['ended'] = {**change['ended'], 'dismissed': True}
        row.changes, row.revision, workspace.revision = changes, row.revision + 1, workspace.revision + 1
        history(db, actor, 'publication_change_lists', row, value.reason)
        return pending(db, actor, row.publication_id)
    require(change is not None and change['status'] == 'draft', 'CHANGE_IN_REVIEW', 'Only an unsent change can be undone', 409)
    ids = {r['id'] for r in change['after']}
    index = changes.index(change)
    require(not any(active_change(c) and ids & {r['id'] for r in c['after']} for c in changes[index + 1:]),
            'CHANGE_HAS_DEPENDENTS', 'Undo the later change to this session first', 409)
    before = workspace_content(db, workspace)
    restore_rows(db, actor, workspace, change['before'])
    for aid in change['availability_ids']:
        absence = db.get(m.Availability, aid)
        absence.retracted, absence.revision = True, absence.revision + 1
        history(db, actor, 'availability', absence, value.reason)
        bump_inputs(db, actor, availability=True)
    change['status'] = 'withdrawn'
    change.pop('return_note', None)
    row.changes, row.revision = changes, row.revision + 1
    history(db, actor, 'publication_change_lists', row, value.reason)
    result = planning.changed(db, actor, workspace, before, value.reason)
    return {**result, 'changes': public_changes(row, result['validation'], db=db, actor=actor)}


def submit(db, actor, row, workspace, command):
    value = s.PublicationChangesSubmit.model_validate(command.payload)
    draft = [c for c in row.changes if c['status'] == 'draft']
    selected = [c for c in draft if value.change_ids is None or c['id'] in value.change_ids]
    require(selected and (value.change_ids is None or {c['id'] for c in selected} == set(value.change_ids)),
            'CHANGE_SELECTION', 'Choose current unsent changes')
    require(not any(c['status'] in {'submitted', 'approved'} for c in row.changes),
            'CHANGE_IN_REVIEW', 'Finish or withdraw the existing review first', 409)
    require(len(selected) == len(draft) or value.urgency == 'urgent', 'CHANGE_SELECTION', 'Only urgent changes may be sent alone')
    chosen = {sh['id'] for c in selected for sh in c['after']}
    require(not any(chosen & {sh['id'] for sh in c['after']} for c in draft if c not in selected),
            'CHANGE_HAS_DEPENDENTS', 'Send related changes to the same session together', 409)
    publication = db.get(m.Publication, row.publication_id)
    candidate = new_workspace(db, actor, publication)
    candidate.urgency, candidate.urgency_reason = value.urgency, value.reason if value.urgency == 'urgent' else ''
    rows = workspace_shifts(db, candidate.id)
    edits, aliases = [], {}
    for sh in workspace_shifts(db, workspace.id):
        if sh['id'] not in chosen:
            continue
        target = mapped_shift(rows, sh)
        aliases[sh['id']] = target['id']
        edits.append({**sh, 'id': target['id'], 'participants': [{**p, 'id': command_id(db), 'shift_id': target['id']} for p in sh['participants']]})
    restore_rows(db, actor, candidate, edits)
    for author_id in {c['actor_id'] for c in selected}:
        db.add(m.ChangeSet(workspace_id=candidate.id, before_snapshot=workspace_content(db, candidate),
            resulting_content_revision=candidate.content_revision, actor_id=author_id, reason=value.reason, undone=True))
    selected_ids = {c['id'] for c in selected}
    row.changes = [{**c, 'workspace_id': candidate.id,
                    'submitted_session_ids': {sh['id']: aliases[sh['id']] for sh in c['after']}}
                   if c['id'] in selected_ids else c for c in row.changes]
    result = planning.lifecycle(db, actor, s.Command(kind='workspace.submit', target_id=candidate.id,
        expected_revision=candidate.revision, payload={'reason': value.reason}))
    check = candidate.validation
    review_organisation = planning._lock_review_check_inputs(db, actor, check)
    row.changes = [{**c, 'status': 'submitted', 'workspace_id': candidate.id,
                    'urgency': value.urgency, 'submitted_at': candidate.submitted_at.isoformat(),
                    'return_note': None, 'send_again': False}
                   if c['id'] in selected_ids else c for c in row.changes]
    row.revision += 1
    workspace.revision += 1
    history(db, actor, 'publication_change_lists', row, value.reason)
    manifest = check['input_manifest']
    hint = manifest['dirty_hint']
    # The transaction holds the input lock through this final change-list write.
    dirty = {**hint, 'input_revision': review_organisation.input_revision,
             'availability_revision': review_organisation.availability_revision}
    if 'department_revisions' in dirty:
        department = db.get(m.Department, candidate.department_id)
        dirty['department_revisions'] = [
            [ident, revision, department.catalogue_revision if ident == department.id else catalogue]
            for ident, revision, catalogue in dirty['department_revisions']]
    if dirty != hint:
        candidate.validation = {**check, 'input_manifest': {**manifest, 'dirty_hint': dirty}}
    return {**result, 'validation': candidate.validation,
            'changes': public_changes(row, candidate.validation, db=db, actor=actor)}


def carried_reasons(db, workspace):
    """The people of a change whose reason was given for somebody else or another duty, as changes were stored before
    reasons stayed with their person: they neither held the duty with it, nor was it typed in this draft.

    Every draft based on a publication with a change list is asked: a withdrawn and restored one is no longer in the list."""
    if not workspace.base_publication_id or change_list(db, workspace.base_publication_id) is None:
        return []
    seats = [(shift, seat) for shift, seat in db.execute(
        select(m.Shift, m.Assignment).join(m.Assignment, m.Assignment.shift_id == m.Shift.id)
        .where(m.Shift.workspace_id == workspace.id, m.Assignment.override_reason.is_not(None)))
        if seat.source_at is None or aware(seat.source_at) < aware(workspace.created_at)]
    if not seats:
        return []
    issued = db.get(m.Publication, workspace.base_publication_id).snapshot['shifts']
    held = {(sh.get('lineage_id') or sh['id'], p['person_id'], p.get('override_reason')) for sh in issued for p in sh['participants']}
    return [seat for shift, seat in seats if (shift.lineage_id or shift.id, seat.person_id, seat.override_reason) not in held]


def drop_carried_reasons(db, workspace):
    seats = carried_reasons(db, workspace)
    for seat in seats:
        seat.override_reason = None
        seat.revision += 1
    if seats:
        workspace.validation = None  # the reason is no part of the check's fingerprint
    return bool(seats)


def require_own_reasons(db, workspace):
    require(not carried_reasons(db, workspace), 'REASON_OF_ANOTHER_PERSON',
            'This change still carries a reason that was given for another person or duty. '
            'Reopen it, check it and submit it again.', 409)


def on_reviewed(db, actor, workspace, reason):
    if workspace.status == 'draft':
        drop_carried_reasons(db, workspace)
    row = change_list(db, workspace.base_publication_id) if workspace.base_publication_id else None
    if row and any(c['workspace_id'] == workspace.id for c in row.changes):
        note = workspace.return_note if workspace.status == 'draft' else None
        row.changes = [{**c, 'status': workspace.status,
                        'return_note': note}
                       if c['workspace_id'] == workspace.id else c for c in row.changes]
        row.revision += 1
        history(db, actor, 'publication_change_lists', row, reason)
        if workspace.status == 'approved':
            # SW3-B-08: one notice per person per amendment naming each absence (one per changed duty read as duplicates).
            # A change approved again after it was reopened or restored names the same absences: that notice stands.
            for person, spans in absences_by_person(row, workspace).items():
                key = f"absence-approved:{workspace.id}:{person}"
                if db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == key)) is None:
                    outbox(db, actor, key, 'absence_approved',
                           {'person_id': person, 'workspace_id': workspace.id,
                            'start': spans[0]['start'], 'end': spans[-1]['end'], 'spans': spans})


def absences_by_person(row, workspace, status=None):
    """The amendment's staged absences per person, earliest first (start/end only: never a private reason)."""
    spans = {}
    for change in row.changes:
        if change['workspace_id'] == workspace.id and (status is None or change['status'] == status):
            for absence in change.get('absences', []):
                spans.setdefault(absence['person_id'], []).append({'start': str(absence['start']), 'end': str(absence['end'])})
    return {person: sorted(rows, key=lambda r: r['start']) for person, rows in spans.items()}


def materialize_absences(db, actor, workspace, row, reason):
    # Same transaction, after all publication gates and before ledgers read the approved facts.
    changed = False
    for change in row.changes if row else []:
        if change['workspace_id'] == workspace.id and change['status'] == 'approved':
            for staged in change.get('absences', []):
                absence = m.Availability(**{**staged, 'start': aware(staged['start']), 'end': aware(staged['end'])},
                    department_id=workspace.department_id, recorded_by=change['actor_id'])
                db.add(absence)
                changed = True
                history(db, actor, 'availability', absence, reason)
                bump_inputs(db, actor, availability=True)
    # SW3-B-08: one "recorded" notice per person per amendment, naming each absence.
    for person, spans in (absences_by_person(row, workspace, 'approved') if row else {}).items():
        outbox(db, actor, f"availability-published:{workspace.id}:{person}", 'availability', {'person_id': person, 'spans': spans})
    return changed


def on_published(db, actor, workspace, publication, row, reason):
    if not workspace.base_publication_id:
        return {}
    person_changes = personal_changes(db, db.get(m.Publication, workspace.base_publication_id), publication)
    if row:
        row.changes = [{**c, 'status': 'published'} if c['workspace_id'] == workspace.id else c for c in row.changes]
        row.revision += 1
        history(db, actor, 'publication_change_lists', row, reason)
        from .carried_changes import continue_waiting
        continue_waiting(db, actor, workspace, publication, row, reason)
    continue_swaps(db, actor, db.get(m.Publication, workspace.base_publication_id), publication)
    return person_changes


def staged_availability(db, workspace):
    """Pending absence facts belong only to their hidden list or submitted candidate."""
    if not workspace.base_publication_id or workspace.status in {'published', 'superseded'}:
        return []
    row = change_list(db, workspace.base_publication_id)
    return [{key: val for key, val in absence.items() if key != 'private_reason'} | {'counts_as_unavailable': True, 'retracted': False}
            for change in row.changes if change['status'] in {'draft', 'submitted', 'approved'}
            and (workspace.id == row.workspace_id or workspace.id == change['workspace_id'])
            for absence in change.get('absences', [])] if row else []


def personal_changes(db, previous, publication):
    """Own before/after duties, prepared once per publication for bounded notification delivery."""
    before, after = (schedule.in_force_snapshot(db, pub)['shifts'] for pub in (previous, publication))
    return personal_shift_changes(before, after, previous.snapshot, publication.snapshot)


def personal_shift_changes(before, after, before_snapshot, after_snapshot):
    result = {}
    for change in delta(before, after):
        for side, key, snapshot in (('before', 'removed', before_snapshot), ('after', 'added', after_snapshot)):
            shift = change[side]
            if not shift or shift.get('cancelled') or shift.get('closed'):
                continue
            service_ids = sorted(shift['service_ids'])
            for person in shift['participants']:
                entry = {k: person[k] for k in ('start', 'end', 'participation', 'overtime')}
                entry.update(type=shift['type_snapshot']['name'], location=snapshot['locations'][shift['location_id']]['name'],
                             segments=person.get('segments', []), location_id=shift['location_id'], service_ids=service_ids,
                             services=[snapshot['services'][sid]['name'] for sid in service_ids])
                result.setdefault(person['person_id'], {'removed': [], 'added': []})[key].append(entry)
    return {pid: change for pid, change in result.items() if change['removed'] != change['added']}


def reported_duties(db, department_id, *filters):
    """The recorded assignment, then matching reservations in direct published amendments."""
    R, A, S, P = m.RequestRecord, m.Assignment, m.Shift, m.Publication
    action = R.details['replace_action']
    duties = (select(R.id.label('request_id'), P.id.label('publication_id'),
                     S.id.label('shift_id'), A.id.label('assignment_id'))
              .select_from(R).join(A, A.id == action['assignment_id'].as_string())
              .join(S, S.id == A.shift_id).join(P, P.workspace_id == S.workspace_id)
              .where(R.department_id == department_id, P.department_id == department_id,
                     R.kind == 'absence_report', R.status.in_(('submitted', 'approved')),
                     R.person_id == A.person_id, R.start == A.start, R.end == A.end,
                     P.id == action['publication_id'].as_string(),
                     S.id == action['shift_id'].as_string(), *filters).cte(recursive=True))
    # These predecessor IDs already passed the scoped query. Match only those exact rows.
    shifts, assignments = S.__table__, A.__table__
    old_shift, old_assignment = shifts.alias('reported_shift'), assignments.alias('reported_assignment')

    def services(shift):
        return select(m.ShiftService.service_id).where(m.ShiftService.shift_id == shift.c.id).correlate(shift)

    def same_values(left, right):
        return ~left.except_(right).exists() & ~right.except_(left).exists()

    def same_json(model, old, field):
        left, right = model.c[field], old.c[field]
        # Snapshot objects can carry the same fields in another order. Array order is significant.
        if db.get_bind().dialect.name == 'postgresql':
            from sqlalchemy.dialects.postgresql import JSONB
            return cast(left, JSONB) == cast(right, JSONB)

        def entries(column, owner):
            rows = func.json_tree(column).table_valued('fullkey', 'type', 'atom')
            return select(rows.c.fullkey, rows.c.type, rows.c.atom).correlate(owner)

        return (cast(left, Text) == cast(right, Text)) | same_values(entries(left, model), entries(right, old))

    def unique_lineage(shift):
        sibling = shifts.alias()
        return ~select(sibling.c.id).where(sibling.c.workspace_id == shift.c.workspace_id, sibling.c.id != shift.c.id,
            func.coalesce(sibling.c.lineage_id, sibling.c.id) == func.coalesce(shift.c.lineage_id, shift.c.id)
        ).correlate(shift).exists()

    old_services, new_services = services(old_shift), services(shifts)
    return duties.union_all(
        select(duties.c.request_id, P.id, S.id, A.id).select_from(duties)
        .join(old_shift, old_shift.c.id == duties.c.shift_id)
        .join(old_assignment, old_assignment.c.id == duties.c.assignment_id)
        .join(P, P.supersedes_id == duties.c.publication_id)
        .join(S, S.workspace_id == P.workspace_id).join(A, A.shift_id == S.id)
        .where(P.department_id == department_id, S.cancelled.is_(False),
               S.lineage_id == func.coalesce(old_shift.c.lineage_id, old_shift.c.id),
               S.start == old_shift.c.start, S.end == old_shift.c.end, S.location_id == old_shift.c.location_id,
               unique_lineage(old_shift), unique_lineage(shifts), S.assignment_type_id == old_shift.c.assignment_type_id,
               S.type_revision == old_shift.c.type_revision, S.series_id.is_not_distinct_from(old_shift.c.series_id),
               S.occurrence_on.is_not_distinct_from(old_shift.c.occurrence_on),
               same_json(shifts, old_shift, 'attributes'), same_json(shifts, old_shift, 'type_snapshot'),
               same_values(old_services, new_services),
               A.person_id == old_assignment.c.person_id, A.start == old_assignment.c.start,
               A.end == old_assignment.c.end, A.participation == old_assignment.c.participation,
               A.overtime == old_assignment.c.overtime, A.team_lead == old_assignment.c.team_lead,
               A.supervisor_person_id.is_not_distinct_from(old_assignment.c.supervisor_person_id),
               same_json(assignments, old_assignment, 'segments')))


def current_reported_duties(db, actor, *filters):
    """In-force, still actionable assignments for Home and coordinator notifications."""
    R, S = m.RequestRecord, m.Shift
    zone = schedule.zone_of(db, actor.department_id)
    at = m.now()
    publications = schedule.running_publications(db, actor.department_id, at.astimezone(ZoneInfo(zone)).date(), zone=zone, light=True)
    if not publications:
        return None
    duties = reported_duties(db, actor.department_id, R.end > at, *filters)
    return (select(duties, R.person_id, R.start.label('start_at'), R.end.label('end_at'),
                   R.status.label('request_status'), S.start.label('shift_start'))
            .select_from(duties).join(R, R.id == duties.c.request_id).join(S, S.id == duties.c.shift_id)
            .where(S.cancelled.is_(False), or_(*(schedule.in_force_clause(p, zone) for p in publications))).subquery())


def current_absence_replacements(db, actor, request_ids):
    """Resolve approved reports to an unchanged assignment still in force."""
    R = m.RequestRecord
    duties = current_reported_duties(db, actor, R.id.in_(request_ids), R.status == 'approved')
    if duties is None:
        return {}
    return {row.request_id: {'key': 'amend_publication', 'publication_id': row.publication_id,
        'shift_id': row.shift_id, 'assignment_id': row.assignment_id, 'start': aware(row.shift_start).isoformat()}
        for row in db.execute(select(duties))}


def absence_attention(db, actor):
    if not actor.permits('coordinator'):
        return None
    duties = current_reported_duties(db, actor)
    if duties is None:
        return None
    d, P = duties.c, m.Person
    query = (select(d.request_id, d.person_id, P.display_name.label('person_name'), d.start_at, d.end_at,
                    d.request_status, d.shift_id, d.assignment_id, d.publication_id)
             .select_from(duties).join(P, P.id == d.person_id))
    source = query.subquery()
    session_filter = select(source.c.shift_id).distinct()
    count = db.scalar(select(func.count()).select_from(session_filter.subquery()))
    ranked = select(source, func.row_number().over(
        partition_by=source.c.shift_id, order_by=(source.c.start_at, source.c.request_id)).label('sample_number')).subquery()
    sample = db.execute(select(ranked).where(ranked.c.sample_number == 1)
                        .order_by(ranked.c.start_at, ranked.c.request_id).limit(5)) if count else []
    return {'key': 'absence_reported', 'count': count, 'session_filter': session_filter, 'sample': [
        {'request_id': rid, 'person_id': pid, 'person': name, 'start': aware(start).isoformat(),
         'end': aware(end).isoformat(), 'status': status, 'replace_action': {
             'key': 'amend_publication', 'publication_id': pub, 'shift_id': sid, 'assignment_id': aid}}
        for rid, pid, name, start, end, status, sid, aid, pub, _ in sample]} if count else None


def followed_duties(previous, publication, wanted):
    """Where each wanted assignment of the previous version stands in the new one: (the same duty's assignment there,
    why the others have none and who newly has exactly that part of the session instead).

    A duty is the same while its session and this person's own part in it are unchanged. Who else works in that session may
    change, their supervisor too: the swap is checked again before it is published, the pairing rules included."""
    def own_part(shift, part):
        return swaps.semantic_content([{**shift, 'participants': [{**part, 'supervisor_person_id': None}]}])
    same, ended = {}, dict.fromkeys(wanted, (swaps.DUTY_CLOSED, frozenset()))
    for old, new in pairs(previous.snapshot['shifts'], publication.snapshot['shifts']):
        for part in old['participants'] if old else ():
            if part['id'] not in ended or new is None or new['cancelled'] or new.get('closed'):
                continue
            own = [p for p in new['participants'] if p['person_id'] == part['person_id']]
            content = own_part(old, part)
            matches = [p['id'] for p in own if own_part(new, p) == content]
            if len(matches) == 1:
                same[part['id']] = matches[0]
                del ended[part['id']]
            else:
                before = {p['person_id'] for p in old['participants']}
                ended[part['id']] = (swaps.DUTY_CHANGED if own else swaps.DUTY_REASSIGNED, frozenset(
                    p['person_id'] for p in new['participants'] if p['person_id'] not in before
                    and own_part(new, {**p, 'person_id': part['person_id']}) == content))
    return same, ended


def _why_ended(row, ended):
    """Why a swap whose duties are not all as they were ends, or None while they are."""
    takers = {row.first_assignment_id: row.recipient_person_id, **(
        {row.second_assignment_id: row.proposer_person_id} if row.second_assignment_id else {})}
    reasons = [ended[a][0] for a in takers if a in ended]
    # The coordinator did by hand what the two had agreed: no news that somebody lost a duty.
    done = [a for a, taker in takers.items() if a in ended and taker in ended[a][1]]
    if done and len(done) == len(reasons):
        return swaps.ALREADY_DONE if len(done) == len(takers) else swaps.PARTLY_DONE
    return next(iter(reasons), None)


def continue_swaps(db, actor, previous, publication):
    """Every swap still under way on the previous version goes on where it was, or ends and says why."""
    S = m.SwapRequest
    on_previous = select(S).where(S.department_id == publication.department_id,
                                  S.publication_id == previous.id).order_by(S.created_at, S.seq)
    for row in list(db.scalars(on_previous.where(swaps.undecided()))):
        swaps.end_undecided(db, row)  # its first duty began while this was being published
    rows = list(db.scalars(on_previous.where(S.status.in_(swaps.OPEN_STATES), swaps.live_until_clause() > m.now())))
    duties = {row.id: [a for a in (row.first_assignment_id, row.second_assignment_id) if a] for row in rows}
    if previous.current:
        # A new rota took over later days. A swap of the days still in force stays, but a change prepared for it holds the
        # other days as well and could never be approved.
        kept = [row for row in rows if all(swaps.in_force(db, previous, db.get(m.Assignment, a)) for a in duties[row.id])]
        for row in kept:
            if row.status == 'reviewing':
                swaps.prepare_again(db, row)
        rows = [row for row in rows if row not in kept]
    if not rows:
        return
    same, ended = followed_duties(previous, publication, {a for row in rows for a in duties[row.id]})
    for row in rows:
        reason = _why_ended(row, ended)
        if previous.current and any(swaps.in_force(db, previous, db.get(m.Assignment, a)) for a in duties[row.id]):
            reason = swaps.DUTIES_APART
        if not (row.open_offer and row.recipient_person_id is None):
            swaps.carry_on(db, row, publication, same, reason)
            continue
        replacement = swaps.successor(row, publication, same) if reason is None else None  # as it stood before it is closed
        row.status, row.revision = 'withdrawn', row.revision + 1
        if replacement is not None:
            db.add(replacement)
            db.flush()
            swaps.event(db, actor, replacement, 'reopened', 'Unchanged offered duty continued on the successor publication')
        else:
            outbox(db, actor, f'swap:{row.id}:{row.revision}:rota_changed', 'swap',
                {'swap_id': row.id, 'person_ids': [row.proposer_person_id], 'notice': 'rota_changed'})


def _changed_by(later, publication_id):
    """`later` is a change of that very version. A rota that takes an archived one's place supersedes it too, but nothing
    of the archived one goes on in it."""
    return and_(later.supersedes_id == publication_id, select(m.Workspace.id).where(
        m.Workspace.id == later.workspace_id, m.Workspace.base_publication_id == publication_id).correlate_except(m.Workspace).exists())


def _ended_earlier():
    """Swaps both people had taken part in that an earlier release left open on a version replaced before their deadline.
    This release closes them when it publishes (continue_swaps), so nothing else is stored like this."""
    S, P, D, later = m.SwapRequest, m.Publication, m.Department, aliased(m.Publication)
    return (select(S).join(P, P.id == S.publication_id).join(D, D.id == S.department_id)
            .where(S.status.in_(('counteroffered', *swaps.AGREED_STATES)), P.current.is_(False), swaps.first_start_clause() > m.now(),
                   select(later.id).where(_changed_by(later, P.id), later.created_at < S.expires_at).correlate(P, S).exists()))


def organisations_with_ended_earlier(db):
    return swaps.organisations_with(db, ('counteroffered', *swaps.AGREED_STATES))


def _ended_earlier_key(department_id, person_id):
    # Unique in the outbox: one such notice for each person, whichever worker comes first and however often one starts.
    return f'swap-ended-earlier:{department_id}:{person_id}'


def _current_version(db, publication_id):
    """The version of the rota that is published now, following the amendments of this one."""
    P = m.Publication
    while (row := db.execute(select(P.id, P.current).where(P.id == publication_id)).first()) is not None and not row.current:
        publication_id = db.scalar(select(P.id).where(_changed_by(P, row.id)))
    publication = db.get(P, row.id) if row is not None else None
    return publication if publication is not None and schedule.is_current(db, publication) else None


def ended_earlier(db, organisation_id):
    """(department, person) -> the swaps an earlier release ended without a word when another change was published, where
    offering them again makes sense: every duty is still ahead on the current rota and still its person's, both people may
    take part, and none of the duties was offered or swapped since. Reads only: no stored swap changes."""
    S, A = m.SwapRequest, m.Assignment
    found, by_version = defaultdict(list), defaultdict(list)
    for row in db.scalars(_ended_earlier().where(m.Department.organisation_id == organisation_id).order_by(S.created_at, S.seq)):
        by_version[row.publication_id].append(row)
    for publication_id, rows in by_version.items():
        current = _current_version(db, publication_id)
        if current is None:
            continue
        same, _ = followed_duties(db.get(m.Publication, publication_id), current,
                                  {a for row in rows for a in (row.first_assignment_id, row.second_assignment_id) if a})
        for row in rows:
            old = [db.get(A, a) for a in (row.first_assignment_id, row.second_assignment_id) if a]
            if not all(a.id in same and swaps.in_force(db, current, db.get(A, same[a.id])) for a in old):
                continue
            if not (swaps.staff_identity(db, row.proposer_id, row.proposer_person_id, row.department_id)
                    and swaps.staff_identity(db, row.recipient_id, row.recipient_person_id, row.department_id)):
                continue
            # By person and start, as each version of the rota has its own assignments.
            if db.scalar(select(S.id).join(A, or_(A.id == S.first_assignment_id, A.id == S.second_assignment_id)).where(
                    S.department_id == row.department_id, S.id != row.id, S.created_at >= row.created_at,
                    or_(*(and_(A.person_id == a.person_id, A.start == a.start) for a in old))).limit(1)):
                continue
            for person_id in (row.proposer_person_id, row.recipient_person_id):
                # Each reader's own duty; whoever was to take a give-away has none in it.
                duty = swaps.summary(current, same[next((a for a in old if a.person_id == person_id), old[0]).id])
                found[row.department_id, person_id].append({
                    'publication_id': current.id, 'shift_id': db.get(A, duty['assignment_id']).shift_id,
                    'begins': min(aware(a.start) for a in old).isoformat(),
                    'duty': {key: duty[key] for key in ('type', 'location', 'start', 'end')}})
    return {key: sorted(entries, key=lambda entry: entry['duty']['start']) for key, entries in found.items()
            if db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == _ended_earlier_key(*key))) is None}


def tell_ended_earlier(db, department_id, person_id, entries):
    """One notice for this person about all of them, once. The writer's lock orders two workers, and the key is unique."""
    key = _ended_earlier_key(department_id, person_id)
    if db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == key)) is not None:
        return False
    outbox(db, swaps.system_actor(db, department_id), key, 'swap', {'person_ids': [person_id], 'notice': 'ended_earlier',
        'duties': [entry['duty'] for entry in entries], 'duty_start': max(entry['begins'] for entry in entries),
        # The link follows this duty to the version that is current when it is opened.
        'publication_id': entries[0]['publication_id'], 'shift_id': entries[0]['shift_id']})
    return True


def report_settings(db, actor):
    row = db.scalar(select(m.AbsenceReportSettings).where(m.AbsenceReportSettings.department_id == actor.department_id))
    return {'document_required': row.document_required if row else False, 'revision': row.revision if row else 1}


def save_report_settings(db, actor, command):
    require_role(actor, 'admin')
    value = s.AbsenceReportSettingsInput.model_validate(command.payload)
    row = db.scalar(select(m.AbsenceReportSettings).where(m.AbsenceReportSettings.department_id == actor.department_id))
    expected(row or SimpleNamespace(revision=1), command.expected_revision)
    if row is None:
        row = m.AbsenceReportSettings(department_id=actor.department_id, document_required=False, revision=1)
        db.add(row)
        db.flush()
        history(db, actor, 'absence_report_settings', row, value.reason)
    previous = row.document_required
    row.document_required, row.revision = value.document_required, row.revision + 1
    history(db, actor, 'absence_report_settings', row, value.reason)
    return {**report_settings(db, actor), 'undo': {'kind': 'absence_report.settings', 'expected_revision': row.revision,
            'payload': {'document_required': previous, 'reason': value.reason}}}


def own_absence_summary(row, actor):
    if row.kind != 'absence_report' or not actor.person_id or row.person_id != actor.person_id:
        return {}
    details = row.details or {}
    assignment_id = (details.get('replace_action') or {}).get('assignment_id')
    if not assignment_id:
        return {}
    from .leave_disclosure import canonical_absence_category, leave_wording
    wording = leave_wording(None, actor, row, own=True)
    category = details.get('reporter_category')
    return s.OwnAbsenceReportSummary(assignment_id=assignment_id, created_at=row.created_at,
        absence_category=canonical_absence_category(category),
        note=wording.get('note')).model_dump(mode='json', exclude_none=True)


def create_absence_report(db, actor, command):
    require_role(actor, 'staff')
    person_id = swaps.own_person(db, actor)
    value = s.AbsenceReportInput.model_validate(command.payload)
    publication = scoped(db, m.Publication, value.publication_id, actor)
    assignment = db.get(m.Assignment, value.assignment_id)
    shift = db.get(m.Shift, assignment.shift_id) if assignment else None
    require(assignment is not None and shift is not None and shift.workspace_id == publication.workspace_id
            and assignment.person_id == person_id, 'SWAP_ASSIGNMENT_NOT_FOUND', 'Choose your own published assignment', 404)
    require(publication.current and not shift.cancelled and aware(assignment.end) > m.now()
            and swaps.in_force(db, publication, shift), 'ABSENCE_DUTY_UNAVAILABLE', 'Choose a current duty that has not ended', 409)
    settings = report_settings(db, actor)
    require(not settings['document_required'] or bool((value.document_reference or '').strip()),
            'ABSENCE_DOCUMENT_REQUIRED', 'A supporting document reference is required')
    R = m.RequestRecord
    duties = reported_duties(db, actor.department_id, R.person_id == person_id,
                            R.start == assignment.start, R.end == assignment.end)
    duplicate = db.scalar(select(duties.c.request_id).where(duties.c.assignment_id == assignment.id))
    require(duplicate is None, 'REQUEST_DUPLICATE', 'This absence has already been reported', 409)
    action = {'key': 'amend_publication', 'publication_id': publication.id, 'shift_id': shift.id,
              'assignment_id': assignment.id}
    request = m.RequestRecord(department_id=actor.department_id, person_id=person_id, kind='absence_report',
        start=assignment.start, end=assignment.end, private_reason=value.reason, created_by=actor.identity_id,
        details={'replace_action': action, 'availability_kind': 'actual_absence', 'leave_type': '',
                 'note': value.note, 'document_reference': value.document_reference, 'document_policy': settings,
                  **({'reporter_category': value.category} if value.category is not None else {})})
    db.add(request)
    db.flush()
    outbox(db, actor, 'request:' + request.id, 'request',
           {'request_id': request.id, 'person_id': person_id, 'request_status': request.status, 'request_kind': request.kind})
    from .availability import absence_report_record
    return {'record': absence_report_record(request, actor, db), 'warnings': [],
            'message': 'Reported. An approver decides the absence; the coordinator arranges replacement cover.'}

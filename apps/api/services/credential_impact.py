"""Duties affected by changes to clinical credentials and their cover."""
from collections import defaultdict
from zoneinfo import ZoneInfo
from sqlalchemy import select
from apps.api import models as m
from packages.domain.time import aware, local_midnight
from .common import neutral_rota_name, outbox
from . import schedule


def impact(sessions):
    sessions.sort(key=lambda row: (aware(row['start']), row.get('assignment_id', row['shift_id'])))
    return {'count': len(sessions), 'sessions': sessions}


def coverage(published, drafts):
    return {'published_impact': impact(published), 'draft_impact': impact(drafts)}


def eligibility_losses(db, actor, credential, before=None, *, proposed_dates=None):
    """Compare the same assignments with the saved and trial relationship."""
    results = {key: affected(db, actor, credential, drafts=draft, proposed_dates=proposed_dates)
               for key, draft in (('published_impact', False), ('draft_impact', True))}
    if before is None:
        return results
    lost = {}
    for key, group in results.items():
        already_uncovered = {row['assignment_id'] for row in before[key]['sessions']}
        lost[key] = [row for row in group['sessions'] if row['assignment_id'] not in already_uncovered]
    return coverage(lost['published_impact'], lost['draft_impact'])


def _grant_hits(db, actor, credential, previous_grant, by_workspace):
    """Upcoming published duties with lost cover or changed team lead groups."""
    from apps.api.serialization import record
    from apps.api.snapshots import domain_snapshot, snapshot_inputs
    from packages.domain.conditions import active_rules
    from packages.domain.leadership import ordered_group_memberships
    from packages.domain.recurrence import inactive
    from packages.domain.validation import cover_role_changed, cover_role_context, effective_type_definition

    now = m.now()
    S, A = m.Shift, m.Assignment
    pid = credential.person_id
    ids = set(db.scalars(select(S.workspace_id).join(A, A.shift_id == S.id).where(
        S.workspace_id.in_(by_workspace), S.cancelled.is_(False), A.person_id == pid, A.end > now).distinct()))
    if not ids:
        return []
    shared = snapshot_inputs(db, db.get(m.Organisation, actor.organisation_id))
    # Bulk commands can change several unflushed grants before calculating impact.
    G = m.CapabilityGrant
    scoped_grants = list(db.scalars(select(G).where(G.department_id == actor.department_id, G.person_id == pid)))
    scoped_grants += [r for r in db.new if isinstance(r, G) and r.department_id == actor.department_id and r.person_id == pid]
    current = {r.id: record(r) for r in scoped_grants if r not in db.deleted}
    person = db.get(m.Person, pid)
    hits = []
    for wid in sorted(ids):
        pub = by_workspace[wid]
        workspace = db.get(m.Workspace, wid)
        base = domain_snapshot(db, workspace, current_scheduling=True, operational=True, shared_inputs=shared,
                               include_fairness=False, include_objectives=False, include_manifest=False)
        other = [g for g in base['grants'] if g['department_id'] != actor.department_id or g['person_id'] != pid]
        after = {**base, 'grants': [*other, *current.values()]}
        previous = {**current, credential.id: previous_grant}
        before = {**base, 'grants': [*other, *previous.values()]}
        inputs = cover_role_context(after, active_rules(after), grants=after['grants'])
        issued = cover_role_context(before, active_rules(before), grants=before['grants'])
        focus = set(base['focus_ids'])
        for duty in base['shifts']:
            if duty['id'] not in focus or inactive(duty):
                continue
            assignments = [p for p in duty['participants'] if p['person_id'] == pid and aware(p['end']) > now]
            if not assignments:
                continue
            definition = effective_type_definition(inputs, duty)
            groups_changed = ordered_group_memberships(inputs, duty) != ordered_group_memberships(issued, duty)
            for assignment in assignments:
                if groups_changed or cover_role_changed(inputs, issued, duty, assignment, definition, loss_only=True):
                    hits.append({'publication_id': pub.id, 'shift_id': duty['id'], 'assignment_id': assignment['id'],
                                 'person_id': pid, 'person': person.display_name, 'type': duty['type_snapshot']['name'],
                                 'service_id': credential.service_id, 'start': aware(assignment['start']).isoformat(),
                                 'end': aware(assignment['end']).isoformat()})
    return hits


def affected(db, actor, credential, *, notify=False, proposed_dates=None, drafts=False, previous_grant=None):
    bulk = db.info.get('bulk') if not drafts else None
    context = bulk.get('credential_impact') if bulk is not None else None
    if context is None:
        zone = schedule.zone_of(db, actor.department_id)
        if drafts:
            from .workspace_access import shared_clause
            W = m.Workspace
            workspaces = db.execute(select(W.id, W.name, W.status).where(W.department_id == actor.department_id,
                W.archived_at.is_(None), W.status.in_(('draft', 'submitted', 'approved')), shared_clause(),
                W.id.not_in(select(m.PublicationChangeList.workspace_id).where(
                    m.PublicationChangeList.department_id == actor.department_id))))
            by_workspace = {w.id: w for w in workspaces}
        else:
            pubs = schedule.current_publications(db, [actor.department_id], m.now().astimezone(ZoneInfo(zone)).date(), light=True)
            by_workspace = {p.workspace_id: p for p in pubs}
        context = {'zone': zone, 'by_workspace': by_workspace}
        if bulk is not None:
            bulk['credential_impact'] = context
    zone, by_workspace = context['zone'], context['by_workspace']
    if not by_workspace:
        return {'count': 0, 'sessions': []}
    if previous_grant is not None:
        hits = _grant_hits(db, actor, credential, previous_grant, by_workspace)
        return _result(db, actor, credential, hits, notify=notify)
    S, A = m.Shift, m.Assignment
    if bulk is not None:
        if 'assignments' not in context:
            context['assignments'], context['eligibilities'] = defaultdict(list), defaultdict(list)
            context['people'] = {}
            for shift, assignment, service, person in db.execute(select(S, A, m.ShiftService.service_id, m.Person)
                    .join(A, A.shift_id == S.id).join(m.ShiftService, m.ShiftService.shift_id == S.id)
                    .join(m.Person, m.Person.id == A.person_id)
                    .where(S.workspace_id.in_(by_workspace), S.cancelled.is_(False), A.end > m.now())):
                context['assignments'][assignment.person_id, service].append((shift, assignment))
                context['people'][assignment.person_id] = person
            for eligibility in db.scalars(select(m.Eligibility).where(m.Eligibility.department_id == actor.department_id)):
                context['eligibilities'][eligibility.person_id, eligibility.service_id].append(eligibility)
        key = credential.person_id, credential.service_id
        rows = context['assignments'][key]
        records = [*context['eligibilities'][key], *(row for row in db.new if isinstance(row, m.Eligibility)
            and row.department_id == actor.department_id and (row.person_id, row.service_id) == key)]
    else:
        rows = db.execute(select(S, A).join(A, A.shift_id == S.id).where(S.workspace_id.in_(by_workspace),
            S.cancelled.is_(False), A.person_id == credential.person_id, A.end > m.now(),
            S.id.in_(select(m.ShiftService.shift_id).where(m.ShiftService.service_id == credential.service_id))))
        records = list(db.scalars(select(m.Eligibility).where(m.Eligibility.department_id == actor.department_id,
            m.Eligibility.person_id == credential.person_id, m.Eligibility.service_id == credential.service_id)))
    if proposed_dates is not None:
        from types import SimpleNamespace
        records = [SimpleNamespace(starts_on=proposed_dates.get('starts_on', credential.starts_on),
                                   ends_on=proposed_dates.get('ends_on', credential.ends_on)) if r.id == credential.id else r
                   for r in records]
    spans = sorted(((local_midnight(r.starts_on, zone), local_midnight(r.ends_on, zone) if r.ends_on else None)
                    for r in records if r not in db.deleted and not getattr(r, 'withdrawn', False)), key=lambda pair: pair[0])
    if bulk is not None and not rows:
        return {'count': 0, 'sessions': []}
    people = context.setdefault('people', {}) if bulk is not None else {}
    person = people.get(credential.person_id) or db.info.get('bulk_relationship_references', {}).get((m.Person, credential.person_id))
    if person is None:
        person = next((row for row in db.info.get('bulk_preloaded_rows', [])
                       if isinstance(row, m.Person) and row.id == credential.person_id), None)
    if person is None:
        person = db.get(m.Person, credential.person_id)
    people[credential.person_id] = person
    person_name = person.display_name
    hits = []
    for shift, assignment in rows:
        owner = by_workspace[shift.workspace_id]
        if not drafts and owner.effective_until and aware(shift.start) >= local_midnight(owner.effective_until, zone):
            continue
        covered = aware(assignment.start)
        for start, end in spans:
            if start > covered:
                break
            if end is None:
                covered = aware(assignment.end)
                break
            covered = max(covered, end)
        if covered >= aware(assignment.end):
            continue
        reference = ({'workspace_id': owner.id, 'rota_name': neutral_rota_name(owner.name), 'status': owner.status} if drafts else
                     {'publication_id': owner.id})
        hits.append({**reference, 'shift_id': shift.id, 'assignment_id': assignment.id,
                     'person_id': assignment.person_id, 'person': person_name,
                     'type': shift.type_snapshot['name'], 'service_id': credential.service_id,
                     'start': aware(assignment.start).isoformat(), 'end': aware(assignment.end).isoformat()})
    return _result(db, actor, credential, hits, notify=notify and not drafts)


def _result(db, actor, credential, hits, *, notify):
    result = impact(hits)
    if hits and notify:
        outbox(db, actor, f'credential-impact:{credential.id}:{credential.revision}', 'credential_impact',
               {'person_id': credential.person_id, 'credential_id': credential.id, 'count': len(hits), 'sessions': hits})
    return result


def preview(db, actor, credential_id, value):
    from apps.api.auth import require_role
    from apps.api.errors import require
    from .common import scoped
    require_role(actor, 'credentialer', 'coordinator', 'approver', 'auditor')
    credential = scoped(db, m.Eligibility, credential_id, actor)
    dates = value.model_dump(include={'starts_on', 'ends_on'}, exclude_unset=True)
    start, end = dates.get('starts_on', credential.starts_on), dates.get('ends_on', credential.ends_on)
    require(start is not None and (end is None or start < end), 'INVALID_INTERVAL', 'End must follow start')
    return {'credential_id': credential.id, 'revision': credential.revision,
            **eligibility_losses(db, actor, credential, proposed_dates=dates)}

"""Windowed reads of the schedule (Year, Month and Week views): day summaries, one dot per source per day, and the
published sessions of a window. Built from Shift/Assignment rows and stored checks, never from snapshot JSON; what is in
force comes from services/schedule.py."""
import hashlib
import json
from collections import Counter
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import false, func, or_, select
from apps.api import models as m
from apps.api.auth import department_person
from apps.api.snapshots import shift_records, workspace_shifts, project_series_shifts, frozen_series_states
from apps.api.services import schedule
from apps.api.services.events import schedule_occurrences
from apps.api.services.date_sets import data as date_set_data
from packages.contracts.schemas import PERMISSIONS
from packages.contracts import schemas as s
from packages.domain import conditions
from packages.domain.date_sets import resolve_date_sets
from packages.domain.time import aware, local_midnight
from packages.domain.recurrence import inactive
from packages.domain.supervision_teams import own_and_paired
from packages.domain.overlap import evaluate_overlaps, overlap_dates, per_session_overlaps
from apps.api.services.common import rota_names

# shortcut: per-process memo of lightweight source facts, 64 source versions, oldest dropped first; a shared cache if the API
# runs many workers and Year views stay slow.
_summaries = {}


def date_markers(db, department_id, start, end):
    """Named department dates, including days without anyone's scheduled duties."""
    result = {}
    for entry in resolve_date_sets({'date_sets': date_set_data(db, [department_id])}, start,
                                  end - timedelta(days=1), errors={}):
        first = max(start, date.fromisoformat(entry['first_day']))
        last = min(end - timedelta(days=1), date.fromisoformat(entry['last_day']))
        marker = {key: entry[key] for key in ('set_id', 'set_name', 'entry_id', 'name')}
        for offset in range((last - first).days + 1):
            result.setdefault((first + timedelta(days=offset)).isoformat(), []).append(marker)
    return dict(sorted(result.items()))


def etag(*parts):
    return '"' + hashlib.sha256(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()[:32] + '"'


def can_read_duties(actor, *, team):
    return team or actor.person_id is not None


def sources(db, actor, start, end, drafts=True, exclude=(), *, include_colleagues=False):
    """Light sources in [start, end): in-force publications and, for planners, rotas still being planned."""
    planner = actor.permits(*PERMISSIONS['schedule.read_team'])
    zone = schedule.zone_of(db, actor.department_id)
    if not can_read_duties(actor, team=planner):
        return zone, []
    pubs = [p for p in schedule.current_publications(db, [actor.department_id], start, end, light=True)
            if p.id not in exclude and p.workspace_id not in exclude]
    if not planner and not include_colleagues:
        PP = m.PublicationPerson
        mine = set(db.scalars(select(PP.publication_id).where(PP.person_id == actor.person_id, PP.publication_id.in_(
            [p.id for p in pubs])))) if actor.person_id and pubs else set()
        pubs = [p for p in pubs if p.id in mine]
    W = m.Workspace
    columns = (W.id, W.name, W.status, W.starts_on, W.ends_on, W.base_publication_id, W.replaces_publication_id,
               W.revision, W.content_revision, W.validation["evaluated_at"].as_string().label("evaluated_at"))
    owners = {r.id: r for r in db.execute(select(*columns).where(W.id.in_([p.workspace_id for p in pubs])))} if pubs else {}
    rows = []
    names = rota_names(db, actor.roles, actor.person_id, {w.id: w.name for w in owners.values()})
    for p in pubs:
        w = owners[p.workspace_id]
        rows.append(({"id": p.id, "kind": "published", "workspace_id": p.workspace_id, "name": names[w.id], "status": "published",
                      "starts_on": p.starts_on.isoformat(), "ends_on": p.ends_on.isoformat(),
                      "in_force_until": schedule.until(p).isoformat(), "sequence": p.sequence, "checked": True,
                      "base_publication_id": w.base_publication_id, "replaces_publication_id": w.replaces_publication_id},
                     p, (p.sequence, p.effective_until)))
    if planner and drafts:
        org = db.get(m.Organisation, actor.organisation_id)
        live = list(db.execute(select(*columns).where(W.department_id == actor.department_id, W.archived_at.is_(None),
                                                       W.status.in_(schedule.LIVE), W.starts_on < end, W.ends_on > start)
                               .order_by(W.starts_on, W.name)))
        names = rota_names(db, actor.roles, actor.person_id, {w.id: w.name for w in live})
        for w in live:
            rows.append(({"id": w.id, "kind": "draft", "workspace_id": w.id, "name": names[w.id], "status": w.status,
                          "starts_on": w.starts_on.isoformat(), "ends_on": w.ends_on.isoformat(), "in_force_until": None,
                          "sequence": None, "checked": w.evaluated_at is not None,
                          "base_publication_id": w.base_publication_id, "replaces_publication_id": w.replaces_publication_id},
                         w, (w.revision, w.content_revision, w.evaluated_at, org.input_revision, org.availability_revision)))
    return zone, rows


def summary(db, kind, row, zone):
    """Read source facts once; viewer and collection filters are applied after the shared memo."""
    S, A = m.Shift, m.Assignment
    clauses = (schedule.in_force_clause(row, zone) if kind == 'published' else S.workspace_id == row.id,
               S.cancelled.is_(False))
    projection = or_(*(S.series_snapshot['definition'][key].as_boolean().is_(True)
                       for key in ('usual_assignees_fixed', 'close_when_all_usual_unavailable'))).label('project')
    found = list(db.execute(select(S.id, S.start, S.end, S.assignment_type_id,
        S.type_snapshot['name'].as_string().label('name'),
        S.type_snapshot['short_code'].as_string().label('short_code'),
        S.type_snapshot['definition']['colour'].as_string().label('colour'), projection)
        .where(*clauses).order_by(S.start, S.id)))
    model = m.Publication if kind == 'published' else m.Workspace
    from packages.domain.rota_summary import normalized_check, rota_summary
    check = normalized_check(db.scalar(select(model.validation).where(model.id == row.id))) or {}
    if any(r.project for r in found):
        if kind == 'published':
            closed = {r['shift_id'] for r in check.get('coverage', []) if r['status'] == 'closed'}
        else:
            workspace = db.get(m.Workspace, row.id)
            closed = {r['id'] for r in project_series_shifts(db, workspace, workspace_shifts(db, row.id)) if r.get('closed')}
        found = [r for r in found if r.id not in closed]
    ids = {r.id for r in found}
    people = {}
    for person_id, shift_id in db.execute(select(A.person_id, A.shift_id).join(S).where(*clauses)):
        if shift_id in ids:
            people.setdefault(person_id, set()).add(shift_id)
    return {'rows': found, 'day_of': {r.id: aware(r.start).astimezone(ZoneInfo(zone)).date().isoformat() for r in found},
            'people': people, 'sessions': rota_summary(check)['sessions'],
            'findings': [{key: finding.get(key) for key in ('shift_id', 'start', 'severity', 'message')}
                         for finding in check.get('findings', [])]}


def _day_summary(source, zone, person_id=None, allowed_ids=None, *, staff=False):
    """Project only this viewer's permitted sessions; staff responses never include source check facts."""
    mine = source['people'].get(person_id, set()) if person_id else None
    found = [r for r in source['rows'] if (mine is None or r.id in mine)
             and (allowed_ids is None or r.id in allowed_ids)]
    day_of = {r.id: source['day_of'][r.id] for r in found}
    days = {}
    for r in found:
        entry = days.setdefault(day_of[r.id], {"sessions": 0, "open": 0, "errors": 0, "warnings": 0, "issue": None})
        entry["sessions"] += 1
        if staff:
            entry.setdefault("duties", []).append({
                "shift_id": r.id, "name": r.name, "short_code": r.short_code or '', "colour": r.colour or '',
                "assignment_type_id": r.assignment_type_id, "start": aware(r.start).isoformat(), "end": aware(r.end).isoformat()})
    if staff or not days:
        return days
    for session in source['sessions']:
        if session['shift_id'] in day_of:
            entry = days[day_of[session['shift_id']]]
            entry['open'] += int(session['has_gap'])  # legacy gap-session field
            for field in ('places_needed', 'places_filled', 'places_open'):
                entry[field] = entry.get(field, 0) + session[field]
    issues = {}
    for f in source['findings']:
        d = (day_of.get(f['shift_id']) if f['shift_id'] else
             aware(f['start']).astimezone(ZoneInfo(zone)).date().isoformat() if f['start'] else None)
        if d not in days:
            continue
        if f.get("severity") == "error":
            days[d]["errors"] += 1
            issues.setdefault(d, Counter())[f.get("message")] += 1
        else:
            days[d]["warnings"] += 1
    for d, counts in issues.items():
        days[d]["issue"] = counts.most_common(1)[0][0]
    return days


def _collection_context(db, actor, collection_filter, zone):
    from . import collection_filters
    from .condition_context import evaluation_context, required_tokens
    from .training import led_programmes
    fields = {field['key'] for field in s.table_condition_definitions('schedule')}
    sorts = collection_filters.sort_keys(collection_filter, fields)
    if collection_filter is None or not collection_filter.conditions and not sorts:
        return {'tree': None, 'zone': zone, 'signature': collection_filter.model_dump(mode='json') if collection_filter else None}
    context = evaluation_context(db, actor, as_of=collection_filter.as_of, table_key='schedule',
                                 tokens=required_tokens(collection_filter.conditions))
    tree = collection_filters.validate(collection_filter.conditions, fields, context, table_key='schedule')
    org = db.get(m.Organisation, actor.organisation_id)
    programmes = led_programmes(db, actor)
    scope = sorted(db.scalars(programmes)) if programmes is not None else None
    used = (collection_filter.conditions.fields() if collection_filter.conditions else set()) | {field for field, _ in sorts}
    return {'tree': tree, 'fields': used, 'zone': zone, 'context': context,
            'data': {'organisation': {'timezone': zone}, 'locations': {}},
            'signature': [collection_filter.model_dump(mode='json'), context.today, context.as_of, context.values,
                          sorted(actor.roles), scope, org.input_revision, org.availability_revision]}


def _prepare_collection_data(db, actor, shifts, filtering):
    if not filtering.get('fields'):
        return
    from apps.api.auth import CATALOGUE_READ_ROLES
    from .bulk_selection import _page_context
    people = {participant['person_id'] for shift in shifts for participant in shift['participants']}
    # Paired identity visibility grants no access to that person's private rank, programme or tags.
    if not actor.permits(*CATALOGUE_READ_ROLES):
        people &= {actor.person_id}
    services = {service_id for shift in shifts for service_id in shift['service_ids']}
    data, _, _ = _page_context(db, actor, filtering['context'].as_of, people, services,
                               filtering['fields'] & set(s.CONDITION_FIELDS), scoped=True)
    filtering['data'] = data
    if filtering['tree']:
        filtering['tree'] = conditions.tag_scope(data, {'conditions': filtering['tree']})['conditions']


def _schedule_holds(row, data, person_id=None):
    start = aware(row['start'])
    session = conditions.rule_holds(data, None, row, start, start + timedelta(microseconds=1))
    people = data.setdefault('_schedule_person_holds', {})
    person_values = {}

    def person(pid):
        key = row['id'], pid
        if key not in people:
            people[key] = conditions.rule_holds(data, pid, row, start, start + timedelta(microseconds=1))
        return people[key]

    def holds(field):
        if field in conditions.SESSION_FIELDS:
            return session(field)
        if field in conditions.PERSON_FIELDS:
            if person_id is not None:
                return person(person_id)(field) or set()
            if field not in person_values:
                person_values[field] = set().union(*(person(participant['person_id'])(field) or set()
                    for participant in row['participants']))
            return person_values[field]
        if field == 'consultation_mode':
            return {data.get('services', {}).get(service_id, {}).get('mode') or 'unspecified'
                    for service_id in row['service_ids']}
        if field == 'weekday':
            return {str(start.astimezone(ZoneInfo(data['organisation']['timezone'])).weekday())}
        if field == 'rota_ids':
            return {value for value in (row.get('workspace_id'), row.get('publication_id')) if value}
        if field == 'source':
            return {row.get('publication_id') or row['workspace_id']}
        return row.get(field) if field in {'start', 'end'} else {row[field]} if row.get(field) else set()

    return holds


def _filter_shifts(shifts, filtering, collection_filter):
    from .collection_filters import sort_keys
    if filtering['tree']:
        shifts = [row for row in shifts if conditions.evaluate_candidates(filtering['tree'],
            _schedule_holds(row, filtering['data']),
            (_schedule_holds(row, filtering['data'], participant['person_id']) for participant in row['participants']) if row['participants'] else (),
            filtering['context'])]
    for field, direction in reversed(sort_keys(collection_filter, {field['key'] for field in s.table_condition_definitions('schedule')})):
        def value(row):
            if field in {'start', 'end', 'date'}:
                instant = aware(row['start' if field == 'date' else field])
                return instant.astimezone(ZoneInfo(filtering['zone'])).date().toordinal() if field == 'date' else instant.timestamp()
            raw = (sorted(_schedule_holds(row, filtering['data'])(field)) if field in {'category_ids', 'programme_ids', 'tags', 'weekday', 'consultation_mode'} else
                   row.get('publication_id') or row.get('workspace_id') if field == 'source' else
                   row.get('workspace_id') if field == 'rota_ids' else
                   sorted(participant['person_id'] for participant in row['participants']) if field == 'person_ids' else
                   row.get(field.removesuffix('s')) if field in {'location_ids', 'assignment_type_ids'} else row.get(field))
            return json.dumps(raw, sort_keys=True).lower() if raw is not None else None
        populated = [row for row in shifts if value(row) is not None]
        shifts = sorted(populated, key=value, reverse=direction == 'desc') + [row for row in shifts if value(row) is None]
    return shifts


def operational_sources(db, actor, rows, zone, start, end, *, shifts=None, flagged=False):
    from .published_operational import project
    pubs = [row for source, row, _ in rows if source['kind'] == 'published']
    if not pubs:
        return rows
    if shifts is None:
        shifts = viewer_published_shifts(db, actor, pubs, zone, start, end,
            team=actor.permits(*PERMISSIONS['schedule.read_team']))
    projections = project(db, actor, pubs, shifts, zone, start, end, flagged=flagged)
    return [({**source, 'operational': projections[source['id']]} if source['kind'] == 'published' else source, row, version)
            for source, row, version in rows]


def days(db, actor, start, end, if_none_match=None, collection_filter=None, *, include_colleagues=False):
    """Day summaries of every source in [start, end). Returns (ETag, body), body None when the tag matches."""
    planner = actor.permits(*PERMISSIONS['schedule.read_team'])
    include_colleagues = include_colleagues and not planner and actor.permits('staff') and actor.person_id is not None
    zone, rows = sources(db, actor, start, end, include_colleagues=include_colleagues)
    rows = operational_sources(db, actor, rows, zone, start, end)
    markers = date_markers(db, actor.department_id, start, end)
    events = schedule_occurrences(db, actor, start, end)
    filtering = _collection_context(db, actor, collection_filter, zone)
    tag = etag("days", start, end, actor.identity_id, actor.person_id, planner, zone, include_colleagues,
               [(s["id"], v, (s.get("operational") or {}).get("fingerprint")) for s, _, v in rows], events, markers, filtering['signature'])
    if if_none_match == tag:
        return tag, None
    first, last = start.isoformat(), end.isoformat()
    result, allowed_by_source = {}, None
    person = None if planner or include_colleagues else actor.person_id
    if filtering['tree']:
        shifts = viewer_published_shifts(db, actor, [row for source, row, _ in rows if source['kind'] == 'published'],
                                         zone, start, end, team=planner, include_colleagues=include_colleagues)
        for source, row, _ in rows:
            if source['kind'] == 'draft':
                workspace = db.get(m.Workspace, row.id)
                shifts += project_series_shifts(db, workspace, workspace_shifts(db, row.id))
        if include_colleagues:
            participants = {shift['id']: shift['participants'] for shift in shifts}
            shifts = staff_department_shifts(db, actor, [staff_shift(shift, actor.person_id) for shift in shifts], participants)
        elif person:
            shifts = [staff_shift(shift, person) for shift in shifts]
        _prepare_collection_data(db, actor, shifts, filtering)
        allowed_by_source = {}
        for shift in _filter_shifts(shifts, filtering, collection_filter):
            allowed_by_source.setdefault(shift.get('publication_id') or shift['workspace_id'], set()).add(shift['id'])
    for source, row, version in rows:
        key = (source['id'], version, zone)
        found = _summaries.get(key)
        if found is None:
            found = summary(db, source['kind'], row, zone)
            if len(_summaries) >= 64:
                _summaries.pop(next(iter(_summaries)), None)
            _summaries[key] = found
        allowed = allowed_by_source.get(source['id'], set()) if allowed_by_source is not None else None
        for d, counts in _day_summary(found, zone, person, allowed, staff=not planner).items():
            if first <= d < last:
                result.setdefault(d, []).append({"source": source["id"], **counts})
    return tag, {"starts_on": first, "ends_on": last, "timezone": zone, "sources": [s for s, _, _ in rows],
                 "days": dict(sorted(result.items())), "events": events, "date_set_markers": markers}


def viewer_published_shifts(db, actor, pubs, zone, start, end, *, team, hydrated=None, include_colleagues=False):
    if not can_read_duties(actor, team=team):
        return []
    person_id = None if team or include_colleagues else actor.person_id
    shifts = published_shifts(db, pubs, zone, start, end, person_id=person_id, hydrated=hydrated)
    return [shift for shift in shifts if not inactive(shift)] if include_colleagues else shifts


def published_shifts(db, pubs, zone, start, end, before=None, person_id=None, *, shift_ids=None, hydrated=None):
    """The sessions of these publications in force and overlapping [start, end), from Shift rows (never snapshots), each
    with its `publication_id`. `before`: {publication id: day} ends a publication earlier (a replacement being shown);
    `person_id`: only that person's sessions, closures left out (staff). `hydrated`: raw records from this read.
    One reader for every windowed view."""
    if not pubs:
        return []
    S, A = m.Shift, m.Assignment
    lo = aware(start) if isinstance(start, datetime) else local_midnight(start, zone)
    hi = aware(end) if isinstance(end, datetime) else local_midnight(end, zone)
    query = select(S).where(or_(*[schedule.in_force_clause(p, zone, (before or {}).get(p.id)) for p in pubs]),
                            S.start < hi, S.end > lo).order_by(S.start, S.id)
    if person_id is not None:
        query = query.where(S.cancelled.is_(False), S.id.in_(select(A.shift_id).where(A.person_id == person_id)))
    if shift_ids is not None:
        query = query.where(S.id.in_(shift_ids))
    owner = {p.workspace_id: p.id for p in pubs}
    source = db.scalars(query)
    if hydrated is None:
        rows = shift_records(db, source)
    else:
        selected = list(source)
        missing = (row for row in selected if row.id not in hydrated)
        hydrated.update((row['id'], row) for row in shift_records(db, missing))
        rows = [hydrated[row.id] for row in selected]
    by_workspace = {}
    for r in rows:
        by_workspace.setdefault(r['workspace_id'], []).append(r)
    frozen = {r['id']: r for p in pubs for r in frozen_series_states(by_workspace.get(p.workspace_id, []), p)}
    return [{**frozen[r['id']], "publication_id": owner[r["workspace_id"]]} for r in rows
            if person_id is None or not inactive(frozen[r['id']])]


def staff_shift(shift, person_id):
    """Project one published session through the same staff privacy boundary for every reader."""
    participants = own_and_paired(shift['participants'], person_id)
    definition = shift['type_snapshot']['definition']
    fields = [field for field in definition.get('fields', []) if field['visibility'] == 'staff']
    allowed = {field['key'] for field in fields}
    result = {**shift, 'participants': participants,
              'attributes': {key: value for key, value in shift['attributes'].items() if key in allowed},
              'type_snapshot': {**shift['type_snapshot'], 'definition': {**definition, 'fields': fields}}}
    # Template provenance includes planner-only attributes and other usual people's identities.
    result.pop('series_snapshot', None)
    result.pop('template_skipped', None)
    if 'usual_assignee_unavailability' in result:
        visible = {participant['person_id'] for participant in participants}
        result['usual_assignee_unavailability'] = [row for row in result['usual_assignee_unavailability']
                                                  if row['person_id'] in visible]
    if 'double_booking_conflicts' in result:
        from .leave_disclosure import staff_overlap_labels
        result['double_booking_conflicts'] = staff_overlap_labels([
            row for row in result['double_booking_conflicts'] if row['person_id'] == person_id])
    return result


STAFF_COLLEAGUE_FIELDS = ('id', 'person_id', 'start', 'end', 'segments', 'participation', 'team_lead', 'overtime', 'rank')


def staff_colleague(participant):
    return {key: participant[key] for key in STAFF_COLLEAGUE_FIELDS if key in participant}


def staff_department_shifts(db, actor, shifts, participants):
    """Extend an already redacted duty with public assignment fields for department colleagues."""
    person_ids = {p['person_id'] for shift in shifts for p in participants[shift['id']]}
    permitted = set(db.scalars(select(m.Person.id).where(m.Person.id.in_(person_ids),
        department_person(actor.organisation_id, actor.department_id)))) if person_ids else set()
    result = []
    for shift in shifts:
        assigned = [p for p in participants[shift['id']] if p['person_id'] in permitted]
        assigned_ids = {p['person_id'] for p in assigned}
        roster = []
        for participant in assigned:
            row = staff_colleague(participant)
            # Preserve the viewer's existing pair only when both names are visible on this duty.
            supervisor = participant.get('supervisor_person_id')
            if supervisor in assigned_ids and actor.person_id in (participant['person_id'], supervisor):
                row['supervisor_person_id'] = supervisor
            roster.append(row)
        result.append({**shift, 'participants': roster,
                       'usual_assignee_unavailability': [row for row in shift.get('usual_assignee_unavailability', [])
                                                         if row['person_id'] == actor.person_id]})
    return result


def session_overlap_flags(db, actor, shifts, zone, *, team, people=None, services=None):
    """Current derived flags for published readers, with their own audience boundary."""
    if not can_read_duties(actor, team=team):
        return []
    if not shifts:
        return shifts
    current_fields = {'double_booking_conflicts', 'absence_reports', 'own_approved_leave_ids'}
    shifts = [{key: value for key, value in row.items() if key not in current_fields} for row in shifts]
    person_ids = {p['person_id'] for row in shifts for p in row['participants']}
    person_ids |= {pid for row in shifts for pid in
                   (row.get('series_snapshot') or {}).get('definition', {}).get('default_person_ids', [])}
    if people is None:
        people = {pid: {'id': pid, 'display_name': name} for pid, name in db.execute(select(
            m.Person.id, m.Person.display_name).where(m.Person.id.in_(person_ids),
                department_person(actor.organisation_id, actor.department_id)))}
    if services is None:
        service_ids = {sid for row in shifts for sid in row['service_ids']}
        services = {sid: {'id': sid, 'name': name} for sid, name in db.execute(select(
            m.Service.id, m.Service.name).where(m.Service.id.in_(service_ids)))}
    context = {'organisation': {'timezone': zone}, 'shifts': shifts, 'people': people, 'services': services}
    own_approved = set()
    if person_ids:
        from .availability_patterns import expand
        lo, hi = min(aware(row['start']) for row in shifts), max(aware(row['end']) for row in shifts)
        departments = list(db.scalars(select(m.Department.id).where(m.Department.organisation_id == actor.organisation_id)))
        A, R = m.Availability, m.RequestRecord
        query = select(A.id, A.person_id, A.start, A.end).where(
            A.person_id.in_(person_ids), A.start < hi, A.end > lo, A.retracted.is_(False), A.counts_as_unavailable.is_(True))
        if actor.person_id in person_ids and actor.permits('staff') and not actor.permits('coordinator', 'approver'):
            # Read the decision with the blocking row: an edit may retain its ID and its original request link.
            decision = select(R.id).where(R.id == A.request_id, R.status == 'approved', R.kind == 'leave',
                R.department_id == A.department_id, A.department_id == actor.department_id,
                R.person_id == A.person_id, A.person_id == actor.person_id, R.start == A.start, R.end == A.end,
                R.leave_type_id.is_not_distinct_from(A.leave_type_id), R.counts_as_unavailable == A.counts_as_unavailable,
                A.kind.in_(('approved_leave', 'recorded_leave')),
                A.kind == func.coalesce(R.details['availability_kind'].as_string(), 'approved_leave')).exists()
            query = query.add_columns(decision.label('approved'))
        context['availability'] = [dict(row) for row in db.execute(query).mappings()]
        own_approved = {row['id'] for row in context['availability'] if row.get('approved')}
        context['availability'] += expand(db, departments, list(person_ids), lo, hi, zone)
        first = lo.astimezone(ZoneInfo(zone)).date()
        last = (hi - timedelta(microseconds=1)).astimezone(ZoneInfo(zone)).date()
        context['rotations'] = [dict(row) for row in db.execute(select(
            m.Rotation.id, m.Rotation.person_id, m.Rotation.starts_on, m.Rotation.ends_on,
            m.Rotation.department_available).where(m.Rotation.department_id.in_(departments),
            m.Rotation.person_id.in_(person_ids), m.Rotation.department_available.is_(False),
            m.Rotation.starts_on <= last, m.Rotation.ends_on > first)).mappings()]
    conflicts = per_session_overlaps(context, evaluate_overlaps(context))
    if not team:
        conflicts = {sid: [row for row in rows if row['person_id'] == actor.person_id] for sid, rows in conflicts.items()}
    shifts = [{**shift, 'double_booking_conflicts': conflicts[shift['id']]} if conflicts.get(shift['id']) else shift
              for shift in shifts]
    if own_approved:
        for shift in shifts:
            matched = {row['availability_id'] for row in conflicts.get(shift['id'], ())
                       if row['code'] == 'UNAVAILABLE' and row['person_id'] == actor.person_id
                       and row['availability_id'] in own_approved}
            if matched:
                shift['own_approved_leave_ids'] = sorted(matched)
    # A submitted absence report exists before approval creates Availability, so
    # it must be projected from the request itself.  Team readers see the
    # assignment; staff readers are limited to their own assignment.
    from .published_changes import reported_duties
    from .planning import chunks
    visible = [p for shift in shifts for p in shift['participants'] if team or p['person_id'] == actor.person_id]
    absence = {}
    if visible:
        R = m.RequestRecord
        lo = min(aware(p['start']) for p in visible)
        hi = max(aware(p['end']) for p in visible)
        filters = [] if team else [R.person_id == actor.person_id]
        duties = reported_duties(db, actor.department_id, R.start < hi, R.end > lo, *filters)
        query = select(duties.c.shift_id, duties.c.request_id, R.person_id, duties.c.assignment_id,
                       R.status).select_from(duties).join(R, R.id == duties.c.request_id)
        for ids in chunks([p['id'] for p in visible]):
            for shift_id, request_id, person_id, assignment_id, status in db.execute(
                    query.where(duties.c.assignment_id.in_(ids))):
                absence.setdefault(shift_id, []).append({'request_id': request_id, 'person_id': person_id,
                    'assignment_id': assignment_id, 'status': status})
    for shift in shifts:
        shift['absence_reports'] = sorted(absence.get(shift['id'], []),
            key=lambda row: (row['status'], row['person_id'], row['assignment_id'], row['request_id']))
    from .series_conflicts import session_actions
    shifts = session_actions(db, actor, shifts, own_only=not team)
    # Closure uses complete usual-assignee evidence before provenance and other people's fields are redacted.
    return shifts if team else [staff_shift(shift, actor.person_id) for shift in shifts]


def publication_session_flags(db, actor, publication, shifts, zone):
    """Enrich a publication response without changing its issued snapshot or check."""
    team = actor.permits(*PERMISSIONS['publications.read_team'])
    if not can_read_duties(actor, team=team):
        return []
    if not shifts:
        return shifts
    ids = {row['id'] for row in shifts}
    if not team:
        # Public snapshots already removed provenance; restore only the internal inputs needed for legacy closure.
        definitions = dict(db.execute(select(m.Shift.id, m.Shift.series_snapshot).where(m.Shift.id.in_(ids))).all())
        shifts = [{**row, 'series_snapshot': definitions.get(row['id'])} for row in shifts]
    peers = []
    if publication.current:
        lo, hi = min(aware(row['start']) for row in shifts), max(aware(row['end']) for row in shifts)
        start, end = overlap_dates(lo, hi, zone)
        publications = [row for row in schedule.current_publications(db, [actor.department_id], start, end, light=True)
                        if row.workspace_id != publication.workspace_id]
        peers = viewer_published_shifts(db, actor, publications, zone, lo, hi, team=team)
    projected = session_overlap_flags(db, actor, shifts + peers, zone, team=team)
    return [row for row in projected if row['id'] in ids]


def sessions(db, actor, start, end, exclude=(), if_none_match=None, collection_filter=None, *, session_id=None,
             include_colleagues=False):
    """In-force published duties and their directory labels, with stored coverage and findings for planners."""
    planner = actor.permits(*PERMISSIONS['schedule.read_team'])
    include_colleagues = include_colleagues and not planner and actor.permits('staff') and actor.person_id is not None
    zone, rows = sources(db, actor, start, end, drafts=False, exclude=exclude, include_colleagues=include_colleagues)
    markers = date_markers(db, actor.department_id, start, end)
    events = schedule_occurrences(db, actor, start, end)
    # Published duties are frozen, while names, pager numbers and places are read from current catalogues.
    organisation = db.get(m.Organisation, actor.organisation_id)
    department = db.get(m.Department, actor.department_id)
    filtering = _collection_context(db, actor, collection_filter, zone)
    hydrated = {}
    shifts = viewer_published_shifts(db, actor, [row for _, row, _ in rows], zone, start, end,
                                     team=planner, hydrated=hydrated, include_colleagues=include_colleagues)
    coverage, findings = [], []
    visible_ids = {shift['id'] for shift in shifts}
    scheduled_participants = {shift['id']: shift['participants'] for shift in shifts} if not planner else {}
    # Staff overlap and absence flags are personal even in the department view.
    flagged_shifts = ([shift for shift in shifts if any(p['person_id'] == actor.person_id for p in shift['participants'])]
                      if include_colleagues else list(shifts))
    if flagged_shifts:
        lo = min(aware(shift['start']) for shift in flagged_shifts)
        hi = max(aware(shift['end']) for shift in flagged_shifts)
        first, last = overlap_dates(lo, hi, zone)
        _, peers = sources(db, actor, first, last, drafts=False, exclude=exclude)
        peer_shifts = viewer_published_shifts(db, actor, [row for _, row, _ in peers], zone, lo, hi,
                                             team=planner, hydrated=hydrated)
        flagged_shifts.extend(shift for shift in peer_shifts if shift['id'] not in visible_ids)
    flagged = session_overlap_flags(db, actor, flagged_shifts, zone, team=planner)
    if include_colleagues:
        flags = {shift['id']: shift for shift in flagged}
        shifts = [flags.get(shift['id']) or staff_shift({**shift, 'absence_reports': []}, None) for shift in shifts]
    else:
        shifts = [shift for shift in flagged if shift['id'] in visible_ids]
    if session_id is not None:
        shifts = [shift for shift in shifts if shift['id'] == session_id]
    # Source warnings and the rendered duties share one current overlap evaluation, before display filtering.
    rows = operational_sources(db, actor, rows, zone, start, end, shifts=shifts, flagged=True)
    representation = "sessions-with-assignment-reports-v4" if planner else "sessions-with-duty-colleague-directory-v4"
    tag = etag(representation, start, end, actor.identity_id, actor.person_id, sorted(actor.roles), planner, include_colleagues,
               zone, organisation.input_revision,
               organisation.availability_revision, department.catalogue_revision, department.leave_reason_display,
               m.now().astimezone(ZoneInfo(zone)).date().isoformat(),
               [(shift['id'], shift['absence_reports']) for shift in shifts if shift.get('absence_reports')],
               sorted(exclude), [(s["id"], v, (s.get("operational") or {}).get("fingerprint")) for s, _, v in rows],
               events, markers, filtering['signature'], *([session_id] if session_id is not None else []))
    if if_none_match == tag:
        return tag, None
    if include_colleagues:
        shifts = staff_department_shifts(db, actor, shifts, scheduled_participants)
    _prepare_collection_data(db, actor, shifts, filtering)
    shifts = _filter_shifts(shifts, filtering, collection_filter)
    staff_participant_counts = {}
    if not planner and not include_colleagues:
        # Resolve ranks for both lists together. Only the duty panel reads the extra assignees in My duties.
        for shift in shifts:
            visible = {p['person_id'] for p in shift['participants']}
            if actor.person_id not in visible:
                continue
            colleagues = []
            for participant in scheduled_participants[shift['id']]:
                if participant['person_id'] in visible:
                    continue
                colleagues.append(staff_colleague(participant))
            if colleagues:
                staff_participant_counts[shift['id']] = len(shift['participants'])
                shift['participants'] = shift['participants'] + colleagues
    from .people import duty_ranks
    shifts = duty_ranks(db, actor.department_id, shifts, zone)
    if planner:
        ids = {s["id"] for s in shifts}
        P = m.Publication
        for check in db.scalars(select(P.validation).where(P.id.in_({s["publication_id"] for s in shifts}))):
            coverage += [r for r in (check or {}).get("coverage", []) if r.get("shift_id") in ids]
            findings += [f for f in (check or {}).get("findings", []) if f.get("shift_id") in ids]
        from packages.domain.rota_summary import rota_summary
        summary = rota_summary({'coverage': coverage, 'findings': findings})
        by_session = {row['shift_id']: row for row in summary['sessions']}
        shifts = [{**row, 'staffing': {'on_duty': len({p['person_id'] for p in row['participants']}),
                    'places_open': by_session.get(row['id'], {}).get('places_open', 0)}} for row in shifts]
    colleague_ids = set()
    for shift in shifts:
        if (count := staff_participant_counts.get(shift['id'])) is not None:
            shift['participants'], shift['colleagues'] = shift['participants'][:count], shift['participants'][count:]
            colleague_ids.update(p['person_id'] for p in shift['colleagues'])
    person_ids = {p["person_id"] for s in shifts for p in s["participants"]}
    directory_ids = person_ids | colleague_ids
    location_ids = {s["location_id"] for s in shifts}
    service_ids = {i for s in shifts for i in s["service_ids"]}
    Pe, L, Sv = m.Person, m.Location, m.Service
    from .people import visible_people
    entries = [{"id": i, "display_name": n, "short_code": c, "pager": g} for i, n, c, g in db.execute(
        select(Pe.id, Pe.display_name, Pe.short_code, Pe.pager).where(Pe.id.in_(directory_ids),
            department_person(actor.organisation_id, actor.department_id)))] if directory_ids else []
    people = {p['id']: p for p in visible_people(db, actor, entries)}
    # Schedule labels expose only the authorized pager; personal mobiles never enter print/export projections.
    for person in people.values():
        person.pop('contacts', None)
        for field in ('work_phone', 'work_email', 'work_extension'):
            person.pop(field, None)
    # The Schedule grid and its print views use people; only the duty panel resolves these additional names.
    colleague_people = {i: people.pop(i) for i in colleague_ids - person_ids if i in people}
    locations = {i: {"id": i, "name": n} for i, n in db.execute(select(L.id, L.name).where(L.id.in_(location_ids)))} if location_ids else {}
    services = {i: {"id": i, "name": n} for i, n in db.execute(select(Sv.id, Sv.name).where(Sv.id.in_(service_ids)))} if service_ids else {}
    return tag, {"starts_on": start.isoformat(), "ends_on": end.isoformat(), "timezone": zone, "sources": [s for s, _, _ in rows],
                 "current_input_revision": organisation.input_revision, "current_availability_revision": organisation.availability_revision,
                 "shifts": shifts, "coverage": coverage, "findings": findings, "events": events,
                 **({'summary': summary['issued_counts']} if planner else {}),
                 **({'colleague_people': colleague_people} if colleague_people else {}),
                 "people": people, "locations": locations, "services": services, "date_set_markers": markers}

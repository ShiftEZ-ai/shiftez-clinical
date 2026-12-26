"""Windowed reads of the schedule (Year, Month and Week views): day summaries, one dot per source per day, and the
published sessions of a window. Built from Shift/Assignment rows and stored checks, never from snapshot JSON; what is in
force comes from services/schedule.py."""
import hashlib
import json
import re
from collections import Counter, OrderedDict
from datetime import date, datetime, timedelta
from functools import cache
from threading import Lock
from types import SimpleNamespace
from weakref import ref
from zoneinfo import ZoneInfo
from sqlalchemy import Integer, String, bindparam, case, cast, false, func, literal, or_, select, union_all
from apps.api import models as m
from apps.api.auth import department_person
from apps.api.snapshots import shift_records, workspace_shifts, project_series_shifts, frozen_series_states
from apps.api.services import former_staff, schedule
from apps.api.services.events import schedule_occurrences
from apps.api.services.date_sets import data as date_set_data
from packages.contracts.schemas import PERMISSIONS
from packages.contracts import schemas as s
from packages.domain import conditions
from packages.domain.assignment_override import REASON_ALLOWED_AVAILABILITY, has_override_reason
from packages.domain.date_sets import resolve_date_sets
from packages.domain.finding_identity import DUTY_TURN_CODES, public_finding_key
from packages.domain.time import aware, local_midnight
from packages.domain.whereabouts import short_label
from packages.domain.recurrence import inactive
from packages.domain.reports import shift_session_units
from packages.domain.supervision_teams import own_and_paired, session_supervision_summary
from packages.domain.overlap import evaluate_overlaps, overlap_dates, per_session_overlaps
from apps.api.services.common import rota_names

# shortcut: per-process memo of lightweight source facts, 64 source versions, oldest dropped first; a shared cache if the API
# runs many workers and Year views stay slow.
_summaries: OrderedDict = OrderedDict()
_SUMMARIES_LOCK = Lock()
_schedule_etags: OrderedDict = OrderedDict()
_operational_cache: OrderedDict = OrderedDict()
_SCHEDULE_CACHE_LOCK = Lock()
_DAYS_ETAG_VERSION = "days-v6"  # v6: a published day says who is away since
_SESSIONS_ETAG_VERSION = "v7"  # v7: every finding carries its finding_key


def _sessions_representation(planner: bool) -> str:
    prefix = "sessions-with-assignment-reports" if planner else "sessions-with-duty-colleague-directory"
    return f"{prefix}-{_SESSIONS_ETAG_VERSION}"


def _prune_dead_engines(cache):
    for key in [k for k in cache if k[0]() is None]:
        cache.pop(key, None)


@cache
def _revision_stamp_query():
    """The stamp's one statement, built once: only its bound values differ between readers."""
    organisation_id, department_id = bindparam('organisation_id'), bindparam('department_id')
    org_depts = select(m.Department.id).where(m.Department.organisation_id == organisation_id)
    W, P, A, AP, Rot, Req, RS, DS, Ev, EvO, Per, PP, PC, CT, Mem = (
        m.Workspace, m.Publication, m.Availability, m.AvailabilityPattern,
        m.Rotation, m.RequestRecord, m.RecurringSeries, m.DateSet,
        m.Event, m.EventOccurrence, m.Person, m.PublicationPerson,
        m.PersonContact, m.ContactType, m.Membership,
    )
    pub_ids = select(P.id).where(P.department_id == department_id, P.current.is_(True))
    ws_sig = (
        cast(W.id, String) + '|' + cast(W.status, String)
        + '|' + func.coalesce(cast(W.archived_at, String), '')
        + '|' + func.coalesce(cast(W.base_publication_id, String), '')
        + '|' + func.coalesce(cast(W.replaces_publication_id, String), '')
        + '|' + func.coalesce(cast(W.access_version_id, String), '')
        + '|' + func.coalesce(cast(W.created_at, String), '')
    )
    return union_all(
        # Exact per-workspace rows (no SUM over workspaces) so Undo/Restore or opposite edits cannot cancel out.
        select(literal(0).label('k'), literal(0).label('c'),
               W.revision.label('r'), W.content_revision.label('m'),
               literal(0).label('cr'), ws_sig.label('t'))
        .where(W.department_id == department_id),
        select(literal(1).label('k'), func.count(P.id).label('c'),
               func.coalesce(func.sum(P.revision), 0).label('r'),
               func.coalesce(func.max(P.revision), 0).label('m'),
               func.coalesce(func.sum(P.sequence), 0).label('cr'),
               cast(func.max(P.effective_until), String).label('t'))
        .where(P.department_id == department_id, P.current.is_(True),
               P.starts_on < bindparam('last_day'),
               or_(P.effective_until.is_(None), P.effective_until > bindparam('first_day'))),
        select(literal(2).label('k'), func.count(A.id).label('c'),
               func.coalesce(func.sum(A.revision), 0).label('r'),
               func.coalesce(func.max(A.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(A.created_at), String).label('t'))
        .where(A.department_id.in_(org_depts), A.start < bindparam('hi'), A.end > bindparam('lo')),
        select(literal(3).label('k'), func.count(AP.id).label('c'),
               func.coalesce(func.sum(AP.revision), 0).label('r'),
               func.coalesce(func.max(AP.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(AP.created_at), String).label('t'))
        .where(AP.department_id.in_(org_depts)),
        select(literal(4).label('k'), func.count(Rot.id).label('c'),
               func.coalesce(func.sum(Rot.revision), 0).label('r'),
               func.coalesce(func.max(Rot.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(Rot.created_at), String).label('t'))
        .where(Rot.department_id.in_(org_depts)),
        select(literal(5).label('k'), func.count(Req.id).label('c'),
               func.coalesce(func.sum(Req.revision), 0).label('r'),
               func.coalesce(func.max(Req.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(Req.created_at), String).label('t'))
        .where(Req.department_id == department_id,
               Req.kind.in_(('absence_report', 'leave')),
               Req.start < bindparam('hi'), Req.end > bindparam('lo')),
        select(literal(6).label('k'), func.count(RS.id).label('c'),
               func.coalesce(func.sum(RS.revision), 0).label('r'),
               func.coalesce(func.max(RS.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(RS.created_at), String).label('t'))
        .where(RS.department_id == department_id),
        select(literal(7).label('k'), func.count(DS.id).label('c'),
               func.coalesce(func.sum(DS.revision), 0).label('r'),
               func.coalesce(func.max(DS.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(DS.created_at), String).label('t'))
        .where(DS.department_id == department_id),
        select(literal(8).label('k'), func.count(Ev.id).label('c'),
               func.coalesce(func.sum(Ev.revision), 0).label('r'),
               func.coalesce(func.max(Ev.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(Ev.created_at), String).label('t'))
        .where(Ev.department_id == department_id),
        select(literal(9).label('k'), func.count(EvO.id).label('c'),
               func.coalesce(func.sum(EvO.revision), 0).label('r'),
               func.coalesce(func.max(EvO.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(EvO.created_at), String).label('t'))
        .where(EvO.department_id == department_id),
        select(literal(10).label('k'), func.count(Per.id).label('c'),
               func.coalesce(func.sum(Per.revision), 0).label('r'),
               func.coalesce(func.max(Per.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(Per.created_at), String).label('t'))
        .where(Per.organisation_id == organisation_id),
        select(literal(11).label('k'), func.count(PP.publication_id).label('c'),
               literal(0).label('r'),
               literal(0).label('m'),
               literal(0).label('cr'),
               cast(func.max(PP.person_id), String).label('t'))
        .where(PP.publication_id.in_(pub_ids)),
        select(literal(12).label('k'), func.count(PC.id).label('c'),
               func.coalesce(func.sum(PC.revision), 0).label('r'),
               func.coalesce(func.max(PC.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(PC.created_at), String).label('t'))
        .where(PC.department_id == department_id),
        select(literal(13).label('k'), func.count(CT.id).label('c'),
               func.coalesce(func.sum(CT.revision), 0).label('r'),
               func.coalesce(func.max(CT.revision), 0).label('m'),
               literal(0).label('cr'),
               cast(func.max(CT.created_at), String).label('t'))
        .where(CT.department_id == department_id),
        select(literal(14).label('k'), func.count(Mem.id).label('c'),
               func.coalesce(func.sum(Mem.revision), 0).label('r'),
               func.coalesce(func.max(Mem.revision), 0).label('m'),
               func.coalesce(func.sum(cast(Mem.withdrawn, Integer)), 0).label('cr'),
               cast(func.max(Mem.created_at), String).label('t'))
        .where(Mem.department_id == department_id),
    )


def _schedule_revision_stamp(db, actor, zone, start, end, organisation, department, rows):
    """Compact revision stamp of every DB input that schedule days/sessions depend on."""
    first_day, last_day = start - timedelta(days=1), end + timedelta(days=1)
    found = db.execute(_revision_stamp_query(), {
        'organisation_id': actor.organisation_id, 'department_id': actor.department_id,
        'first_day': first_day, 'last_day': last_day,
        'lo': local_midnight(first_day, zone), 'hi': local_midnight(last_day, zone)})
    agg = tuple(sorted(
        ((k, c, r, mx, cr, t) for k, c, r, mx, cr, t in found),
        key=lambda row: (row[0], row[5] or '', row[1], row[2], row[3], row[4]),
    ))
    source_sig = tuple((s['id'], s.get('kind'), s.get('name'), s.get('status'), v) for s, _, v in rows)
    return (organisation.revision, organisation.input_revision, organisation.availability_revision,
            organisation.timezone, department.revision, department.catalogue_revision,
            department.leave_reason_display, source_sig, agg)


def _operational_expiry(rows):
    return min((aware(w['end']) for s, _, _ in rows
                for w in (s.get('operational') or {}).get('warnings', ())), default=None)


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


def sources(db, actor, start, end, drafts=True, exclude=(), *, include_colleagues=False, running=False):
    """Light sources in [start, end): in-force publications and, for planners, rotas still being planned. `running`: also
    a publication whose days are over while a duty of it still runs (day summaries count a duty on its first day only)."""
    planner = actor.permits(*PERMISSIONS['schedule.read_team'])
    zone = schedule.zone_of(db, actor.department_id)
    if not can_read_duties(actor, team=planner):
        return zone, []
    found = (schedule.running_publications(db, actor.department_id, start, end, zone=zone, light=True,
             person_id=None if planner or include_colleagues else actor.person_id) if running
             else schedule.current_publications(db, [actor.department_id], start, end, light=True))
    pubs = [p for p in found
            if p.id not in exclude and p.workspace_id not in exclude]
    if not planner and not include_colleagues:
        PP = m.PublicationPerson
        mine = set(db.scalars(select(PP.publication_id).where(PP.person_id == actor.person_id, PP.publication_id.in_(
            [p.id for p in pubs])))) if actor.person_id and pubs else set()
        pubs = [p for p in pubs if p.id in mine]
    W = m.Workspace
    C = m.WorkspaceReadProjection
    from .read_projections import CANONICAL_AUDIENCE
    evaluated_at = case((C.stamp.is_not(None), C.value["evaluated_at"].as_string()),
                        else_=W.validation["evaluated_at"].as_string()).label("evaluated_at")
    columns = (W.id, W.name, W.status, W.starts_on, W.ends_on, W.base_publication_id, W.replaces_publication_id,
               W.revision, W.content_revision, evaluated_at, C.stamp.label("check_stamp"))
    stored_join = (C.workspace_id == W.id) & (C.audience == CANONICAL_AUDIENCE) & (C.kind == 'stored_check')
    owners = ({r.id: r for r in db.execute(select(*columns).select_from(W).outerjoin(C, stored_join)
                                           .where(W.id.in_([p.workspace_id for p in pubs])))} if pubs else {})
    rows = []
    names = rota_names(db, actor.roles, actor.person_id, {w.id: w.name for w in owners.values()})
    for p in pubs:
        w = owners[p.workspace_id]
        rows.append(({"id": p.id, "kind": "published", "workspace_id": p.workspace_id, "name": names[w.id], "status": "published",
                      "starts_on": p.starts_on.isoformat(), "ends_on": p.ends_on.isoformat(),
                      "in_force_until": schedule.until(p).isoformat(), "sequence": p.sequence, "checked": True,
                      "base_publication_id": w.base_publication_id, "replaces_publication_id": w.replaces_publication_id},
                     p, (p.sequence, p.effective_until, p.revision)))
    if planner and drafts:
        org = db.get(m.Organisation, actor.organisation_id)
        live = list(db.execute(select(*columns).select_from(W).outerjoin(C, stored_join)
                               .where(W.department_id == actor.department_id, W.archived_at.is_(None), schedule.own_rota(),
                                      W.status.in_(schedule.LIVE), W.starts_on < end, W.ends_on > start)
                               .order_by(W.starts_on, W.name)))
        names = rota_names(db, actor.roles, actor.person_id, {w.id: w.name for w in live})
        for w in live:
            rows.append(({"id": w.id, "kind": "draft", "workspace_id": w.id, "name": names[w.id], "status": w.status,
                          "starts_on": w.starts_on.isoformat(), "ends_on": w.ends_on.isoformat(), "in_force_until": None,
                          "sequence": None, "checked": w.evaluated_at is not None,
                          "base_publication_id": w.base_publication_id, "replaces_publication_id": w.replaces_publication_id},
                         w, (w.revision, w.content_revision, w.evaluated_at, w.check_stamp,
                             org.input_revision, org.availability_revision)))
    return zone, rows


def _session_open_split(check, sessions):
    """Split each session's canonical places_open into mandatory and advisory counts without mutating check data."""
    from packages.domain.coverage import COVERAGE_PLACE_CODES
    from packages.domain.validation import finding_observations

    mandatory_deficit = {}
    if any(session['has_gap'] and session.get('extra_cover_places_open', 0) for session in sessions):
        for finding in finding_observations(check):
            if finding.get('severity') != 'error' or finding.get('code') not in COVERAGE_PLACE_CODES:
                continue
            sid = finding.get('shift_id')
            detail = finding.get('detail') or {}
            if sid and detail.get('required') is not None and detail.get('available') is not None:
                shortfall = max(0, detail['required'] - detail['available'])
                mandatory_deficit[sid] = max(mandatory_deficit.get(sid, 0), shortfall)

    split = []
    for session in sessions:
        total = session['places_open']
        extra = session.get('extra_cover_places_open', 0)
        if not total:
            mandatory, advisory = 0, 0
        elif not extra:
            mandatory, advisory = total, 0
        elif not session['has_gap']:
            mandatory, advisory = 0, total
        else:
            mandatory = min(total, max(mandatory_deficit.get(session['shift_id'], 0), total - extra))
            advisory = total - mandatory
        split.append({**session, 'places_open_mandatory': mandatory, 'places_open_advisory': advisory})
    return split


def _people_on(check):
    """Each session's people as every view counts them (planner_week.ts coverOf): past its places when more are on."""
    on = {}
    for row in check.get('coverage', []):
        required = row.get('required', int(row['status'] == 'gap'))
        eligible = row.get('available_eligible') or 0
        if row['status'] == 'cancelled' or row.get('places_needed', required) <= 0:
            continue
        filled = row.get('places_filled', eligible)
        if row.get('places_open', max(0, required - eligible)) <= 0:
            filled = max(filled, eligible)
        on[row['shift_id']] = min(on.get(row['shift_id'], filled), filled)
    return on


def summary(db, kind, row, zone, former=None):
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
    stored = (former_staff.publication_checks(db, [row.id], gone={row.id: former} if former else {})[row.id] if kind == 'published'
              else db.scalar(select(model.validation).where(model.id == row.id))) or {}
    check = normalized_check(stored) or {}
    if any(r.project for r in found):
        if kind == 'published':
            closed = {r['shift_id'] for r in check.get('coverage', []) if r['status'] == 'closed'}
        else:
            workspace = db.get(m.Workspace, row.id)
            closed = {r['id'] for r in project_series_shifts(db, workspace, workspace_shifts(db, row.id)) if r.get('closed')}
        found = [r for r in found if r.id not in closed]
    ids = {r.id for r in found}
    # Changed since the check, whose new check has not answered: what was found on them before says nothing now.
    waiting = ids & set(check.get('stale_shift_ids') or ())
    if waiting:
        from packages.domain.coverage import PENDING_ASSIGNMENT_COVERAGE, counted_sessions, open_while_waiting, replace_session_coverage
        inputs = db.execute(select(m.Organisation.input_revision, m.Organisation.availability_revision)
                            .join(m.Department, m.Department.organisation_id == m.Organisation.id)
                            .join(m.Workspace, m.Workspace.department_id == m.Department.id).where(m.Workspace.id == row.id)).one()
        rows = replace_session_coverage(check.get('coverage', []), stored.get(PENDING_ASSIGNMENT_COVERAGE) or [])
        check = {**check, 'findings': [f for f in check.get('findings', []) if f.get('shift_id') not in waiting],
                 'coverage': open_while_waiting(rows, waiting, counted_sessions(stored, *inputs))}
    people = {}
    for person_id, shift_id in db.execute(select(A.person_id, A.shift_id).join(S).where(*clauses)):
        if shift_id in ids:
            people.setdefault(person_id, set()).add(shift_id)
    return {'rows': found, 'day_of': {r.id: aware(r.start).astimezone(ZoneInfo(zone)).date().isoformat() for r in found},
            'people': people, 'people_on': _people_on(check), 'sessions': _session_open_split(check, rota_summary(check)['sessions']),
            # A gap several sessions share is one finding on one of them: `shared` names the others.
            'waiting': waiting,
            'findings': [{**{key: finding.get(key) for key in ('shift_id', 'start', 'severity', 'message')},
                          'shared': [x for x in (finding.get('detail') or {}).get('affected_shift_ids') or [] if x not in waiting]}
                         for finding in check.get('findings', [])]}


def _people_away(shifts, no_reason=frozenset()):
    """{session: (people on it who are away, how many are there)}, from its current flags (session_overlap_flags).
    One count with the other views: planner_logic.ts absentFrom, and planner_week.ts coverOf for who still fills a place:
    somebody kept on with a written reason, unless the absence is one of `no_reason`, which no reason can admit."""
    result = {}
    for shift in shifts:
        if inactive(shift):
            continue
        conflicts = shift.get('double_booking_conflicts', ())
        reported = {row['person_id'] for row in shift.get('absence_reports', ())}
        away = reported | {row['person_id'] for row in conflicts if row['code'] in ('UNAVAILABLE', 'EXTERNAL_ROTATION')}
        away &= {p['person_id'] for p in shift['participants']}
        if away:
            never = reported | {row['person_id'] for row in conflicts
                                if row['code'] == 'TIME_OVERLAP' or row.get('availability_id') in no_reason}
            result[shift['id']] = away, sum(p['person_id'] not in away or has_override_reason(p) and p['person_id'] not in never
                                            for p in shift['participants'])
    return result


def _day_summary(source, zone, person_id=None, allowed_ids=None, *, staff=False, away=None):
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
    for shift_id in source.get('waiting', ()):
        if shift_id in day_of:
            entry = days[day_of[shift_id]]
            entry['sessions_waiting'] = entry.get('sessions_waiting', 0) + 1
    to_fix = {shift_id for f in source['findings'] if f.get('severity') == 'error'
              for shift_id in (f['shift_id'], *f.get('shared', ())) if shift_id in day_of}
    for session in source['sessions']:
        if session['shift_id'] in day_of:
            if session['places_open_mandatory']:
                to_fix.add(session['shift_id'])
            entry = days[day_of[session['shift_id']]]
            entry['open'] += int(session['has_gap'])  # legacy gap-session field
            for field in ('places_needed', 'places_filled', 'places_open',
                          'places_open_mandatory', 'places_open_advisory'):
                entry[field] = entry.get(field, 0) + session[field]
            entry['people_on'] = entry.get('people_on', 0) + source.get('people_on', {}).get(session['shift_id'], session['places_filled'])
    issues = {}
    for f in source['findings']:
        d = (day_of.get(f['shift_id']) if f['shift_id'] else
             aware(f['start']).astimezone(ZoneInfo(zone)).date().isoformat() if f['start'] else None)
        if d not in days:
            continue
        if f.get("severity") == "error":
            days[d]["errors"] += 1
            issues.setdefault(d, Counter())[f.get("message")] += 1
        elif f.get("severity") == "warning":
            days[d]["warnings"] += 1
    for d, counts in issues.items():
        days[d]["issue"] = counts.most_common(1)[0][0]
    for entry in days.values():
        entry["sessions_to_fix"] = 0
    for shift_id in to_fix:
        days[day_of[shift_id]]["sessions_to_fix"] += 1
    # The stored numbers are those of the published check. `away` stands beside them: who cannot be there now, the
    # sessions to fix only for that, and the day's places filled and people on without them.
    gone = {shift_id: found for shift_id, found in (away or {}).items() if shift_id in day_of}
    filled = {session['shift_id']: session['places_filled'] for session in source['sessions']}
    for day in {day_of[shift_id] for shift_id in gone}:
        ids = [shift_id for shift_id in gone if day_of[shift_id] == day]
        on = {i: source.get('people_on', {}).get(i, filled.get(i, 0)) for i in ids}
        days[day]['away'] = {
            'people': len(set().union(*(gone[i][0] for i in ids))), 'sessions': len(ids),
            'to_fix': len(set(ids) - to_fix),
            'places_filled': days[day].get('places_filled', 0) - sum(max(0, filled.get(i, 0) - gone[i][1]) for i in ids),
            'people_on': days[day].get('people_on', 0) - sum(max(0, on[i] - gone[i][1]) for i in ids)}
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
    markers = date_markers(db, actor.department_id, start, end)
    events = schedule_occurrences(db, actor, start, end)
    filtering = _collection_context(db, actor, collection_filter, zone)
    now = m.now()
    writing = bool(db.new or db.dirty or db.deleted)
    engine_ref = ref(db.get_bind().engine)
    actor_scope = (actor.organisation_id, actor.department_id, actor.identity_id, actor.person_id,
                   tuple(sorted(actor.roles)), actor.is_test)
    # The stamp only guards reused operational projections. Without a published source there are none, and the tag below
    # is already made from current inputs for less than the stamp costs.
    reusable = not writing and any(s['kind'] == 'published' for s, _, _ in rows)
    if reusable:
        organisation = db.get(m.Organisation, actor.organisation_id)
        department = db.get(m.Department, actor.department_id)
        rev_stamp = _schedule_revision_stamp(db, actor, zone, start, end, organisation, department, rows)
        extra_sig = hashlib.sha256(json.dumps([events, markers, filtering['signature']], default=str,
                                              sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        etag_key = (engine_ref, 'days', _DAYS_ETAG_VERSION, _SESSIONS_ETAG_VERSION, actor_scope, planner,
                    include_colleagues, zone, start, end, now.astimezone(ZoneInfo(zone)).date().isoformat(),
                    rev_stamp, extra_sig)
        op_key = (engine_ref, _DAYS_ETAG_VERSION, _SESSIONS_ETAG_VERSION, actor_scope, planner, include_colleagues,
                  zone, start, end, rev_stamp)
    if if_none_match and reusable:
        with _SCHEDULE_CACHE_LOCK:
            entry = _schedule_etags.get(etag_key)
            if entry is not None:
                cached_tag, created_at_now, next_expiry = entry
                if created_at_now <= now and (next_expiry is None or now < next_expiry):
                    _schedule_etags.move_to_end(etag_key)
                    if if_none_match == cached_tag:
                        return cached_tag, None
    cached_ops, away = None, {}
    if reusable:
        with _SCHEDULE_CACHE_LOCK:
            entry = _operational_cache.get(op_key)
            if entry is not None:
                projections, created_at_now, next_expiry, away_then = entry
                if created_at_now <= now and (next_expiry is None or now < next_expiry):
                    _operational_cache.move_to_end(op_key)
                    cached_ops, away = projections, away_then
    if cached_ops is not None:
        now_iso = aware(now).isoformat().replace('+00:00', 'Z')
        rows = [({**source, 'operational': {**cached_ops[source['id']], 'as_of': now_iso}}
                 if source['kind'] == 'published' else source, row, version)
                for source, row, version in rows]
    else:
        shifts = None
        if planner:  # one reading of the current flags, for the warnings and for the days
            shifts = session_overlap_flags(db, actor, viewer_published_shifts(
                db, actor, [row for source, row, _ in rows if source['kind'] == 'published'], zone, start, end,
                team=True), zone, team=True)
            absences = {row['availability_id'] for shift in shifts for row in shift.get('double_booking_conflicts', ())
                        if row['code'] == 'UNAVAILABLE'}
            away = _people_away(shifts, absences and set(db.scalars(select(m.Availability.id).where(
                m.Availability.id.in_(absences), m.Availability.kind.not_in(REASON_ALLOWED_AVAILABILITY)))))
        rows = operational_sources(db, actor, rows, zone, start, end, shifts=shifts, flagged=planner)
        if reusable:
            projections = {s['id']: s['operational'] for s, _, _ in rows if s['kind'] == 'published'}
            next_expiry = _operational_expiry(rows)
            with _SCHEDULE_CACHE_LOCK:
                _prune_dead_engines(_operational_cache)
                _operational_cache[op_key] = (projections, now, next_expiry, away)
                _operational_cache.move_to_end(op_key)
                while len(_operational_cache) > 128:
                    _operational_cache.popitem(last=False)
    # The summaries repeat words of the saved checks, whose keys do not move when a person's details are removed.
    former = former_staff.of_publications(db, [s['id'] for s, _, _ in rows if s['kind'] == 'published'])
    tag = etag(_DAYS_ETAG_VERSION, start, end, actor.organisation_id, actor.department_id, actor.identity_id, actor.person_id,
               sorted(actor.roles), planner, zone, include_colleagues, former,
               [(s["id"], v, (s.get("operational") or {}).get("fingerprint")) for s, _, v in rows],
               events, markers, filtering['signature'], sorted((i, sorted(gone), there) for i, (gone, there) in away.items()))
    if reusable:
        next_expiry = _operational_expiry(rows)
        with _SCHEDULE_CACHE_LOCK:
            _prune_dead_engines(_schedule_etags)
            _schedule_etags[etag_key] = (tag, now, next_expiry)
            _schedule_etags.move_to_end(etag_key)
            while len(_schedule_etags) > 256:
                _schedule_etags.popitem(last=False)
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
        key = (engine_ref, actor.organisation_id, actor.department_id, source['id'], version, zone,
               tuple(sorted(former.get(source['id'], {}).items())))
        found = None
        if not writing:
            with _SUMMARIES_LOCK:
                found = _summaries.get(key)
                if found is not None and isinstance(_summaries, OrderedDict):
                    _summaries.move_to_end(key)
        if found is None:
            found = summary(db, source['kind'], row, zone, former.get(source['id']))
            if not writing:
                with _SUMMARIES_LOCK:
                    for old_key in [k for k in _summaries
                                    if k[0]() is None or (k[0] == engine_ref and k[1] == actor.organisation_id
                                                          and k[2] == actor.department_id
                                                          and k[3] == source['id'] and k[5] == zone and k != key)]:
                        _summaries.pop(old_key, None)
                    _summaries[key] = found
                    if isinstance(_summaries, OrderedDict):
                        _summaries.move_to_end(key)
                    while len(_summaries) > 64:
                        if isinstance(_summaries, OrderedDict):
                            _summaries.popitem(last=False)
                        else:
                            _summaries.pop(next(iter(_summaries)), None)
        allowed = allowed_by_source.get(source['id'], set()) if allowed_by_source is not None else None
        for d, counts in _day_summary(found, zone, person, allowed, staff=not planner, away=away).items():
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
    frozen = {r['id']: r for r in rows}
    frozen_ids = {workspace_id for workspace_id, workspace_rows in by_workspace.items() if any(
        (row.get('series_snapshot') or {}).get('definition', {}).get(key)
        for row in workspace_rows for key in ('usual_assignees_fixed', 'close_when_all_usual_unavailable'))}
    if frozen_ids:
        evidence = dict(db.execute(select(m.Publication.workspace_id, m.Publication.snapshot['shifts']).where(
            m.Publication.id.in_([p.id for p in pubs if p.workspace_id in frozen_ids]))).all())
        frozen.update({row['id']: row for workspace_id in frozen_ids for row in frozen_series_states(
            by_workspace[workspace_id], SimpleNamespace(snapshot={'shifts': evidence.get(workspace_id) or []}))})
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


def publication_session_flags(db, actor, publication, shifts, zone, *, team=None, partial=False, hydrated=None):
    """Enrich a publication response without changing its issued snapshot or check. `partial`: `shifts` are some of the
    publication's sessions, so a double booking may be with another of its own. `hydrated`: raw records from this read."""
    if team is None:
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
    if publication.current or partial:
        lo, hi = min(aware(row['start']) for row in shifts), max(aware(row['end']) for row in shifts)
        start, end = overlap_dates(lo, hi, zone)
        publications = [row for row in schedule.current_publications(db, [actor.department_id], start, end, light=True)
                        if row.workspace_id != publication.workspace_id] if publication.current else []
        if partial:
            publications.append(publication)
        peers = [row for row in viewer_published_shifts(db, actor, publications, zone, lo, hi, team=team, hydrated=hydrated)
                 if row['id'] not in ids]
    projected = session_overlap_flags(db, actor, shifts + peers, zone, team=team)
    return [row for row in projected if row['id'] in ids]


_STAFF_SAFE_DETAIL_KEYS = frozenset({'qualification_failures'})
# Explicit allowlists of strictly self-only finding codes safe for staff outputs
# (sessions, export, print). Any unlisted code is omitted by default.
_STAFF_SAFE_PERIOD_CODES = frozenset({
    'QUOTA_BELOW_MINIMUM',
    'QUOTA_ABOVE_MAXIMUM',
    'QUOTA_BELOW_TARGET',
    'QUOTA_ABOVE_TARGET',
    'BALANCE_GOAL',
    'WISH_UNMET',
    'RUN_TOO_SHORT',
    'RUN_TOO_LONG',
    'DAYS_OFF_SHORT',
    'WEEKENDS_TOO_LONG',
    'WEEKEND_SPLIT',
    'WEEKEND_TYPES_DIFFER',
    'SHIFT_SUCCESSION',
    'SUPERVISION_CONTINUITY',
    'DUTY_TURNS',
})
# One staff kind stands for every finding about the order of turns: same words, the whole day, no session.
STAFF_DUTY_TURNS = 'DUTY_TURNS'
_STAFF_SAFE_SHIFT_CODES = _STAFF_SAFE_PERIOD_CODES | frozenset({
    'UNAVAILABLE',
    'TIME_OVERLAP',
    'NOT_ELIGIBLE',
    'MIN_REST',
    'RESTRICTION',
    'MAX_DUTIES',
    'MAX_HOURS',
    'CONSECUTIVE_DAYS',
    'TRAVEL_BUFFER',
    'CONSECUTIVE_DUTY_DAYS',
    'REST_AFTER_DUTY_RUN',
    'CONSECUTIVE_WEEKENDS',
    'FORBIDDEN_TRANSITION',
    'EXTERNAL_ROTATION',
    'DURATION_LIMIT',
    'OVERTIME_NOT_ALLOWED',
    'EXTRA_COVER_NOT_OVERTIME',
    'RANK_NOT_ALLOWED',
    'LEAD_NOT_QUALIFIED',
    'PARTICIPATION_INVALID',
    'PERSON_INACTIVE',
    'PROGRAMME_MISSING',
    'MEMBERSHIP_MISSING',
    'ELIGIBILITY_MISSING',
    'ELIGIBILITY_ENDED',
    'CAPABILITY_NOT_GRANTED',
    'SHARED_DUTY_UNAPPROVED',
    'DUPLICATE_PARTICIPATION',
    'FULL_ASSIGNMENT_REQUIRED',
    'ROTATION_LEAVE_NEEDS_APPROVAL',
    'ROTATION_LEAVE_NOT_ALLOWED',
})
from packages.domain.schedule_export import UNAVAILABLE_SAFE_MESSAGE
_STAFF_OVERLAP_MESSAGE = 'Overlapping duties are scheduled at this time'
_STAFF_LEAD_MESSAGE = 'Lead qualification requirement is not met for this duty'
STAFF_SHARED_LINE = 'Shared rota check'
# Fixed words per kind, and the person's own numbers where the check stored them: (words, fields, how they read).
_STAFF_WORDS = {
    'MAX_HOURS': ('Your hours are above the limit', ('actual', 'maximum'), '{} h, limit {} h'),
    'CONSECUTIVE_DAYS': ('You work too many days in a row', ('days', 'maximum'), '{} days, limit {}'),
    'TRAVEL_BUFFER': ('There is too little travel time between your duties', ('actual_hours', 'required_hours'), '{} h, needs {} h'),
    'RUN_TOO_SHORT': ('You work fewer days in a row than preferred', (), ''),
    'RUN_TOO_LONG': ('You work more days in a row than preferred', (), ''),
    'DAYS_OFF_SHORT': ('You have fewer days off together than preferred', (), ''),
    'WEEKENDS_TOO_LONG': ('You work more weekends in a row than preferred', (), ''),
    'WEEKEND_SPLIT': ('You work only part of a weekend', (), ''),
    'WEEKEND_TYPES_DIFFER': ('Your duties differ across a weekend', (), ''),
    'SHIFT_SUCCESSION': ('One of your duties follows another sooner than preferred', (), ''),
    'SUPERVISION_CONTINUITY': ('Your supervision in this rotation is less regular than the rule asks for',
                               ('minimum_pairings', 'period_days'), 'at least {} every {} days'),
    STAFF_DUTY_TURNS: ('Your duty on this day is outside its planned order of turns', (), ''),
}


def _staff_words(code, detail, said):
    words, fields, form = _STAFF_WORDS[code]
    numbers = [detail.get(key) for key in fields] if isinstance(detail, dict) else []
    if numbers and all(type(n) in (int, float) and 0 <= n < 1e6 for n in numbers):
        return f"{words} ({form.format(*(f'{n:g}' for n in numbers))})"
    if fields and not detail and isinstance(said, str) and re.fullmatch(
            re.escape(f'{words} ({form})').replace(r'\{\}', r'[0-9]+(\.[0-9]+)?'), said):
        return said  # a saved reply already in these words: it keeps no detail
    return words


def staff_finding_message(finding, person_id, own_shift_ids=None):
    """The staff wording of one stored finding, or None when staff outputs leave it out."""
    if not isinstance(finding, dict) or not person_id or finding.get('person_id') != person_id:
        return None
    code, sid = finding.get('code'), finding.get('shift_id')
    if not isinstance(code, str) or not isinstance(sid, str | None):
        return None
    if code in DUTY_TURN_CODES:
        code = STAFF_DUTY_TURNS
    if code not in (_STAFF_SAFE_PERIOD_CODES if sid is None else _STAFF_SAFE_SHIFT_CODES):
        return None
    if sid is not None and own_shift_ids is not None and sid not in own_shift_ids:
        return None
    if code in _STAFF_WORDS:
        return _staff_words(code, finding.get('detail'), finding.get('message'))
    return (UNAVAILABLE_SAFE_MESSAGE if code == 'UNAVAILABLE'
            else _STAFF_OVERLAP_MESSAGE if code == 'TIME_OVERLAP'
            else _STAFF_LEAD_MESSAGE if code == 'LEAD_NOT_QUALIFIED'
            else finding.get('message') or '')


def _whole_day(moment, zone):
    try:
        day = aware(moment).astimezone(ZoneInfo(zone)).date()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None, None
    return tuple(local_midnight(day + timedelta(days=n), zone).isoformat() for n in (0, 1))


def staff_rows(db, actor, raw_findings, person_id, own_shift_ids=None):
    """The stored findings a person reads about themselves, each with what staff outputs say in its place."""
    rows, turns, zone = [], set(), None
    for finding in raw_findings or ():
        message = staff_finding_message(finding, person_id, own_shift_ids)
        if message is None:
            continue
        shown = {'message': message, **{key: finding.get(key) for key in ('code', 'shift_id', 'start', 'end')}}
        if shown['code'] in DUTY_TURN_CODES:
            zone = zone or db.get(m.Organisation, actor.organisation_id).timezone
            start, end = _whole_day(finding.get('start'), zone)
            shown.update(code=STAFF_DUTY_TURNS, severity='warning', shift_id=None, start=start, end=end)
            if (turn := (finding.get('rule_id'), start)) in turns:
                continue
            turns.add(turn)
        rows.append((finding, shown))
    return rows


def staff_safe_findings(db, actor, raw_findings, *, own_shift_ids=None, person_id=None):
    """Project a privacy-redacted subset of canonical findings for one staff member's own duties.

    Never includes colleague findings, department-wide staffing gaps, private leave notes,
    or coordinator override reasons. Applies `leave_disclosure` redaction in `own_only=True` mode.
    """
    from packages.domain.validation import remediation_type_for
    from .leave_disclosure import disclose_leave

    target_person = person_id if person_id is not None else actor.person_id
    if not target_person:
        return []
    allowed_shifts = set(own_shift_ids) if own_shift_ids is not None else None
    projected = []
    for finding, shown in staff_rows(db, actor, raw_findings, target_person, allowed_shifts):
        code = shown['code']
        raw_detail = finding.get('detail') if isinstance(finding.get('detail'), dict) else None
        safe_detail = ({k: raw_detail[k] for k in _STAFF_SAFE_DETAIL_KEYS if k in raw_detail}
                       if raw_detail else None) or None
        projected.append({
            'code': code,
            'severity': shown.get('severity', finding.get('severity')),
            'message': shown['message'],
            'shift_id': shown['shift_id'],
            'person_id': target_person,
            'start': shown['start'],
            'end': shown['end'],
            'rule_id': finding.get('rule_id'),
            'rule_version': finding.get('rule_version'),
            'remediation_type': ('schedule' if code == STAFF_DUTY_TURNS else
                                 finding.get('remediation_type') or remediation_type_for(code, detail=raw_detail)),
            'detail': safe_detail,
            **({'evidence_state': finding['evidence_state']} if finding.get('evidence_state') else {}),
            'finding_key': finding.get('finding_key') or public_finding_key(finding),
        })
    return disclose_leave(db, actor, projected, own_only=True) if projected else projected


def sessions(db, actor, start, end, exclude=(), if_none_match=None, collection_filter=None, *, session_id=None,
             include_colleagues=False):
    """In-force published duties and their directory labels, with stored coverage and findings for planners."""
    from packages.domain.validation import materialize_finding_keys
    planner = actor.permits(*PERMISSIONS['schedule.read_team'])
    include_colleagues = include_colleagues and not planner and actor.permits('staff') and actor.person_id is not None
    zone, rows = sources(db, actor, start, end, drafts=False, exclude=exclude, include_colleagues=include_colleagues,
                         running=True)
    markers = date_markers(db, actor.department_id, start, end)
    events = schedule_occurrences(db, actor, start, end)
    # Published duties are frozen, while names, pager numbers and places are read from current catalogues.
    organisation = db.get(m.Organisation, actor.organisation_id)
    department = db.get(m.Department, actor.department_id)
    filtering = _collection_context(db, actor, collection_filter, zone)
    now = m.now()
    today = now.astimezone(ZoneInfo(zone)).date().isoformat()
    writing = bool(db.new or db.dirty or db.deleted)
    engine_ref = ref(db.get_bind().engine)
    actor_scope = (actor.organisation_id, actor.department_id, actor.identity_id, actor.person_id,
                   tuple(sorted(actor.roles)), actor.is_test)
    rev_stamp = _schedule_revision_stamp(db, actor, zone, start, end, organisation, department, rows)
    extra_sig = hashlib.sha256(json.dumps([events, markers, filtering['signature']], default=str,
                                          sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    representation = _sessions_representation(planner)
    etag_key = (engine_ref, 'sessions', representation, actor_scope, planner, include_colleagues, zone, start, end,
                tuple(sorted(exclude)), session_id, today, rev_stamp, extra_sig)
    if if_none_match and not writing:
        with _SCHEDULE_CACHE_LOCK:
            entry = _schedule_etags.get(etag_key)
            if entry is not None:
                cached_tag, created_at_now, next_expiry = entry
                if created_at_now <= now and (next_expiry is None or now < next_expiry):
                    _schedule_etags.move_to_end(etag_key)
                    if if_none_match == cached_tag:
                        return cached_tag, None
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
        window_lo, window_hi = local_midnight(start, zone), local_midnight(end, zone)
        if lo >= window_lo and hi <= window_hi:
            peer_exclude = set(exclude) | {s['id'] for s, _, _ in rows}
            _, peers = sources(db, actor, first, last, drafts=False, exclude=peer_exclude)
        else:
            _, peers = sources(db, actor, first, last, drafts=False, exclude=exclude)
        if peers:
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
    tag = etag(representation, start, end, actor.organisation_id, actor.department_id,
               actor.identity_id, actor.person_id, sorted(actor.roles), planner, include_colleagues,
               zone, organisation.input_revision,
               organisation.availability_revision, department.catalogue_revision, department.leave_reason_display,
               today,
               [(shift['id'], shift['absence_reports']) for shift in shifts if shift.get('absence_reports')],
               sorted(exclude), [(s["id"], v, (s.get("operational") or {}).get("fingerprint")) for s, _, v in rows],
               events, markers, filtering['signature'], *([session_id] if session_id is not None else []))
    if not writing:
        next_expiry = _operational_expiry(rows)
        with _SCHEDULE_CACHE_LOCK:
            _prune_dead_engines(_schedule_etags)
            _schedule_etags[etag_key] = (tag, now, next_expiry)
            _schedule_etags.move_to_end(etag_key)
            while len(_schedule_etags) > 256:
                _schedule_etags.popitem(last=False)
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
        for check in former_staff.publication_checks(db, {s["publication_id"] for s in shifts}).values():
            coverage += [r for r in (check or {}).get("coverage", []) if r.get("shift_id") in ids]
            findings += [f for f in (check or {}).get("findings", []) if f.get("shift_id") in ids]
        # A check issued before findings had keys stays as it was stored; its reply names them like every other reader.
        findings = [f if f.get('finding_key') else materialize_finding_keys([f])[0] for f in findings]
        from packages.domain.rota_summary import rota_summary
        summary = rota_summary({'coverage': coverage, 'findings': findings}, shifts)
        from .leave_disclosure import with_leave_wording
        findings = with_leave_wording(db, actor, findings)
        by_session = {row['shift_id']: row for row in summary['sessions']}
        enriched = []
        for row in shifts:
            sup = session_supervision_summary([] if inactive(row) else row['participants'])
            sess = by_session.get(row['id'], {})
            sup_count = sess.get('supervisor_count', sup['supervisor_count'])
            trn_count = sess.get('trainee_count', sup['trainee_count'])
            pair_credit = sess.get('pairing_credit', sup['pairing_credit'])
            enriched.append({
                **row,
                'supervisor_count': sup_count,
                'trainee_count': trn_count,
                'pairing_credit': pair_credit,
                'session_units': shift_session_units(row),
                'staffing': {
                    'on_duty': len({p['person_id'] for p in row['participants']}),
                    'places_open': sess.get('places_open', 0),
                },
            })
        shifts = enriched
    else:
        enriched = []
        for row in shifts:
            visible = row['participants'][:staff_participant_counts.get(row['id'], len(row['participants']))]
            sup = session_supervision_summary([] if inactive(row) else visible)
            enriched.append({
                **row,
                'supervisor_count': sup['supervisor_count'],
                'trainee_count': sup['trainee_count'],
                'pairing_credit': sup['pairing_credit'],
                'session_units': shift_session_units(row),
            })
        shifts = enriched
        if actor.person_id is not None:
            own_shift_ids = {s["id"] for s in shifts if any(p["person_id"] == actor.person_id for p in s["participants"])}
            pub_ids = ({s["publication_id"] for s in shifts if s["id"] in own_shift_ids}
                       | ({row.id for _, row, _ in rows} if session_id is None else set()))
            if pub_ids:
                raw_findings = [f for check in former_staff.publication_checks(db, pub_ids).values()
                                for f in (check or {}).get("findings", [])]
                findings = staff_safe_findings(db, actor, raw_findings, own_shift_ids=own_shift_ids)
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
    locations = {i: {"id": i, "name": n, "code": short_label(n, c)} for i, n, c in db.execute(select(L.id, L.name, L.short_code).where(L.id.in_(location_ids)))} if location_ids else {}
    services = {i: {"id": i, "name": n, "code": short_label(n, c)} for i, n, c in db.execute(select(Sv.id, Sv.name, Sv.short_code).where(Sv.id.in_(service_ids)))} if service_ids else {}
    return tag, {"starts_on": start.isoformat(), "ends_on": end.isoformat(), "timezone": zone, "sources": [s for s, _, _ in rows],
                 "current_input_revision": organisation.input_revision, "current_availability_revision": organisation.availability_revision,
                 "shifts": shifts, "coverage": coverage, "findings": findings, "events": events,
                 **({'summary': summary['issued_counts']} if planner else {}),
                 **({'colleague_people': colleague_people} if colleague_people else {}),
                 "people": people, "locations": locations, "services": services, "date_set_markers": markers}

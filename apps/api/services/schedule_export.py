"""Serve one pinned rota under the viewer's current Schedule read authority."""
from itertools import islice
from unicodedata import category
from urllib.parse import quote

from fastapi import Response
from sqlalchemy import func, select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.auth import department_person, require_permission, require_role
from apps.api.errors import require
from apps.api.snapshots import project_draft_type_labels, workspace_shifts
from packages.contracts import schemas as s
from packages.domain import schedule_export as files
from packages.domain.time import aware, local_midnight
from . import schedule, schedule_view
from .common import neutral_rota_name, scoped
from .workspace_access import access_record


MAX_ROWS = 25_000
TOO_LARGE = "Choose a shorter date range or fewer sessions for this download"


def _bounded_selection(db, source, window, selected, *, own=None):
    shift, assignment = m.Shift, m.Assignment
    lo, hi = window
    query = select(shift.id).where(source, shift.start < hi, shift.end > lo)
    if own is not None:
        query = query.where(shift.cancelled.is_(False),
            shift.id.in_(select(assignment.shift_id).where(assignment.person_id == own)))
    if selected is not None:
        query = query.where(shift.id.in_(selected))
    ids = set(db.scalars(query.limit(s.SCHEDULE_EXPORT_MAX_SHIFTS + 1)))
    require(len(ids) <= s.SCHEDULE_EXPORT_MAX_SHIFTS, "EXPORT_LIMIT", TOO_LARGE)
    require(selected is None or ids == selected, "NOT_FOUND", "A selected session is unavailable", 404)
    if ids:
        # Cap the roster before the scoped schedule readers hydrate it. Counting only up to the cap also bounds
        # work for an unexpectedly large historical rota.
        roster = select(assignment.id).where(assignment.shift_id.in_(query)).limit(MAX_ROWS + 1)
        require(db.scalar(select(func.count()).select_from(roster.subquery())) <= MAX_ROWS,
                "EXPORT_LIMIT", TOO_LARGE)
    return ids


def _scope(first, last, asked, zone):
    if asked is not None:
        require(first <= asked.start < asked.end <= last, "EXPORT_RANGE",
                "Choose dates within the selected rota")
        first, last = asked.start, asked.end
    return first, last, (local_midnight(first, zone), local_midnight(last, zone))


def _workspace(db, actor, workspace_id):
    workspace = scoped(db, m.Workspace, workspace_id, actor, options=(
        defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
    require(workspace.archived_at is None, "NOT_FOUND", "Rota not found", 404)
    return workspace


def _check_version(matches):
    require(matches, "STALE_REVISION", "The rota changed. Reload the schedule and try again.", 409)


def _draft_shifts(db, workspace, window, selected):
    ids = _bounded_selection(db, m.Shift.workspace_id == workspace.id, window, selected)
    if not ids:
        return []
    shifts = workspace_shifts(db, workspace.id, window=window, shift_ids=selected)
    # Draft recurrence checks annotate absence and conflicts. Only the saved cancellation closes a draft session.
    return project_draft_type_labels(db, workspace, shifts)


def _published_shifts(db, publication, value, zone, selected, own):
    last = schedule.until(publication)
    source = schedule.in_force_clause(publication, zone)
    if own is not None:
        _, _, whole = _scope(publication.starts_on, last, None, zone)
        ids = _bounded_selection(db, source, whole, None, own=own)
        require(ids, "NOT_FOUND", "Publication not found", 404)
        shifts = schedule_view.published_shifts(db, [publication], zone, *whole, person_id=own)
        require(shifts, "NOT_FOUND", "Publication not found", 404)
    supplied = value.source
    _check_version((publication.sequence, publication.current, last) ==
                   (supplied.sequence, supplied.current, supplied.in_force_until))
    first, last, window = _scope(publication.starts_on, last, value.range, zone)
    if own is not None:
        lo, hi = window
        shifts = [row for row in shifts if aware(row["start"]) < hi and aware(row["end"]) > lo]
        visible = {row["id"] for row in shifts}
        require(selected is None or selected <= visible, "NOT_FOUND", "A selected session is unavailable", 404)
        if selected is not None:
            shifts = [row for row in shifts if row["id"] in selected]
    else:
        ids = _bounded_selection(db, source, window, selected)
        shifts = schedule_view.published_shifts(db, [publication], zone, *window, shift_ids=selected) if ids else []
    return first, last, shifts


def _labels(db, actor, shifts, person_id):
    person, location, service = m.Person, m.Location, m.Service
    people_ids = {p["person_id"] for row in shifts for p in row["participants"]
                  if person_id is None or p["person_id"] == person_id}
    location_ids = {row["location_id"] for row in shifts}
    service_ids = {sid for row in shifts for sid in row["service_ids"]}
    people = dict(db.execute(select(person.id, person.display_name).where(person.id.in_(people_ids),
        department_person(actor.organisation_id, actor.department_id))).all()) if people_ids else {}
    locations = dict(db.execute(select(location.id, location.name).where(location.id.in_(location_ids),
        location.department_id == actor.department_id)).all()) if location_ids else {}
    services = dict(db.execute(select(service.id, service.name).where(service.id.in_(service_ids),
        service.department_id == actor.department_id)).all()) if service_ids else {}
    return people, locations, services


def _attachment(name, kind, first, last, extension):
    label = ''.join(c if c.isalnum() or category(c).startswith("M") or c in "-_" else " " for c in name)
    label = "-".join(label.split())[:80].strip("-_")
    base = f"rota-{kind}"
    filename = "-".join(part for part in (base, label, str(first), str(last)) if part)
    return f'attachment; filename="{base}.{extension}"; filename*=UTF-8\'\'{quote(filename + "." + extension, safe="")}'


def download(db, actor, value: s.ScheduleExportInput, correlation_id):
    source = value.source
    person_id = value.person_id
    selected = set(value.shift_ids) if "shift_ids" in value.model_fields_set else None
    zone = schedule.zone_of(db, actor.department_id)
    private = False
    if isinstance(source, s.ScheduleExportDraft):
        require_permission(actor, "planning.read")
        workspace = _workspace(db, actor, source.id)
        _check_version(workspace.revision == source.revision)
        require(workspace.status in schedule.LIVE, "NOT_FOUND", "Draft not found", 404)
        private = access_record(db, workspace)["visibility"] == "private"
        first, last, window = _scope(workspace.starts_on, workspace.ends_on, value.range, zone)
        shifts = _draft_shifts(db, workspace, window, selected)
        version = {"revision": source.revision}
    else:
        require_role(actor, "staff", *s.PERMISSIONS["schedule.read_team"])
        own = None
        if not actor.permits(*s.PERMISSIONS["schedule.read_team"]):
            own = actor.person_id
            require(own is not None and person_id in {None, own}, "FORBIDDEN",
                    "Staff can download only their own published duties", 403)
            person_id = own
        publication = scoped(db, m.Publication, source.id, actor, options=(
            defer(m.Publication.validation), defer(m.Publication.snapshot)))
        workspace = _workspace(db, actor, publication.workspace_id)
        require(publication.current or actor.permits(*s.PERMISSIONS["publications.read_team"]),
                "NOT_FOUND", "Publication not found", 404)
        first, last, shifts = _published_shifts(db, publication, value, zone, selected, own)
        version = {"sequence": source.sequence, "current": source.current, "in_force_until": source.in_force_until.isoformat()}

    labels = _labels(db, actor, shifts, person_id)
    rows = list(islice(files.presence_rows(shifts, *labels, zone, person_id), MAX_ROWS + 1))
    require(len(rows) <= MAX_ROWS, "EXPORT_LIMIT", TOO_LARGE)
    if value.grouping is None:
        body, media_type = files.schedule_xlsx(rows), files.XLSX_MEDIA
    else:
        body, media_type = files.schedule_csv(rows, value.grouping), files.CSV_MEDIA
    response = Response(body, media_type=media_type, headers={
        "Content-Disposition": _attachment(neutral_rota_name(workspace.name), source.kind, first, last, value.format),
        "Cache-Control": "private, no-store",
    })
    detail = {"private": True} if private else {
        "source": source.kind, **version, "start": first.isoformat(), "end": last.isoformat(),
        "format": value.format, "grouping": value.grouping, "row_count": len(rows), "truncated": False,
        "person_filtered": person_id is not None, "session_selection": selected is not None,
    }
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
        action="schedule.export", target_id=None if private else source.id,
        reason="Private draft operation" if private else "Schedule download", detail=detail,
        correlation_id=correlation_id))
    return response

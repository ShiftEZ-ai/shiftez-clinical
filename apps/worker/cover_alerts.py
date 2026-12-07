"""Durable lead-time checks in the existing notification outbox."""
from collections import defaultdict
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from apps.api import models as m
from apps.api.services import published_cover_alerts as cover, schedule
from packages.domain.time import aware, local_midnight


def due_checks(db, now, limit):
    checks = []
    D, O, S = m.Department, m.Organisation, m.Shift
    departments = db.execute(select(D.id, D.cover_alert_lead_hours, O.timezone)
        .join(O, O.id == D.organisation_id).order_by(D.id)).all()
    for department_id, lead_hours, zone in departments:
        tz = ZoneInfo(zone)
        first = now.astimezone(tz).date()
        last = (now + timedelta(hours=max(lead_hours))).astimezone(tz).date() + schedule.DAY
        publications = schedule.current_publications(db, [department_id], first, last, light=True, as_query=True)
        publications = publications.where(m.Workspace.department_id == department_id, m.Workspace.status == 'published')
        for pub in db.scalars(publications):
            pub_start = local_midnight(pub.starts_on, zone)
            pub_end = local_midnight(schedule.until(pub), zone)
            for hours in lead_hours:
                lead = timedelta(hours=hours)
                # A cloned duty keeps its lineage across amendments. Keep the check even if no alert is sent.
                key = literal(f'{cover.KIND}:{department_id}:') + func.coalesce(S.lineage_id, S.id) + literal(f':{hours}')
                already_checked = select(m.Outbox.id).where(m.Outbox.event_key == key).exists()
                rows = db.execute(select(S.id, S.start, key).where(
                    S.workspace_id == pub.workspace_id, S.cancelled.is_(False),
                    S.start > now, S.start <= now + lead, S.start >= max(pub_start, aware(pub.created_at) + lead),
                    S.start < pub_end, ~already_checked).order_by(S.start, S.id).limit(limit - len(checks)))
                for shift_id, start, event_key in rows:
                    start = aware(start)
                    checks.append({'department_id': department_id, 'kind': cover.KIND, 'event_key': event_key,
                        'next_attempt_at': now, 'payload': {'publication_id': pub.id, 'shift_id': shift_id,
                            'lead_hours': hours, 'duty_start': start.isoformat(),
                            'duty_date': start.astimezone(tz).date().isoformat()}})
                if len(checks) >= limit:
                    return checks
    return checks


def enqueue(db, checks):
    insert = postgres_insert if db.bind.dialect.name == 'postgresql' else sqlite_insert
    table = m.Outbox.__table__
    db.execute(insert(table).on_conflict_do_nothing(index_elements=[table.c.event_key]), checks)


def prepare(db, events):
    """Batch the live check by publication, including overlapping duties that share cover."""
    by_workspace = defaultdict(dict)
    sources = {}
    for event in events:
        if event.kind == cover.KIND and cover.enabled(db, event) and (duty := cover.current_duty(db, event)) is not None:
            workspace, shift, _ = duty
            by_workspace[workspace.id][shift.id] = shift
            sources[event.id] = duty
    results = {}
    for workspace_id, duties in by_workspace.items():
        try:
            with db.begin_nested():
                results[workspace_id] = cover.short_duties(db, db.get(m.Workspace, workspace_id), duties.values())
        except Exception as exc:
            # Let the existing per-event retry path record failures without holding other inbox work back.
            results[workspace_id] = exc
    ready = {}
    for event_id, duty in sources.items():
        result = results[duty[0].id]
        if isinstance(result, Exception):
            ready[event_id] = result
        elif duty[1].id in result:
            ready[event_id] = duty
    return ready

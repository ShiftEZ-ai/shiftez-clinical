"""Durable lead-time checks in the existing notification outbox."""
from collections import defaultdict
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import aliased

from apps.api import models as m
from apps.api.services import published_cover_alerts as cover, schedule
from packages.domain.time import aware, local_midnight


def _first_issued(pub):
    """Find when the same duty and start first appeared in this amendment chain."""
    P, S = m.Publication, m.Shift
    columns = (P.workspace_id, P.supersedes_id, P.created_at)
    chain = select(*columns).where(P.id == pub.id).cte('cover_publications', recursive=True)
    chain = chain.union(select(*columns).join(chain, P.id == chain.c.supersedes_id)
                        .where(P.department_id == pub.department_id))
    issued = aliased(S)
    return select(func.min(chain.c.created_at)).select_from(chain).join(issued, issued.workspace_id == chain.c.workspace_id).where(
        cover.duty_lineage(issued) == cover.duty_lineage(S), issued.start == S.start, issued.cancelled.is_(False)
    ).correlate(S).scalar_subquery()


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
            first_issued = _first_issued(pub) if pub.supersedes_id else literal(aware(pub.created_at))
            for hours in lead_hours:
                lead = timedelta(hours=hours)
                # A cloned duty keeps its lineage across amendments. Keep the check even if no alert is sent.
                key = literal(f'{cover.KIND}:{department_id}:') + cover.duty_lineage(S) + literal(f':{hours}')
                already_checked = select(m.Outbox.id).where(m.Outbox.event_key == key).exists()
                query = select(S.id, S.start, key, first_issued).where(
                    S.workspace_id == pub.workspace_id, S.cancelled.is_(False),
                    S.start > now, S.start <= now + lead, S.start >= pub_start,
                    S.start < pub_end, ~already_checked).order_by(S.start, S.id)
                with db.execute(query.execution_options(yield_per=limit)) as rows:
                    for shift_id, start, event_key, issued_at in rows:
                        start = aware(start)
                        if start < aware(issued_at) + lead:
                            continue
                        checks.append({'department_id': department_id, 'event_key': event_key, 'next_attempt_at': now,
                            'publication_id': pub.id, 'shift_id': shift_id, 'lead_hours': hours,
                            'duty_start': start.isoformat(), 'duty_date': start.astimezone(tz).date().isoformat()})
                        if len(checks) >= limit:
                            return checks
    return checks


def enqueue(db, checks):
    insert = postgres_insert if db.bind.dialect.name == 'postgresql' else sqlite_insert
    table = m.Outbox.__table__
    switches = {}
    for check in checks:
        department_id = check['department_id']
        if department_id not in switches:
            # This Core insert skips the ORM flush hook, so record the delivery switches here.
            switches[department_id] = m.delivery_switches(db, department_id)
        db.execute(insert(table).on_conflict_do_nothing(index_elements=[table.c.event_key]), [{
            'department_id': department_id, 'kind': cover.KIND, 'event_key': check['event_key'],
            'next_attempt_at': check['next_attempt_at'],
            'payload': {'publication_id': check['publication_id'], 'shift_id': check['shift_id'],
                        'lead_hours': check['lead_hours'], 'duty_start': check['duty_start'],
                        'duty_date': check['duty_date'], 'delivery_at_enqueue': switches[department_id]},
        }])


def prepare(db, events):
    """Batch the live check by publication, including overlapping duties that share cover."""
    by_department = defaultdict(list)
    for event in events:
        if event.kind == cover.KIND and cover.enabled(db, event):
            by_department[event.department_id].append((event.id, cover.duty_reference(event.payload)))
    by_workspace = defaultdict(dict)
    sources = {}
    for department_id, pending in by_department.items():
        duties = cover.current_duties(db, department_id, {ref for _, ref in pending})
        for event_id, ref in pending:
            if (duty := duties.get(ref)) is not None:
                by_workspace[duty.workspace.id][duty.shift.id] = duty.shift
                sources[event_id] = duty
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
        result = results[duty.workspace.id]
        if isinstance(result, Exception):
            ready[event_id] = result
        elif duty.shift.id in result:
            ready[event_id] = duty
    return ready

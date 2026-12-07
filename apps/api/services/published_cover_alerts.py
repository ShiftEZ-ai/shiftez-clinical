"""Live mandatory cover for duties in the rota currently in force."""
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.snapshots import domain_snapshot
from packages.contracts.notification_audiences import COVER_ALERT_EVENT_ID as KIND
from packages.domain.time import aware, local_midnight
from packages.domain.validation import evaluate, finding_observations
from . import schedule


MINIMUM_FINDINGS = frozenset({'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP'})
UNCONFIRMED = 'COVER_ALERT_DELIVERY_UNCONFIRMED'


def current_duty(db, event):
    """Pin the exact issued duty and its department, including after a dated replacement."""
    P, W, S, D, O = m.Publication, m.Workspace, m.Shift, m.Department, m.Organisation
    row = db.execute(select(P, W, S, O.timezone).join(W, W.id == P.workspace_id).join(S, S.workspace_id == W.id)
        .join(D, D.id == P.department_id).join(O, O.id == D.organisation_id)
        .options(defer(P.snapshot), defer(P.validation), defer(W.review_snapshot), defer(W.validation)).where(
        P.id == event.payload['publication_id'], S.id == event.payload['shift_id'],
        P.department_id == event.department_id, W.department_id == event.department_id,
        P.current.is_(True), W.status == 'published', W.archived_at.is_(None), S.cancelled.is_(False),
        S.start > m.now())).one_or_none()
    if row is None:
        return None
    pub, workspace, shift, zone = row
    if local_midnight(pub.starts_on, zone) <= aware(shift.start) < local_midnight(schedule.until(pub), zone):
        return workspace, shift, zone
    return None


def short_duties(db, workspace, duties):
    """Use the published coverage check with live availability and the issued rules."""
    lo = min(aware(shift.start) for shift in duties)
    hi = max(aware(shift.end) for shift in duties)
    data = domain_snapshot(db, workspace, operational=True, coverage_window=(lo, hi),
                           include_objectives=False, include_fairness=False, include_manifest=False)
    result = evaluate({**data, '_skip_staffing_quota': True}, explain_findings=False)
    short = set()
    for finding in finding_observations(result):
        if finding['severity'] == 'error' and finding['code'] in MINIMUM_FINDINGS:
            short.add(finding['shift_id'])
            short.update((finding.get('detail') or {}).get('affected_shift_ids', ()))
    return short.intersection(shift.id for shift in duties)


def enabled(db, event):
    department = db.get(m.Department, event.department_id)
    return event.payload['lead_hours'] in department.cover_alert_lead_hours


def still_short(db, event):
    if not enabled(db, event) or (duty := current_duty(db, event)) is None:
        return False
    workspace, shift, _ = duty
    return bool(short_duties(db, workspace, [shift])) and aware(shift.start) > m.now()


def describe(duty):
    _, shift, zone = duty
    start = aware(shift.start).astimezone(ZoneInfo(zone))
    return f'{shift.type_snapshot["name"]} needs cover', (
        f'The duty starting {start:%a %d %b %Y at %H:%M} is below its mandatory minimum cover. '
        'Open Schedule to arrange cover.')

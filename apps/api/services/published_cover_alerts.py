"""Live mandatory cover for duties in the rota currently in force."""
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import aliased, defer

from apps.api import models as m
from apps.api.snapshots import domain_snapshot
from packages.contracts.notification_audiences import COVER_ALERT_EVENT_ID as KIND
from packages.domain.time import aware, local_midnight
from packages.domain.validation import evaluate, finding_observations
from . import schedule


MINIMUM_FINDINGS = frozenset({'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP'})
UNCONFIRMED = 'COVER_ALERT_DELIVERY_UNCONFIRMED'


@dataclass(frozen=True)
class CurrentDuty:
    publication_id: str
    workspace: m.Workspace
    shift: m.Shift
    zone: str

    def link(self):
        day = aware(self.shift.start).astimezone(ZoneInfo(self.zone)).date()
        return {'publication_id': self.publication_id, 'shift_id': self.shift.id, 'duty_date': day.isoformat()}


def duty_reference(payload):
    return payload['publication_id'], payload['shift_id']


def duty_lineage(shift):
    return func.coalesce(shift.lineage_id, shift.id)


def current_duties(db, department_id, references, *, publication_visible=True):
    """Resolve issued duty references by lineage within the department's in-force rota."""
    if not references:
        return {}
    P, W, S, D, O = m.Publication, m.Workspace, m.Shift, m.Department, m.Organisation
    issued, source = aliased(S), aliased(P)
    rows = db.execute(select(source.id, issued.id, P, W, S, O.timezone).select_from(P)
        .join(W, W.id == P.workspace_id).join(S, S.workspace_id == W.id)
        .join(D, D.id == P.department_id).join(O, O.id == D.organisation_id)
        .join(issued, duty_lineage(issued) == duty_lineage(S))
        .join(source, source.workspace_id == issued.workspace_id)
        .options(defer(P.snapshot), defer(P.validation), defer(W.review_snapshot), defer(W.validation))
        .where(issued.id.in_({shift_id for _, shift_id in references}),
        source.department_id == department_id, P.department_id == department_id, W.department_id == department_id,
        P.current.is_(True), W.status == 'published', W.archived_at.is_(None), S.cancelled.is_(False),
        S.start > m.now(), publication_visible))
    duties, ambiguous = {}, set()
    for source_id, issued_id, pub, workspace, shift, zone in rows:
        ref = (source_id, issued_id)
        day = aware(shift.start).astimezone(ZoneInfo(zone)).date()
        if ref in references and pub.starts_on <= day < schedule.until(pub):
            if ref in duties:
                ambiguous.add(ref)
            duties[ref] = CurrentDuty(pub.id, workspace, shift, zone)
    return {ref: duty for ref, duty in duties.items() if ref not in ambiguous}


def current_duty(db, event):
    ref = duty_reference(event.payload)
    return current_duties(db, event.department_id, {ref}).get(ref)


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
    return department is not None and event.payload['lead_hours'] in department.cover_alert_lead_hours


def still_short(db, event):
    if not enabled(db, event) or (duty := current_duty(db, event)) is None:
        return False
    return bool(short_duties(db, duty.workspace, [duty.shift])) and aware(duty.shift.start) > m.now()


def describe(duty):
    start = aware(duty.shift.start).astimezone(ZoneInfo(duty.zone))
    return f'{duty.shift.type_snapshot["name"]} needs cover', (
        f'The duty starting {start:%a %d %b %Y at %H:%M} is below its mandatory minimum cover. '
        'Open Schedule to arrange cover.')

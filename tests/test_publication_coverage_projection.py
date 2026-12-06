"""Coverage needs current evaluation and visible duty IDs, without a full issued-rota projection."""
from types import SimpleNamespace

import pytest

from apps.api import main as api, models as m
from apps.api.db import transaction
from packages.domain.validation import evaluate, finding_observations
from .test_bulk import preview as bulk_preview
from .test_catalogue_preview import preview as catalogue_preview
from .test_schedule_window import published_rota


def draft_with_late_qualifications(h):
    person = h.seed['people'][0]
    rank = h.configure('categories', {'name': 'Duty rank', 'starts_on': '2020-01-01'})['record']
    clinic = h.configure('services', {'name': 'Duty clinic', 'starts_on': '2020-01-01'})['record']
    duty = h.configure('assignment_types', {'name': 'Qualified duty', 'starts_on': '2020-01-01',
        'definition': {'allowed_category_ids': [rank['id']], 'requirements': [{'minimum': 1}]}})['record']
    draft = h.workspace('Draft before qualifications')
    h.command('admin', 'membership.create', {'person_id': person, 'category_id': rank['id'], 'starts_on': '2026-10-01'})
    credential = h.command('credentialer', 'eligibility.create', {
        'person_id': person, 'service_id': clinic['id'], 'starts_on': '2026-10-01'})['record']
    start, end = '2026-10-04T08:00:00+03:00', '2026-10-04T12:00:00+03:00'
    saved = h.command('coordinator', 'shift.create', {
        'workspace_id': draft['id'], 'assignment_type_id': duty['id'], 'location_id': h.seed['locations'][0],
        'service_ids': [clinic['id']], 'start': start, 'end': end,
        'participants': [{'person_id': person, 'start': start, 'end': end}]}, revision=draft['revision'])
    assert saved['validation']['valid']
    return saved, credential


def end_clinic_authorisation(h, credential):
    return h.command('credentialer', 'eligibility.end', {
        'ends_on': '2026-10-04', 'reason': 'Authorisation ends before the duty'}, credential['id'], credential['revision'])


def test_publication_rechecks_dated_qualifications_added_after_draft_capture(h):
    saved, credential = draft_with_late_qualifications(h)
    issued = h.publish(saved['workspace'])
    path = '/api/publications/' + issued['publication_id']
    original = h.get('coordinator', path)['original_validation']
    live = h.get('coordinator', path + '/coverage')['evaluation']
    assert live['valid'] and live['error_count'] == original['error_count'] == 0
    assert [row['places_filled'] for row in live['coverage']] == [1]
    assert live['coverage'] == original['coverage']

    end_clinic_authorisation(h, credential)
    live = h.get('coordinator', path + '/coverage')['evaluation']
    assert not live['valid']
    assert any(row['code'] == 'NOT_ELIGIBLE' and row['severity'] == 'error' and row['shift_id'] == saved['shift_id']
               for row in live['findings'])
    assert [row['places_filled'] for row in live['coverage']] == [0]
    assert h.get('coordinator', path)['original_validation'] == original


def test_rebuilt_published_snapshot_uses_dated_live_qualifications(h):
    saved, credential = draft_with_late_qualifications(h)
    publication = h.publish(saved['workspace'])
    path = '/api/publications/' + publication['publication_id']
    issued = h.get('coordinator', path)

    snapshot = h.snapshot(publication['workspace'])
    assert snapshot['operational'] is False
    assert evaluate(snapshot)['valid']

    end_clinic_authorisation(h, credential)
    current = evaluate(h.snapshot(publication['workspace']))
    assert any(row['code'] == 'NOT_ELIGIBLE' and row['severity'] == 'error' and row['shift_id'] == saved['shift_id']
               for row in finding_observations(current))
    assert [row['places_filled'] for row in current['coverage']] == [0]

    reread = h.get('coordinator', path)
    assert reread['snapshot'] == issued['snapshot']
    assert reread['original_validation'] == issued['original_validation']


@pytest.mark.parametrize('preview_kind', ['catalogue', 'bulk'])
def test_published_preview_counts_qualification_added_after_draft_capture(h, preview_kind):
    saved, _ = draft_with_late_qualifications(h)
    workspace = h.publish(saved['workspace'])['workspace']
    [duty] = h.detail(workspace)['shifts']
    typ = next(row for row in h.get('admin', '/api/catalogues')['assignment_types']
               if row['id'] == duty['assignment_type_id'])
    definition = typ['definition']
    [requirement] = definition['requirements']
    payload = {'catalogue': 'assignment_types', 'value': {'name': typ['name'], 'starts_on': typ['starts_on'],
        'definition': {**definition, 'requirements': [{**requirement, 'minimum': 2}]}},
        'reason': 'Check the proposed cover minimum'}
    target = {'target_id': typ['id'], 'expected_revision': typ['revision'], 'payload': payload}

    if preview_kind == 'catalogue':
        result = catalogue_preview(h, {'kind': 'catalogue.update', **target})
    else:
        result = bulk_preview(h, 'admin', {'item_kind': 'catalogue.update', 'items': [target], 'reason': payload['reason']})

    [impact] = result['impacts']
    assert impact['workspace_id'] == workspace['id'] and impact['status'] == 'published'
    assert impact['before_error_count'] == 0
    [gap] = [row for row in impact['introduced'] if row['code'] == 'COVERAGE_GAP']
    assert gap['shift_id'] == duty['id'] and gap['severity'] == 'error'
    assert gap['detail']['required'] == 2 and gap['detail']['available'] == 1


def test_approval_refuses_a_submitted_check_when_clinic_authorisation_ends(h):
    saved, credential = draft_with_late_qualifications(h)
    submitted = h.lifecycle(saved['workspace'], 'submit')['workspace']
    end_clinic_authorisation(h, credential)
    failed = h.lifecycle(submitted, 'approve', 'approver', status=409)
    assert failed['error']['code'] == 'STALE_INPUTS'
    detail = h.detail(submitted)
    assert detail['workspace']['status'] == 'submitted' and not detail['approvals']
    current = h.lifecycle(detail['workspace'], 'validate')['validation']
    assert any(row['code'] == 'NOT_ELIGIBLE' and row['severity'] == 'error' and row['shift_id'] == saved['shift_id']
               for row in current['findings'])


def test_publication_coverage_preserves_operator_and_staff_rows_without_copying_the_snapshot(h, monkeypatch):
    publication = published_rota(h)
    visible = {row["id"] for row in h.get("staff", f"/api/publications/{publication}")["snapshot"]["shifts"]}
    copies = []
    deepcopy = api.copy.deepcopy
    def counted(value):
        copies.append(value)
        return deepcopy(value)
    monkeypatch.setattr(api, "copy", SimpleNamespace(deepcopy=counted))
    path = f"/api/publications/{publication}/coverage"
    operator = h.get("coordinator", path)["evaluation"]
    staff = h.get("staff", path)["evaluation"]
    assert operator["coverage"] and staff["coverage"] == [row for row in operator["coverage"] if row["shift_id"] in visible]
    assert staff["findings"] == [] and staff["error_count"] == staff["warning_count"] == 0
    # This work-count ceiling does not depend on CI speed or coverage instrumentation.
    assert len(copies) == 0


def test_publication_coverage_accepts_slim_audit_snapshot_and_enforces_staff_duty_scope(h):
    workspace = h.workspace("Slim audit publication")
    validation = evaluate(h.snapshot(workspace))
    with transaction(h.app.state.engine, write=True) as db:
        w = db.get(m.Workspace, workspace["id"])
        w.status = "published"
        # Same snapshot shape as test_home.big_department, used by the frontend performance audit.
        publication = m.Publication(workspace_id=w.id, department_id=w.department_id, sequence=1,
            starts_on=w.starts_on, ends_on=w.ends_on, current=True, published_by=w.created_by,
            fingerprint="0" * 64, validation=validation,
            snapshot={"timezone": "Asia/Riyadh", "shifts": [], "services": {}, "locations": {}})
        db.add(publication)
        db.flush()
        path = f"/api/publications/{publication.id}/coverage"
    assert h.client("coordinator").get(path).status_code == 200
    refused = h.client("staff").get(path)
    assert refused.status_code == 404 and refused.json()["error"]["code"] == "NOT_FOUND"


@pytest.mark.postgres
def test_coverage_projection_reuses_across_apps_and_invalidates_inputs(pg, monkeypatch):
    """Separate API instances share one current projection; staff filtering never changes the stored value."""
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from tests.test_backend_scale import measure, scale_department
    from tests.test_performance_budget import python_budget
    from tests.test_staff_swaps import ordered_clock
    from packages.domain.validation import check_contracts
    from packages.domain.time import aware

    with ordered_clock(monkeypatch):
        workspace, data, _, _ = scale_department(pg)
        with transaction(pg.app.state.engine, write=True) as db:
            stored = db.get(m.Workspace, workspace['id'])
            stored.status = 'published'
            publication = m.Publication(workspace_id=stored.id, department_id=stored.department_id, sequence=1,
                starts_on=stored.starts_on, ends_on=stored.ends_on, current=True, published_by=stored.created_by,
                snapshot=data, validation={'contracts': check_contracts()}, fingerprint=data['fingerprint'])
            db.add(publication)
            db.flush()
            path = f'/api/publications/{publication.id}/coverage'
        calls, original = [], api.evaluate
        def counted(*args, **kwargs):
            calls.append(True)
            return original(*args, **kwargs)
        monkeypatch.setattr(api, 'evaluate', counted)
        pg.client('coordinator')
        initial, cold = measure(pg, 'coverage-cold', lambda: pg.get('coordinator', path))
        other_app = api.create_app(pg.settings)
        try:
            with TestClient(other_app, base_url=pg.settings.public_origin) as client:
                client.cookies.update(pg.client('coordinator').cookies)
                response, warm = measure(SimpleNamespace(app=other_app), 'coverage-other-app', lambda: client.get(path))
                assert response.status_code == 200, response.text
                assert response.json()['evaluation'] == initial['evaluation'] and len(calls) == 1
                assert warm['sql'].get('SELECT', 0) <= 12, warm
                with transaction(pg.app.state.engine) as db:
                    assert db.scalar(select(m.WorkspaceReadProjection.kind).where(
                        m.WorkspaceReadProjection.workspace_id == workspace['id'],
                        m.WorkspaceReadProjection.kind == 'publication_coverage'))
                staff = pg.get('staff', path)['evaluation']
                own = {s['id'] for s in data['shifts'] if any(p['person_id'] == pg.seed['people'][0] for p in s['participants'])}
                assert {r['shift_id'] for r in staff['coverage']} == own and staff['findings'] == []
                before = len(calls)
                assert pg.get('coordinator', path)['evaluation'] == initial['evaluation']
                assert len(calls) == before
                shift = next(s for s in data['shifts'] if any(p['person_id'] == pg.seed['people'][0] for p in s['participants']))
                with transaction(pg.app.state.engine, write=True) as db:
                    db.add(m.Availability(department_id=pg.seed['department_id'], person_id=pg.seed['people'][0],
                        start=aware(shift['start']), end=aware(shift['end']), kind='recorded_leave',
                        recorded_by=pg.seed['identities']['coordinator'], private_reason='Synthetic private absence'))
                    db.get(m.Organisation, pg.seed['organisation_id']).availability_revision += 1
                fresh = client.get(path)
                assert fresh.status_code == 200 and len(calls) == before + 1
                assert fresh.json()['evaluation'] != initial['evaluation']
                assert any(f['code'] == 'UNAVAILABLE' for f in fresh.json()['evaluation']['findings'])
        finally:
            other_app.state.engine.dispose()
    return locals()


@pytest.mark.postgres
@pytest.mark.cpu_budget
def test_coverage_projection_cpu_budget(pg, monkeypatch):
    state = test_coverage_projection_reuses_across_apps_and_invalidates_inputs(pg, monkeypatch)
    assert state['warm']['cpu_seconds'] < state['python_budget'](1), state['warm']


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_coverage_projection_wall_budget(pg, monkeypatch):
    state = test_coverage_projection_reuses_across_apps_and_invalidates_inputs(pg, monkeypatch)
    assert state['warm']['wall_seconds'] < state['python_budget'](3), state['warm']

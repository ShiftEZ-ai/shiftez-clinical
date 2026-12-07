"""Durable async fill-options jobs retain checked pages and fingerprint-bound assignment."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from packages.contracts import schemas as s
from apps.api import models as m
from apps.api.db import transaction
from apps.worker import main as worker
from apps.worker.main import process_one
from apps.api.services import staffing
from tests.conftest import TEST_PASSWORD


PATH = '/api/planner/fill-options'


def enqueue(h, workspace, shift_id, request_id=None, **extra):
    payload = {'workspace_id': workspace['id'], 'shift_id': shift_id, 'expected_revision': workspace['revision'], **extra}
    if request_id:
        payload['request_id'] = request_id
    response = h.client('coordinator').post(PATH + '?async_options=true', json=payload)
    assert response.status_code == 202, response.text
    return response.json()


def completed_options(h, workspace, shift_id, **extra):
    job_id = enqueue(h, workspace, shift_id, **extra)['job']['id']
    assert process_one(h.app.state.engine, kinds={'fill_options'})
    detail = h.get('coordinator', f'/api/jobs/{job_id}')['job']
    assert detail['status'] == 'succeeded'
    return detail['result']


def test_async_fill_options_finishes_with_exact_envelope_and_status_fallback(h):
    workspace = h.shift(h.workspace('Async fill options'), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    queued = enqueue(h, workspace, shift['id'])
    assert queued['job']['kind'] == 'fill_options'
    assert h.get('coordinator', '/api/jobs/' + queued['job']['id'] + '/status')['job']['status'] == 'queued'

    assert process_one(h.app.state.engine)
    detail = h.get('coordinator', '/api/jobs/' + queued['job']['id'])['job']
    result = detail['result']
    assert result['provisional_page'] is False
    assert result['source_fingerprint'] == queued['source_fingerprint']
    assert result['workspace_revision'] == workspace['revision']
    assert result['shift_id'] == shift['id']
    assert result['candidates']
    status = h.get('coordinator', '/api/jobs/' + queued['job']['id'] + '/status')['job']
    assert status['result']['provisional_page'] is False
    assert status['result']['source_fingerprint'] == result['source_fingerprint']
    assert not (status.get('progress') or {}).get('result')


def test_async_fill_options_cancellation_uses_generic_job_cancel(h):
    workspace = h.shift(h.workspace('Async fill options cancellation'), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    queued = enqueue(h, workspace, shift['id'])
    cancelled = h.command('coordinator', 'job.cancel', {'reason': 'Stop candidate check'}, queued['job']['id'], queued['job']['revision'])
    assert cancelled['job']['status'] == 'cancelled'
    assert process_one(h.app.state.engine) is False
    assert h.get('coordinator', '/api/jobs/' + queued['job']['id'])['job']['status'] == 'cancelled'


def test_fill_options_attach_tokens_coalesce_and_release_per_consumer(h):
    workspace = h.shift(h.workspace('Async fill options consumers'), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    first, second = enqueue(h, workspace, shift['id']), enqueue(h, workspace, shift['id'])
    assert first['consumer_token'] and second['consumer_token'] != first['consumer_token']
    assert first['job']['id'] == second['job']['id'] and first['joined'] is False and second['joined'] is True
    attached = h.command('coordinator', 'job.attach', {
        'workspace_id': workspace['id'], 'shift_id': shift['id'], 'expected_revision': workspace['revision']},
        first['job']['id'])
    assert attached['job']['id'] == first['job']['id'] and attached['consumer_token'] not in {
        first['consumer_token'], second['consumer_token']}

    released = h.command('coordinator', 'job.release', {'token': first['consumer_token']}, first['job']['id'])
    assert released['released'] is True and released['cancelled'] is False and released['job']['status'] == 'queued'
    assert h.get('coordinator', '/api/jobs/' + first['job']['id'])['job']['status'] == 'queued'

    still_running = h.command('coordinator', 'job.release', {'token': second['consumer_token']}, first['job']['id'])
    assert still_running['released'] is True and still_running['cancelled'] is False and still_running['job']['status'] == 'queued'
    cancelled = h.command('coordinator', 'job.release', {'token': attached['consumer_token']}, first['job']['id'])
    assert cancelled['released'] is True and cancelled['cancelled'] is True and cancelled['job']['status'] == 'cancelled'


def test_fill_options_release_is_idempotent(h):
    workspace = h.shift(h.workspace('Async fill options idempotent release'), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    queued = enqueue(h, workspace, shift['id'])
    first = h.command('coordinator', 'job.release', {'token': queued['consumer_token']})
    second = h.command('coordinator', 'job.release', {'token': queued['consumer_token']}, queued['job']['id'])
    assert first['cancelled'] is True and second['released'] is False and second['cancelled'] is True


def test_fill_options_release_requires_the_issuing_session(h):
    workspace = h.shift(h.workspace('Async fill options session ownership'), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    queued = enqueue(h, workspace, shift['id'])
    other = TestClient(h.app, base_url=h.settings.public_origin)
    other.headers['origin'] = h.settings.public_origin
    try:
        login = other.post('/auth/login', json={'username': 'coordinator', 'password': TEST_PASSWORD})
        assert login.status_code == 200, login.text
        other.headers['x-csrf-token'] = other.cookies['rota_csrf']
        response = other.post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json={
            'kind': 'job.release', 'target_id': queued['job']['id'], 'payload': {'token': queued['consumer_token']}})
        assert response.status_code == 403 and response.json()['error']['code'] == 'FORBIDDEN'
    finally:
        other.close()
    assert h.get('coordinator', '/api/jobs/' + queued['job']['id'])['job']['status'] == 'queued'


def test_fill_options_release_after_completion_is_harmless(h):
    workspace = h.shift(h.workspace('Async fill options finished release'), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    queued = enqueue(h, workspace, shift['id'])
    assert process_one(h.app.state.engine)
    first = h.command('coordinator', 'job.release', {'token': queued['consumer_token']}, queued['job']['id'])
    second = h.command('coordinator', 'job.release', {'token': queued['consumer_token']}, queued['job']['id'])
    assert first['released'] is True and first['cancelled'] is False and first['job']['status'] == 'succeeded'
    assert second['released'] is False and second['cancelled'] is False and second['job']['status'] == 'succeeded'


def test_async_fill_options_fails_closed_when_revision_changes(h):
    workspace = h.shift(h.workspace('Async fill options stale'), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    queued = enqueue(h, workspace, shift['id'])
    h.shift(workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])
    assert process_one(h.app.state.engine)
    detail = h.get('coordinator', '/api/jobs/' + queued['job']['id'])['job']
    assert detail['status'] == 'failed' and detail['error_code'] == 'STALE_INPUTS'


def test_async_fill_options_rechecks_inputs_changed_during_evaluation(h, monkeypatch):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    shift, = h.detail(workspace)['shifts']
    queued = enqueue(h, workspace, shift['id'])['job']
    fill = staffing.fill_options

    def add_absence(*args, **kwargs):
        result = fill(*args, **kwargs)
        h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][0],
                  'start': shift['start'], 'end': shift['end'], 'kind': 'actual_absence',
                  'private_reason': 'Synthetic absence'})
        return result

    monkeypatch.setattr(staffing, 'fill_options', add_absence)
    assert process_one(h.app.state.engine, kinds=worker.INTERACTIVE_KINDS)
    detail = h.get('coordinator', f"/api/jobs/{queued['id']}/status")['job']
    assert detail['status'] == 'failed' and detail['error_code'] == 'STALE_INPUTS'
    assert detail.get('result') is None and not (detail.get('progress') or {}).get('result')


def test_replace_publishes_checked_rows_while_evaluation_is_still_running(h, monkeypatch):
    workspace = h.shift(h.workspace(), people=[h.seed['people'][0]])['workspace']
    shift, = h.detail(workspace)['shifts']
    request = {'replace_assignment_id': shift['participants'][0]['id']}
    queued = enqueue(h, workspace, shift['id'], **request)['job']
    committed, release = Event(), Event()
    evaluate, renew = staffing.fill_options, worker.heartbeat_job

    def hold_first_page(db, actor, value, *, progress, **kwargs):
        def publish(page):
            first = not committed.is_set()
            progress(page)
            if first:
                assert release.wait(15)
        return evaluate(db, actor, value, progress=publish, **kwargs)

    def observe_commit(db, claim, progress):
        alive = renew(db, claim, progress)
        if alive and progress.get('result') and not committed.is_set():
            event.listen(db, 'after_commit', lambda _: committed.set(), once=True)
        return alive

    # The first page must have its own wake-up even when the next lease tick is far away.
    monkeypatch.setattr(worker, 'JOB_HEARTBEAT_SECONDS', 60)
    monkeypatch.setattr(worker, 'heartbeat_job', observe_commit)
    monkeypatch.setattr(staffing, 'fill_options', hold_first_page)
    path = f"/api/jobs/{queued['id']}/status"
    with ThreadPoolExecutor(max_workers=1) as background:
        running = background.submit(process_one, h.app.state.engine, kinds=worker.INTERACTIVE_KINDS)
        try:
            assert committed.wait(10), 'Checked rows were held until the lease tick'
            status = h.get('coordinator', path)['job']
            assert status['status'] == 'running'
            page = status['progress']['result']
            assert page['provisional_page'] and any(r['status'] != 'blocked' for r in page['candidates'])
            assert len(page['candidates']) < status['progress']['total']
        finally:
            release.set()
        assert running.result(timeout=10)
    final = h.get('coordinator', path)['job']['result']
    assert not final['provisional_page']
    assert page['source_fingerprint'] == final['source_fingerprint']
    assert all(row in final['candidates'] for row in page['candidates'])


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_replace_reuses_current_projection_and_runs_alongside_proof(h, monkeypatch):
    from apps.api.snapshots import fingerprints

    workspace = h.shift(h.workspace(), people=[h.seed['people'][0]])['workspace']
    shift, = h.detail(workspace)['shifts']
    with transaction(h.app.state.engine) as db:
        draft = db.get(m.Workspace, workspace['id'])
        fingerprints(db, [draft], checks={draft.id: {}}, reload=False)
    snapshots, notifications = [], []
    snapshot, signal = staffing.domain_snapshot, worker.live.signal

    def counted(*args, **kwargs):
        snapshots.append(True)
        return snapshot(*args, **kwargs)

    def signalled(db, topic, **kwargs):
        notifications.append((kwargs.get('scope'), kwargs.get('id')))
        return signal(db, topic, **kwargs)

    monkeypatch.setattr(staffing, 'domain_snapshot', counted)
    monkeypatch.setattr(worker.live, 'signal', signalled)
    queued = enqueue(h, workspace, shift['id'], replace_assignment_id=shift['participants'][0]['id'])['job']
    assert ('jobs', queued['id']) in notifications  # wake the idle worker on committed admission
    assert snapshots == []
    with transaction(h.app.state.engine, write=True) as db:
        fill = db.get(m.Job, queued['id'])
        proof = m.Job(kind='catalogue_proof', department_id=fill.department_id, workspace_id=fill.workspace_id,
                      requested_by=fill.requested_by, input_fingerprint=fill.input_fingerprint, input_snapshot={},
                      status='running', started_at=m.now(), heartbeat_at=m.now(), attempts=1)
        db.add(proof)
        db.flush()
        proof_id = proof.id

    assert process_one(h.app.state.engine, kinds=worker.INTERACTIVE_KINDS)
    job = h.get('coordinator', f"/api/jobs/{queued['id']}/status")['job']
    assert job['status'] == 'succeeded' and job['result']['candidates']
    # PostgreSQL proves the repeatable read is current; SQLite refreshes at finish.
    assert len(snapshots) == (1 if h.app.state.engine.dialect.name == 'postgresql' else 2)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, proof_id).status == 'running'


def test_async_fill_options_fingerprint_is_accepted_by_assign(h):
    workspace = h.shift(h.workspace('Async fill options assignment'), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    queued = enqueue(h, workspace, shift['id'])
    assert process_one(h.app.state.engine)
    result = h.get('coordinator', '/api/jobs/' + queued['job']['id'])['job']['result']
    candidate = next(row for row in result['candidates'] if row['status'] == 'ok')
    payload = {key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}
    payload['workspace_id'] = workspace['id']
    payload['shift_id'] = shift['id']
    payload['participants'] = [{**result['slot'], 'person_id': candidate['person_id']}]
    saved = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json={
        'kind': 'shift.update', 'expected_revision': workspace['revision'],
        'expected_fingerprint': result['source_fingerprint'], 'payload': payload})
    assert saved.status_code == 200, saved.text


def test_shared_hard_overlap_exclusion_skips_full_trial(h, monkeypatch):
    workspace = h.shift(h.workspace('Async fill options exclusions'), people=[h.seed['people'][0]])['workspace']
    workspace = h.shift(workspace, people=[])['workspace']
    source = h.snapshot(workspace)
    busy = h.seed['people'][0]
    target = next(row for row in source['shifts'] if not row['participants'])
    monkeypatch.setattr(staffing, 'evaluate', lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError('hard overlap exclusions must not enter full candidate trials')))
    [row], _ = staffing.check_people(source, target, None, {busy})
    assert row['status'] == 'blocked'
    assert row['findings'][0]['code'] == 'TIME_OVERLAP'


def test_fill_options_reports_first_page_and_honours_generic_cancellation(monkeypatch):
    from types import SimpleNamespace
    from packages.domain.solver_control import Cancelled
    from tests.test_schedule_score_scale import department

    data = department()
    data['fingerprint'] = 'synthetic-fill-options-progress'
    data['department'] = {}
    data['shifts'][0]['locked'] = False
    workspace = SimpleNamespace(**data['workspace'], status='draft', revision=1)
    db = SimpleNamespace(scalar=lambda *args: None)
    actor = SimpleNamespace(department_id=workspace.department_id, permits=lambda *roles: True)
    monkeypatch.setattr(staffing, 'scoped', lambda *args, **kwargs: workspace)
    monkeypatch.setattr(staffing, 'domain_snapshot', lambda *args, **kwargs: data)
    stamp = s.ASSIGNMENT_STAMP_PREFIX + 'a' * 64
    monkeypatch.setattr(staffing, 'assignment_stamp', lambda *args: stamp)
    from apps.api.services import published_changes
    monkeypatch.setattr(published_changes, 'validation_scope', lambda *args, **kwargs: None)
    pages = []
    with pytest.raises(Cancelled):
        staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=workspace.id, expected_revision=workspace.revision, shift_id=data['shifts'][0]['id']),
            progress=pages.append, cancelled=lambda: bool(pages))
    assert pages and pages[0]['evaluated_count'] < 20 and pages[0]['total'] == 148
    assert len(pages[0]['candidates']) == pages[0]['evaluated_count'] and pages[0]['provisional_page'] is True
    assert any(row['status'] != 'blocked' for row in pages[0]['candidates'])
    assert pages[0]['assignment_stamp'] == stamp


def supervised_department(members=None):
    """The synthetic department month with a supervised duty; Replace a paired trainee on one session."""
    import copy
    from tests.test_schedule_score_scale import department, _id

    data = department()
    dept, duty = data['department']['id'], next(iter(data['types']))
    rank, skill = _id('trainee-rank'), _id('supervisor-skill')
    data['categories'][rank] = {'id': rank, 'active': True, 'starts_on': '2020-01-01'}
    data['capabilities'][skill] = {'id': skill, 'name': 'Supervisor', 'active': True, 'starts_on': '2020-01-01'}
    people = sorted(data['people'], key=lambda pid: data['people'][pid]['display_name'])
    data['memberships'] += [{'id': _id('trainee-' + pid), 'person_id': pid, 'department_id': dept,
                             'category_id': rank, 'starts_on': '2020-01-01'} for pid in people[::3]]
    data['grants'] += [{'id': _id('grant-' + pid), 'person_id': pid, 'department_id': dept, 'capability_id': skill,
                        'service_id': None, 'starts_on': '2020-01-01'} for pid in people[1::3]]
    definition = s.TypeDefinition.model_validate({'requirements': [{'minimum': 2, 'maximum': 3}], 'supervision': {
        'trainee_category_ids': [rank], 'capability_id': skill, 'trainees_per_supervisor': 2,
        'require_pairing': True}}).model_dump(mode='json')
    data['types'][duty]['definition'] = definition
    for row in data['shifts']:
        row['type_snapshot']['definition'] = copy.deepcopy(definition)
    target = data['shifts'][40]
    busy = {p['person_id'] for row in data['shifts'] if row['start'] < target['end'] and target['start'] < row['end']
            for p in row['participants']}
    # Unrestricted, not on leave and free: people[:39] have restrictions and every tenth person has leave.
    free = [pid for n, pid in enumerate(people) if pid not in busy and n >= 39 and n % 10]
    supervisor = next(pid for pid in free if pid in people[1::3])
    trainee = next(pid for pid in free if pid in people[::3])
    target.update(locked=False, participants=[
        {'id': _id('supervisor-seat'), 'person_id': supervisor, 'start': target['start'], 'end': target['end'],
         'participation': 'staff', 'overtime': False},
        {'id': _id('trainee-seat'), 'person_id': trainee, 'start': target['start'], 'end': target['end'],
         'participation': 'staff', 'overtime': False, 'supervisor_person_id': supervisor}])
    if members is not None:
        keep = set(people[:members]) | {supervisor, trainee}
        data['memberships'] = [row for row in data['memberships'] if row['person_id'] in keep]
    data.update(fingerprint='synthetic-supervised-replace', department={})
    return data, target, target['participants'][1]


def run_fill_options(monkeypatch, data, target, replaced, **kwargs):
    import copy
    from types import SimpleNamespace
    from apps.api.services import published_changes

    workspace = SimpleNamespace(**{**data['workspace'], 'status': 'draft', 'revision': 1})
    actor = SimpleNamespace(department_id=workspace.department_id, permits=lambda *roles: True)
    monkeypatch.setattr(staffing, 'scoped', lambda *args, **kw: workspace)
    monkeypatch.setattr(staffing, 'domain_snapshot', lambda *args, **kw: copy.deepcopy(data))
    monkeypatch.setattr(staffing, 'assignment_stamp', lambda *args: s.ASSIGNMENT_STAMP_PREFIX + 'a' * 64)
    monkeypatch.setattr(published_changes, 'validation_scope', lambda *args, **kw: None)
    return staffing.fill_options(SimpleNamespace(scalar=lambda *args: None), actor, s.FillOptionsInput(
        workspace_id=workspace.id, expected_revision=1, shift_id=target['id'],
        replace_assignment_id=replaced['id'] if replaced else None),
        **kwargs)


def test_supervised_replace_first_page_precedes_whole_rota_supervision_work(monkeypatch):
    """Issue 1381: at department scale the first checked choice needs no trainee's whole-rota supervision trial."""
    from packages.domain.solver_control import Cancelled

    data, target, replaced = supervised_department()
    work, pages = [], []
    real = staffing.evaluate

    def counted(source, **kwargs):
        work.append(source.get('_staffing_baseline') or ('pairing' if source.get('_partial') else 'trial'))
        return real(source, **kwargs)

    def page(result):
        pages.append((result, list(work)))

    monkeypatch.setattr(staffing, 'evaluate', counted)
    with pytest.raises(Cancelled):
        run_fill_options(monkeypatch, data, target, replaced, progress=page, cancelled=lambda: bool(pages))
    (first, before), = pages
    assert first['provisional_page'] and first['evaluated_count'] == 1 and first['total'] == 148
    row, = first['candidates']
    assert row['status'] != 'blocked' and 'supervision' not in row
    assert 'supervision_baseline' not in before and 'pairing' not in before


def test_streamed_supervised_replace_finishes_with_the_full_scan_rows(monkeypatch):
    """Streaming order changes only when rows are checked: final rows, order, plans and pages match the full scan."""
    data, target, replaced = supervised_department(members=24)
    full = run_fill_options(monkeypatch, data, target, replaced)
    pages = []
    streamed = run_fill_options(monkeypatch, data, target, replaced, progress=pages.append)
    assert [row['person_id'] for row in full['candidates']] == [row['person_id'] for row in streamed['candidates']]
    assert streamed['candidates'] == full['candidates']
    assert any(row.get('supervision', {}).get('proposal') for row in full['candidates'])
    assert {row['status'] for row in full['candidates']} >= {'ok', 'blocked'}
    assert pages and all(row in full['candidates'] for page in pages for row in page['candidates'])

"""An applied proposal remembers the reviewed subset after a fresh API read."""
import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one
from packages.contracts.schemas import EDIT_DELTA_LIMITS, JobResult
from .test_template_scheduler_audit import lead_proposal


def assert_receipt(h, job_id, workspace_id, expected):
    detail = h.get('coordinator', '/api/jobs/' + job_id)['job']
    history = h.get('coordinator', '/api/jobs?workspace_id=' + workspace_id)['jobs']
    listed = next(job for job in history if job['id'] == job_id)
    assert detail['status'] == listed['status'] == 'applied'
    assert detail['result']['applied'] == listed['result']['applied'] == expected
    assert JobResult.model_validate(detail['result']).applied.model_dump() == expected
    assert 'additions' not in listed['result'] and 'removals' not in listed['result']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, job_id).result['applied'] == expected
    return detail['result']


def test_repeated_generation_apply_leaves_draft_and_receipt_unchanged(h, monkeypatch):
    created = h.shift(h.workspace(), people=[])
    w, session_id = created['workspace'], created['shift_id']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    payload = {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Apply reviewed placements'}
    # Exercise the reply path that exceeds the ordinary edit patch limits.
    monkeypatch.setitem(EDIT_DELTA_LIMITS, 'shifts', 0)
    reply = h.command('coordinator', 'generation.apply', payload, revision=w['revision'])
    assert reply['reconciliation']['status'] == 'applied'
    applied = reply['workspace']
    detail = h.detail(applied)
    stored_job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert stored_job['status'] == 'applied' and stored_job['result']['applied']['added_count'] > 0
    assert reply['job']['id'] == stored_job['id']
    assert reply['job']['status'] == stored_job['status']
    assert reply['job']['revision'] == stored_job['revision']
    assert reply['job']['result']['applied'] == stored_job['result']['applied']
    assert reply['delta']['base_revision'] == w['revision']
    assert reply['delta']['revision'] == applied['revision']
    assert reply['delta']['shifts'] == reply['shifts'] and reply['shifts']
    assert reply['delta']['coverage']['items']

    for revision, code in ((w['revision'], 'STALE_REVISION'), (applied['revision'], 'JOB_STATE')):
        refused = h.command('coordinator', 'generation.apply', payload, revision=revision, status=409)
        assert refused['error']['code'] == code
        assert h.detail(applied) == detail
        assert h.get('coordinator', '/api/jobs/' + job['id'])['job'] == stored_job

    undone = h.command('coordinator', 'workspace.undo', {
        'undo_of': applied['undo_change_id'], 'reason': 'Undo reviewed placements'}, applied['id'], applied['revision'])
    delta = undone['delta']
    assert delta['base_revision'] == applied['revision']
    assert delta['revision'] == undone['workspace']['revision']
    assert delta['current_fingerprint']
    assert [(row['id'], row['participants']) for row in delta['shifts']] == [(session_id, [])]
    restored = h.detail(undone['workspace'])
    assert [(row['id'], row['participants']) for row in restored['shifts']] == [(session_id, [])]
    job_after = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job_after['status'] == 'succeeded' and job_after['result']['reconciliation']['status'] == 'undone'


def test_ordinary_undo_keeps_the_command_delta_limit(h, monkeypatch):
    created = h.shift(h.workspace(), people=[])
    w, session_id = created['workspace'], created['shift_id']
    locked = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'], 'shift_ids': [session_id], 'action': 'lock', 'reason': 'Lock the synthetic session'},
        revision=w['revision'])['workspace']
    monkeypatch.setitem(EDIT_DELTA_LIMITS, 'shifts', 0)
    undone = h.command('coordinator', 'workspace.undo', {
        'undo_of': locked['undo_change_id'], 'reason': 'Restore the synthetic session'}, w['id'], locked['revision'])
    assert undone['delta'] is None
    assert [(row['id'], row['locked']) for row in undone['shifts']] == [(session_id, False)]


@pytest.mark.parametrize('harness_name', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('selection', ['partial', 'all'])
def test_generation_apply_receipt_survives_reload(request, harness_name, selection):
    h = request.getfixturevalue(harness_name)
    w = h.workspace()
    for day in ('04', '05', '06'):
        w = h.shift(w, start=f'2026-10-{day}T08:00:00+02:00',
                    end=f'2026-10-{day}T12:00:00+02:00', people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=w['revision'])['job']
    process_one(h.app.state.engine)
    proposal = h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']
    assert len(proposal['additions']) >= 3 and not proposal.get('removals')
    assert JobResult.model_validate(proposal).applied is None
    indexes = [0, 2] if selection == 'partial' else list(range(len(proposal['additions'])))
    payload = {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Apply reviewed subset'}
    if selection == 'partial':
        payload.update(addition_indexes=[2, 0, 2], removal_indexes=[])
    h.command('coordinator', 'generation.apply', payload, revision=w['revision'])
    stored = assert_receipt(h, job['id'], w['id'], {
        'addition_indexes': indexes, 'removal_indexes': [], 'added_count': len(indexes), 'removed_count': 0})
    assert stored['additions'] == proposal['additions']
    assigned = [(shift['id'], p['person_id']) for shift in h.detail(w)['shifts'] for p in shift['participants']]
    assert sorted(assigned) == sorted((proposal['additions'][i]['shift_id'],
        proposal['additions'][i]['participant']['person_id']) for i in indexes)


@pytest.mark.parametrize('removal_indexes', [None, [0, 0]])
def test_generation_apply_receipt_counts_replacements_only_after_success(h, removal_indexes):
    w, job, proposal = lead_proposal(h)
    payload = {'workspace_id': w['id'], 'job_id': job['id'], 'addition_indexes': [0, 0],
               'removal_indexes': [], 'reason': 'Apply reviewed replacement'}
    h.command('coordinator', 'generation.apply', payload, revision=w['revision'], status=422)
    assert not h.get('coordinator', '/api/jobs/' + job['id'])['job']['result'].get('applied')
    payload['removal_indexes'] = removal_indexes
    h.command('coordinator', 'generation.apply', payload, revision=w['revision'])
    stored = assert_receipt(h, job['id'], w['id'], {
        'addition_indexes': [0], 'removal_indexes': [0], 'added_count': 1, 'removed_count': 1})
    assert stored['additions'] == proposal['additions'] and stored['removals'] == proposal['removals']


def test_generation_apply_refuses_explicit_empty_duty_selection(h):
    w = h.shift(h.workspace(), people=[])['workspace']
    payload = {'workspace_id': w['id'], 'kind': 'generation'}
    job = h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        assert row.status == 'succeeded' and row.result['additions']
        row.input_snapshot = {**row.input_snapshot, 'generation_session_ids': []}
    before = h.snapshot(w)
    refused = h.command('coordinator', 'generation.apply', {
        'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Refuse an empty duty selection'},
        revision=w['revision'], status=409)
    assert refused['error']['code'] == 'INVALID_SCOPE'
    assert h.snapshot(w) == before
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.status == 'succeeded' and not row.result.get('applied')

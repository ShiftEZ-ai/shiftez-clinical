"""Exercise linked scheduling through the normal command, worker and Undo paths."""
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import generation_reconciliation, generation_sequence, jobs
from apps.worker.main import process_one
from tests.test_organisation_isolation import second_organisation


def linked(h, count=2, *, with_fixed=False):
    boundaries = ('2026-10-04', '2026-10-11', '2026-10-18', '2026-10-25')
    drafts = []
    for start, end in zip(boundaries[:count], boundaries[1:count + 1]):
        source = {'context_draft_id': drafts[-1]['id']} if drafts else {}
        workspace = h.command('coordinator', 'workspace.create', {
            'name': 'Draft ' + start, 'starts_on': start, 'ends_on': end, **source,
        })['workspace']
        workspace = h.shift(workspace, start=start + 'T08:00:00+03:00',
                            end=start + 'T12:00:00+03:00', people=[])['workspace']
        if with_fixed:
            start_time, end_time = start + 'T15:00:00+03:00', start + 'T19:00:00+03:00'
            workspace = h.shift(workspace, start=start_time, end=end_time, people=[
                {'person_id': h.seed['people'][0], 'start': start_time, 'end': end_time, 'fixed': True},
            ])['workspace']
        drafts.append(workspace)
    return drafts


def request(drafts):
    return {'steps': [{'workspace_id': draft['id'], 'expected_revision': draft['revision']}
                      for draft in drafts], 'reason': 'Apply linked synthetic drafts'}


def begin(h, drafts, **kwargs):
    return h.command('coordinator', 'generation.sequence.start', request(drafts), **kwargs)['sequence_id']


def detail(h, sequence_id, role='coordinator', status=200):
    return h.get(role, f'/api/planner/generation-sequences/{sequence_id}', status=status)


def work(h):
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)


def job_rows(h):
    with transaction(h.app.state.engine) as db:
        return {job.workspace_id: job for job in db.scalars(select(m.Job).where(m.Job.kind == 'generation'))}


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_three_linked_drafts_use_saved_receipts_and_per_apply_undo(cp_sat_engine, backend):
    h = cp_sat_engine
    drafts = linked(h, 3, with_fixed=True)
    fixed_ids = [{p['id'] for shift in h.detail(draft)['shifts'] for p in shift['participants'] if p['fixed']}
                 for draft in drafts]
    assert all(fixed_ids)
    key = str(uuid4())
    sequence = begin(h, drafts, key=key)
    assert sequence == begin(h, drafts, key=key)
    assert set(job_rows(h)) == {drafts[0]['id']}

    for index, draft in enumerate(drafts):
        work(h)  # The ordinary generation job completes first.
        job = job_rows(h)[draft['id']]
        assert job.status == 'succeeded'
        if index == 0:
            rejected = h.command('coordinator', 'generation.apply', {
                'workspace_id': draft['id'], 'job_id': job.id, 'reason': 'Attempt to apply before continuation',
            }, draft['id'], draft['revision'], status=409)
            assert rejected['error']['code'] == 'SEQUENCE_ONLY'
        work(h)  # The sequence checks and applies the retained proposal.
        step = detail(h, sequence)['steps'][index]
        assert step['status'] == 'applied'
        saved = h.detail(draft)
        assert step['saved_content_revision'] == saved['workspace']['content_revision']
        assert {p['id'] for shift in saved['shifts'] for p in shift['participants'] if p['fixed']} == fixed_ids[index]
        receipt = h.committed('coordinator', generation_sequence.step_key(sequence, index))
        assert receipt['receipt_id'] == step['apply_receipt_id']
        assert (receipt['sequence_id'], receipt['sequence_step_index']) == (sequence, index)
        if index + 1 < len(drafts):
            following = job_rows(h)[drafts[index + 1]['id']]
            assert following.input_snapshot[generation_sequence.BINDING]['previous'] == {
                'id': draft['id'], 'content_revision': step['saved_content_revision'],
            }
    completed = detail(h, sequence)
    assert completed['status'] == 'applied'
    assert all(not step['continuation_stale'] for step in completed['steps'])
    assert 'latest first' in completed['undo_guidance']

    first = h.detail(drafts[0])['workspace']
    h.lifecycle(first, 'undo')
    reviewed = detail(h, sequence)
    assert reviewed['steps'][1]['continuation_stale']
    assert h.detail(drafts[1])['workspace']['content_revision'] == completed['steps'][1]['saved_content_revision']


@pytest.mark.parametrize('after_freeze', [False, True])
def test_undo_while_next_step_waits_stops_the_sequence(cp_sat_engine, after_freeze):
    h = cp_sat_engine
    first, later = linked(h)
    sequence = begin(h, [first, later])
    work(h)
    work(h)
    if after_freeze:
        work(h)
        assert job_rows(h)[later['id']].status == 'succeeded'
    h.lifecycle(h.detail(first)['workspace'], 'undo')
    if not after_freeze:
        work(h)
        assert job_rows(h)[later['id']].error_code == 'STALE_INPUTS'
    work(h)
    stopped = detail(h, sequence)
    assert stopped['status'] == 'stale', stopped
    assert stopped['error_code'] == 'STALE_INPUTS'
    assert 'apply_receipt_id' not in stopped['steps'][1]
    assert h.detail(later)['workspace']['content_revision'] == later['content_revision']


@pytest.mark.parametrize('outcome, expected', [
    ('unknown', 'inconclusive'), ('stale', 'stale'), ('held', 'held'), ('cancel', 'cancelled'),
    ('coverage', 'failed'), ('access', 'failed'),
])
def test_step_refusals_never_queue_the_next_draft(cp_sat_engine, monkeypatch, outcome, expected):
    h = cp_sat_engine
    first, later = linked(h)
    sequence = begin(h, [first, later])
    job = job_rows(h)[first['id']]
    if outcome == 'cancel':
        h.command('coordinator', 'job.cancel', {'reason': 'Cancel synthetic generation'}, job.id, job.revision)
    else:
        work(h)
        if outcome == 'unknown':
            monkeypatch.setattr(generation_reconciliation, 'solve_continuation',
                                lambda *_args, **_kw: ('inconclusive', 'UNKNOWN'))
        elif outcome == 'stale':
            def change_next(*_args, **_kw):
                h.lifecycle(h.detail(later)['workspace'], 'undo')
                return 'feasible', 'FEASIBLE'
            monkeypatch.setattr(generation_reconciliation, 'solve_continuation', change_next)
        elif outcome == 'held':
            def held_writer(_db, _actor, _command):
                return {'reconciliation': {'id': 'held-receipt', 'status': 'held',
                                           'allocation_quality': {'observed_deficit': 2}}}
            monkeypatch.setattr(jobs, 'apply_generation', held_writer)
        elif outcome == 'coverage':
            prepare = generation_reconciliation.prepare
            def uncovered(*args, **kwargs):
                result = prepare(*args, **kwargs)
                return {**result, 'validation': {**result['validation'], 'valid': False}}
            monkeypatch.setattr(generation_reconciliation, 'prepare', uncovered)
        elif outcome == 'access':
            with transaction(h.app.state.engine, write=True) as db:
                identity = db.get(m.Identity, job.requested_by)
                link = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == identity.id,
                                                              m.RoleBinding.role == 'coordinator'))
                link.ends_on = m.now().date()
    if outcome == 'access':
        process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Job, sequence).error_code == 'ACCESS_REVOKED'
    else:
        work(h)
        stopped = detail(h, sequence)
        assert stopped['status'] == expected, stopped
        if outcome == 'stale':
            assert stopped['error_code'] == 'STALE_REVISION'
        if outcome == 'unknown':
            assert stopped['solver_status'] == 'UNKNOWN'
        if outcome == 'held':
            receipt = h.committed('coordinator', generation_sequence.step_key(sequence, 0))
            assert receipt['reconciliation']['allocation_quality']['observed_deficit'] == 2
            assert stopped['steps'][0]['allocation_quality']['observed_deficit'] == 2
    assert set(job_rows(h)) == {first['id']}
    if outcome != 'access':
        assert h.detail(first)['workspace']['content_revision'] == first['content_revision']


def test_sequence_admission_checks_role_scope_and_link_order(cp_sat_engine):
    h = cp_sat_engine
    drafts = linked(h)
    sequence = begin(h, drafts)
    h.command('approver', 'generation.sequence.start', request(drafts), status=403)
    detail(h, sequence, role='approver', status=403)
    h.command('coordinator', 'generation.sequence.start', request(drafts[::-1]), status=409)
    with transaction(h.app.state.engine, write=True) as db:
        from apps.api.auth import PASSWORDS
        from tests.conftest import TEST_PASSWORD
        second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    detail(h, sequence, role='b_coordinator', status=404)
    h.command('b_coordinator', 'generation.sequence.start', request(drafts), status=404)
    assert set(job_rows(h)) == {drafts[0]['id']}

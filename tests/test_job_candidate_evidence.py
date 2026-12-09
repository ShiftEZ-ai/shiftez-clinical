"""Retained generation evidence reads across both storage formats."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import re
from threading import Event, Lock, local
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import event, func, insert, inspect, select, text
from sqlalchemy.orm import Session

from apps.api import db as database, models as m
from apps.api.db import make_engine, retry_write, transaction
from apps.api.serialization import (CANDIDATE_EVIDENCE_REF, CANDIDATE_EVIDENCE_VERSION, JOB_GENERATION_CURRENCY,
                                   job_result_projection)
from apps.api.services.generation_resume import requeue_conflicted_generation
from apps.worker import main as worker
from apps.worker.generation_preparation import candidate_evidence_for_followup
from apps.worker.main import claim_job, finish_job
from migrations import safety
from packages.domain.input_manifest import digest
from scripts import manage
from .conftest import postgres_database
from .test_autosched_reuse_p0 import followup
from .test_autoschedule_budget_worker import expire, generation_job
from .test_solver_diagnostic_continuation import shortfall
from .test_template_scheduler_audit import use_cp_sat


@pytest.fixture(params=['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)])
def migration_url(request, tmp_path):
    if request.param == 'sqlite':
        yield 'sqlite:///' + str(tmp_path / 'evidence.db')
    else:
        with postgres_database(request.getfixturevalue('postgres_worker_url'), 'rota_test_' + uuid4().hex) as url:
            yield url


def test_candidate_evidence_migration_is_additive(migration_url):
    evidence_migration = safety.VERSIONS / '0151_job_candidate_evidence.py'
    feasibility_migration = safety.VERSIONS / '0152_feasibility_results.py'
    assert safety.classification(evidence_migration) == 'additive'
    assert safety.classification(feasibility_migration) == 'additive'
    evidence, feasibility = safety.revision(evidence_migration), safety.revision(feasibility_migration)

    def pending_through_feasibility():
        pending = manage.check_migrations(migration_url)
        return pending[:pending.index(feasibility) + 1]

    assert pending_through_feasibility()[-2:] == [evidence, feasibility]
    config = manage.alembic_config(migration_url)
    command.upgrade(config, '0148_bulk_analyze')
    assert pending_through_feasibility() == ['0150_person_inactive_from', evidence, feasibility]
    command.upgrade(config, '0150_person_inactive_from')
    engine = make_engine(migration_url)
    try:
        before = set(inspect(engine).get_table_names())
        command.upgrade(config, evidence)
        schema = inspect(engine)
        assert set(schema.get_table_names()) - before == {'job_candidate_evidence'}
        assert before <= set(schema.get_table_names())
        assert schema.get_pk_constraint('job_candidate_evidence')['constrained_columns'] == ['job_id', 'ordinal']
        [index] = schema.get_indexes('job_candidate_evidence')
        assert index['column_names'] == ['job_id', 'shift_id', 'ordinal']
        [owner] = schema.get_foreign_keys('job_candidate_evidence')
        assert owner['constrained_columns'] == ['job_id'] and owner['referred_table'] == 'jobs'
        with engine.connect() as connection:
            assert not connection.execute(select(m.JobCandidateEvidence)).first()
        before = set(schema.get_table_names())
        command.upgrade(config, feasibility)
        schema = inspect(engine)
        assert set(schema.get_table_names()) == before | {'job_feasibility_results'}
        assert schema.get_pk_constraint('job_feasibility_results')['constrained_columns'] == ['job_id', 'attempt']
        [owner] = schema.get_foreign_keys('job_feasibility_results')
        assert owner['constrained_columns'] == ['job_id'] and owner['referred_table'] == 'jobs'
        with engine.connect() as connection:
            assert not connection.execute(select(m.JobFeasibilityResult)).first()
    finally:
        engine.dispose()


def attach_evidence(db, job, rows, *, stored=True):
    reference = {'version': CANDIDATE_EVIDENCE_VERSION, 'count': len(rows), 'digest': digest(rows)}
    job.result = {key: value for key, value in job.result.items() if key != 'candidate_evidence'}
    job.result = {**job.result, CANDIDATE_EVIDENCE_REF: reference}
    job.result_summary = job_result_projection(job.kind, {**job.result, 'candidate_evidence': rows})
    if stored:
        db.add_all(m.JobCandidateEvidence(job_id=job.id, ordinal=index,
            shift_id=row.get('shift_id'), payload=row) for index, row in enumerate(rows))


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_evidence_formats_return_the_same_pages_and_permissions(request, backend):
    h = request.getfixturevalue(backend)
    workspace = h.workspace()
    rows = [{'person_id': str(index), 'shift_id': 'clinic' if index % 2 else 'other',
             'exclusions': [{'code': 'RESTRICTION'}, {'code': 'RESTRICTION'}] if index % 3 else []}
            for index in range(11)]
    with transaction(h.app.state.engine, write=True) as db:
        for identifier in ('inline-evidence', 'external-evidence', 'missing-evidence'):
            job = m.Job(id=identifier, department_id=h.seed['department_id'], workspace_id=workspace['id'],
                requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                input_fingerprint='frozen', input_snapshot={}, result={'status': 'requirements_conflict',
                                                                       'candidate_evidence': rows})
            db.add(job)
            db.flush()
            if identifier != 'inline-evidence':
                attach_evidence(db, job, rows, stored=identifier == 'external-evidence')
    inline, external = ('/api/jobs/' + name for name in ('inline-evidence', 'external-evidence'))
    with transaction(h.app.state.engine, write=True) as db:
        # A later result update must preserve the retained evidence projection.
        job = db.get(m.Job, 'external-evidence')
        job.result = {**job.result, 'score': None}
    for suffix in ('', '?full=true'):
        for url in (inline, external):
            result = h.get('coordinator', url + suffix)['job']['result']
            assert result['candidate_evidence_count'] == len(rows)
            assert 'candidate_evidence' not in result and CANDIDATE_EVIDENCE_REF not in result
    for query, matching in (('offset=2&limit=3', rows), ('shift_id=clinic&offset=2&limit=3', rows[1::2]),
                            ('shift_id=absent&offset=2&limit=3', [])):
        old, new = (h.get('coordinator', path + '/evidence?' + query) for path in (inline, external))
        assert {key: value for key, value in old.items() if key != 'job_id'} == {
            key: value for key, value in new.items() if key != 'job_id'}
        assert new['candidates'] == matching[2:5] and new['total'] == len(matching)
    for role in ('staff', 'approver'):
        h.get(role, external + '/evidence', status=403)
    problem = h.get('coordinator', '/api/jobs/missing-evidence/evidence', status=404)
    assert problem['error']['code'] == 'EVIDENCE_NOT_FOUND'


def test_followup_reuses_exact_evidence_in_both_formats(followup):
    engine, claim, rows = followup
    assert candidate_evidence_for_followup(engine, claim) == rows
    m.JobCandidateEvidence.__table__.create(engine)
    with Session(engine) as db, db.begin():
        attach_evidence(db, db.get(m.Job, 'strict'), rows)
    assert candidate_evidence_for_followup(engine, claim) == rows
    with Session(engine) as db, db.begin():
        row = db.get(m.JobCandidateEvidence, ('strict', 0))
        row.payload = {**row.payload, 'exclusions': []}
    assert candidate_evidence_for_followup(engine, claim) is None


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_worker_completion_binds_evidence_under_its_lease(request, backend):
    h = request.getfixturevalue(backend)
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, claim_job)
    rows = [{'shift_id': 'clinic', 'person_id': 'selected', 'exclusions': []},
            {'shift_id': 'clinic', 'person_id': 'unavailable', 'exclusions': [{'code': 'UNAVAILABLE'}]}]
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'additions': [], 'removals': [], 'candidate_evidence': rows}
    stored = select(m.JobCandidateEvidence.payload).where(m.JobCandidateEvidence.job_id == job_id).order_by(
        m.JobCandidateEvidence.ordinal)
    assert not retry_write(engine, lambda db: finish_job(db, {**claim, 'attempt': claim['attempt'] + 1}, proposal, None))
    with transaction(engine) as db:
        assert db.get(m.Job, job_id).status == 'running'
        assert not db.scalars(stored).all()
    assert retry_write(engine, lambda db: finish_job(db, claim, proposal, None))
    assert not retry_write(engine, lambda db: finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and 'candidate_evidence' not in job.result
        reference = {'version': CANDIDATE_EVIDENCE_VERSION, 'count': len(rows), 'digest': digest(rows)}
        assert job.result[CANDIDATE_EVIDENCE_REF] == reference
        manifest = job.input_snapshot['generation_manifest']['result']
        assert manifest[CANDIDATE_EVIDENCE_REF] == reference and manifest['hash'] == digest(job.result)
        assert list(db.scalars(stored)) == rows
    page = h.get('coordinator', f'/api/jobs/{job_id}/evidence?shift_id=clinic')
    assert page['candidates'] == rows and page['total'] == 2 and page['eligible'] == 1


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_worker_replaces_clash_evidence_on_second_finish(request, backend):
    h = request.getfixturevalue(backend)
    job_id = generation_job(h)
    engine = h.app.state.engine
    first_claim = retry_write(engine, claim_job)
    first_rows = [{'shift_id': 'clinic', 'person_id': person, 'exclusions': []}
                  for person in ('first', 'second')]
    clash = {'status': 'requirements_conflict', 'input_fingerprint': first_claim['input_fingerprint'],
             'candidate_evidence': first_rows}
    assert retry_write(engine, lambda db: finish_job(db, first_claim, clash, None))

    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.result['status'] == 'requirements_conflict'
        snapshot = {**job.input_snapshot, 'diagnostic_proposal': True}
        snapshot.pop('generation_manifest')
        requeue_conflicted_generation(job, snapshot, job.search_control, prepared=None, checkpoint=None)
    second_claim = retry_write(engine, claim_job)
    assert second_claim['id'] == first_claim['id'] and second_claim['attempt'] > first_claim['attempt']
    evidence = m.JobCandidateEvidence
    stored = select(evidence.payload).where(evidence.job_id == job_id).order_by(evidence.ordinal)
    with transaction(engine) as db:
        assert db.scalars(stored).all() == first_rows

    second_rows = [{'shift_id': 'clinic', 'person_id': 'replacement', 'exclusions': []}]
    result = {'status': 'candidate_with_gaps', 'input_fingerprint': second_claim['input_fingerprint'],
              'diagnostic_proposal': True, 'additions': [], 'removals': [], 'candidate_evidence': second_rows}
    assert retry_write(engine, lambda db: finish_job(db, second_claim, result, None))
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.error_code is None
        assert db.scalars(stored).all() == second_rows
        assert job.result[CANDIDATE_EVIDENCE_REF] == {
            'version': CANDIDATE_EVIDENCE_VERSION, 'count': len(second_rows), 'digest': digest(second_rows)}
    page = h.get('coordinator', f'/api/jobs/{job_id}/evidence')
    assert page['total'] == len(second_rows) and page['candidates'] == second_rows


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_worker_replacing_clash_evidence_preserves_other_runs(request, backend):
    h = request.getfixturevalue(backend)
    job_id = generation_job(h)
    engine = h.app.state.engine
    first_claim = retry_write(engine, claim_job)
    clash_rows = [{'shift_id': 'clinic', 'person_id': 'clash-candidate', 'exclusions': []}]
    clash = {'status': 'requirements_conflict', 'input_fingerprint': first_claim['input_fingerprint'],
             'candidate_evidence': clash_rows}
    assert retry_write(engine, lambda db: finish_job(db, first_claim, clash, None))

    other_rows = [{'shift_id': 'clinic', 'person_id': 'other-candidate', 'exclusions': []}]
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.result['status'] == 'requirements_conflict'
        other = m.Job(department_id=job.department_id, workspace_id=job.workspace_id,
                      requested_by=job.requested_by, kind='generation', status='succeeded',
                      created_at=job.created_at - timedelta(microseconds=1), supersedes=[],
                      input_fingerprint=job.input_fingerprint, input_snapshot={},
                      result={'status': 'requirements_conflict'})
        db.add(other)
        db.flush()
        attach_evidence(db, other, other_rows)
        other_id = other.id
        other_reference = other.result[CANDIDATE_EVIDENCE_REF]
        snapshot = {**job.input_snapshot, 'diagnostic_proposal': True}
        snapshot.pop('generation_manifest')
        requeue_conflicted_generation(job, snapshot, job.search_control, prepared=None, checkpoint=None)

    claim = retry_write(engine, claim_job)
    assert claim['id'] == job_id
    replacement = [{'shift_id': 'clinic', 'person_id': 'replacement', 'exclusions': []}]
    result = {'status': 'candidate_with_gaps', 'input_fingerprint': claim['input_fingerprint'],
              'diagnostic_proposal': True, 'additions': [], 'removals': [], 'candidate_evidence': replacement}
    prepared = worker.prepare_generation_finish(engine, claim, result, None, progress=None, error_detail=None)
    assert prepared is not None
    evidence = m.JobCandidateEvidence
    stored = select(evidence.ordinal, evidence.shift_id, evidence.payload)
    with transaction(engine) as db:
        assert db.execute(stored.where(evidence.job_id == job_id)).all() == [(0, 'clinic', clash_rows[0])]
    assert retry_write(engine, lambda db: finish_job(db, {**claim, '_generation_finish': prepared}, result, None))

    with transaction(engine) as db:
        assert db.get(m.Job, job_id).status == 'succeeded'
        assert db.get(m.Job, other_id).result[CANDIDATE_EVIDENCE_REF] == other_reference
        assert db.execute(stored.where(evidence.job_id == other_id)).all() == [(0, 'clinic', other_rows[0])]
        assert db.execute(stored.where(evidence.job_id == job_id)).all() == [(0, 'clinic', replacement[0])]


@pytest.mark.parametrize('exit_path, status, error', [
    ('error', 'failed', 'RuntimeError'),
    ('cancel_queued', 'cancelled', None),
    ('cancel_running', 'cancelled', None),
    ('cancel_referenced', 'cancelled', None),
    ('revoke_queued', 'failed', 'ACCESS_REVOKED'),
    ('revoke_running', 'failed', 'ACCESS_REVOKED'),
    ('lease_exhausted', 'failed', 'WORKER_LEASE_EXPIRED'),
])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_abnormal_clash_continuation_preserves_only_referenced_evidence(request, backend, exit_path, status, error):
    h = request.getfixturevalue(backend)
    use_cp_sat(h)
    engine = h.app.state.engine
    workspace_id = shortfall(h, quota=True)['workspace']['id']
    workspace = h.detail(workspace_id)['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace_id, 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    assert worker.process_one(engine, settings=h.settings)
    evidence = m.JobCandidateEvidence
    stored = select(evidence.payload).where(evidence.job_id == job_id).order_by(evidence.ordinal)
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.result['status'] == 'requirements_conflict'
        clash_result = job.result
        clash_rows = db.scalars(stored).all()
        assert len(clash_rows) == clash_result[CANDIDATE_EVIDENCE_REF]['count'] > 0
        other = m.Job(department_id=job.department_id, workspace_id=workspace_id, requested_by=job.requested_by,
                      kind='generation', status='succeeded', created_at=job.created_at - timedelta(microseconds=1),
                      input_fingerprint=job.input_fingerprint, input_snapshot={}, result={'status': 'requirements_conflict'})
        db.add(other)
        db.flush()
        attach_evidence(db, other, clash_rows)
        other_id = other.id
        foreign_org = m.Organisation(name='Second synthetic organisation')
        db.add(foreign_org)
        db.flush()
        foreign_department = m.Department(organisation_id=foreign_org.id, name='Second synthetic department')
        db.add(foreign_department)
        db.flush()
        foreign_workspace = m.Workspace(
            department_id=foreign_department.id, name='Second synthetic rota', created_by=job.requested_by,
            last_edited_by=job.requested_by, starts_on=m.now().date(), ends_on=m.now().date() + timedelta(days=1))
        db.add(foreign_workspace)
        db.flush()
        foreign_job = m.Job(department_id=foreign_department.id, workspace_id=foreign_workspace.id,
                            requested_by=job.requested_by, kind='generation', status='failed',
                            input_fingerprint='frozen', input_snapshot={}, search_control={'attempts_before_requeue': 1})
        db.add(foreign_job)
        db.flush()
        foreign_id = foreign_job.id
        foreign_row = {'shift_id': 'other-duty', 'person_id': 'other-candidate', 'exclusions': []}
        db.add(evidence(job_id=foreign_id, ordinal=0, shift_id='other-duty', payload=foreign_row))

    continued = h.command('coordinator', 'job.continue', {'reason': 'Continue with flagged requirements'}, job_id)['job']
    assert continued['id'] == job_id and continued['result'] is None
    with transaction(engine) as db:
        assert db.scalars(stored).all() == clash_rows

    if exit_path in {'cancel_running', 'cancel_referenced', 'revoke_running', 'lease_exhausted'}:
        claim = retry_write(engine, claim_job)
        assert claim['id'] == job_id
    if exit_path.startswith('cancel'):
        if exit_path == 'cancel_referenced':
            with transaction(engine, write=True) as db:
                db.get(m.Job, job_id).result = clash_result
        cancelled = h.command('coordinator', 'job.cancel', {
            'reason': 'Cancel the continued run', 'only_if_queued': exit_path == 'cancel_queued',
        }, job_id)['job']
        assert cancelled['status'] == 'cancelled'
    elif exit_path.startswith('revoke'):
        with transaction(engine, write=True) as db:
            db.get(m.Identity, continued['requested_by']).disabled = True
        if exit_path == 'revoke_running':
            prepared = worker.prepare_generation_finish(engine, claim, None, None, progress=None, error_detail=None)
            assert retry_write(engine, lambda db: finish_job(db, {**claim, '_generation_finish': prepared}, None, None))
        else:
            assert retry_write(engine, claim_job) is None
    elif exit_path == 'lease_exhausted':
        for _ in range(2):
            retry_write(engine, lambda db: expire(db, job_id))
            claim = retry_write(engine, claim_job)
            assert claim['id'] == job_id
            with transaction(engine) as db:
                assert db.scalars(stored).all() == clash_rows
        retry_write(engine, lambda db: expire(db, job_id))
        assert retry_write(engine, claim_job) is None
    else:
        def fail(*args, **kwargs):
            raise RuntimeError('Synthetic solver failure')

        assert worker.process_one(engine, scheduler=fail, settings=h.settings)

    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert (job.status, job.error_code) == (status, error)
        assert db.get(m.Job, other_id).result[CANDIDATE_EVIDENCE_REF] == clash_result[CANDIDATE_EVIDENCE_REF]
        other_evidence = select(evidence.payload).where(evidence.job_id == other_id).order_by(evidence.ordinal)
        assert db.scalars(other_evidence).all() == clash_rows
        assert db.get(evidence, (foreign_id, 0)).payload == foreign_row
        if exit_path == 'cancel_referenced':
            assert job.result[CANDIDATE_EVIDENCE_REF] == clash_result[CANDIDATE_EVIDENCE_REF]
            assert db.scalars(stored).all() == clash_rows
        else:
            assert CANDIDATE_EVIDENCE_REF not in (job.result or {})
            assert not db.scalars(stored).all()


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_worker_evidence_matches_insert_and_rolls_back(request, backend):
    h = request.getfixturevalue(backend)
    engine = h.app.state.engine
    job_id = generation_job(h)
    claim = retry_write(engine, claim_job)
    rows = [
        {'shift_id': 'clinic', 'person_id': 'first', 'exclusions': []},
        {'shift_id': None, 'person_id': 'second', 'exclusions': [{'code': 'UNAVAILABLE',
                                                               'detail': 'line\n\t\\ "\u2603"'}]},
        {'person_id': 'third', 'exclusions': [], 'eligible': False},
        {'shift_id': '', 'person_id': 'fourth', 'exclusions': []},
        {'shift_id': 'line\rbreak', 'person_id': 'fifth', 'exclusions': []},
    ]
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'additions': [], 'removals': [], 'candidate_evidence': rows}
    evidence = m.JobCandidateEvidence
    stored = select(evidence.ordinal, evidence.shift_id, evidence.payload).where(
        evidence.job_id == job_id).order_by(evidence.ordinal)
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        before = job.result, job.input_snapshot
        with db.begin_nested() as reference_write:
            db.connection().execute(insert(evidence.__table__), [
                {'job_id': job_id, 'ordinal': index, 'shift_id': row.get('shift_id'), 'payload': row}
                for index, row in enumerate(rows)])
            reference = db.execute(stored).all()
            reference_write.rollback()

    evidence_inserts = []

    @event.listens_for(engine, 'before_cursor_execute')
    def observe_insert(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.startswith('INSERT INTO job_candidate_evidence '):
            evidence_inserts.append(statement)

    def fail_after_finish(db):
        assert finish_job(db, claim, proposal, None)
        db.flush()
        assert db.get(m.Job, job_id).status == 'succeeded'
        assert db.execute(stored).all() == reference
        raise RuntimeError('forced completion failure')

    with pytest.raises(RuntimeError, match='forced completion failure'):
        retry_write(engine, fail_after_finish)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'running' and job.completed_at is None
        assert (job.result, job.input_snapshot) == before
        assert db.execute(stored).all() == []

    assert retry_write(engine, lambda db: finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        actual = db.execute(stored).all()
        assert actual == reference
        assert actual == [(index, row.get('shift_id'), row) for index, row in enumerate(rows)]
        expected_digest = digest([row.payload for row in reference])
        assert job.result[CANDIDATE_EVIDENCE_REF]['digest'] == expected_digest
        assert job.input_snapshot['generation_manifest']['result'][CANDIDATE_EVIDENCE_REF]['digest'] == expected_digest
    assert len(evidence_inserts) == (2 if backend == 'h' else 0)


def test_job_list_reports_stored_candidate_evidence_count(h):
    engine = h.app.state.engine
    job_id = generation_job(h)
    claim = retry_write(engine, claim_job)
    rows = [{'shift_id': 'clinic', 'person_id': str(index), 'exclusions': []} for index in range(2)]
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'additions': [], 'removals': [], 'candidate_evidence': rows}
    assert retry_write(engine, lambda db: finish_job(db, claim, proposal, None))

    evidence = m.JobCandidateEvidence
    with transaction(engine) as db:
        stored_count = db.scalar(select(func.count()).select_from(evidence).where(evidence.job_id == job_id))
    listed = next(job for job in h.get('coordinator', '/api/jobs')['jobs'] if job['id'] == job_id)
    assert listed['result']['candidate_evidence_count'] == stored_count == len(rows)


@pytest.fixture
def department_generation_finish(scale_harness, monkeypatch):
    from apps.api import serialization, snapshots
    from apps.worker import generation_evidence
    from packages.domain import cp_sat
    from tests.test_backend_scale import scale_department

    pg = scale_harness('pg')
    workspace, data, _, _ = scale_department(pg, assigned=False)
    other = pg.workspace('Independent draft', start='2026-12-06', end='2026-12-13')
    engine = pg.app.state.engine
    with transaction(engine, write=True) as db:
        for job in db.scalars(select(m.Job).where(m.Job.status == 'queued')):
            job.status = 'cancelled'
    selected = min(data['focus_ids'])
    job_id = pg.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
                        'session_ids': [selected]},
                        revision=workspace['revision'])['job']['id']
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.input_snapshot = {**job.input_snapshot, 'generation_engine': 'cp_sat'}
    rows = [{'shift_id': sid, 'person_id': pid, 'exclusions': [{'code': 'UNAVAILABLE'}]}
            for sid in sorted(data['focus_ids'])[:512] for pid in sorted(data['people'])[:150]]
    assert len(rows) == 512 * 150

    preparing_candidate, resume_candidate, saved_callback = Event(), Event(), Event()
    callback_writing, save_waiting = Event(), Event()
    preparing_finish, resume_finish, held = Event(), Event(), local()
    writer_work, finish_reads, timings, saves = [], [], [], []

    @contextmanager
    def tracked(engine, write=False, **options):
        previous = getattr(held, 'phase', None)
        context = options.get('context', {}) if write else {}
        phase = context.get('job_phase')
        timed = phase or ('shift.create' if context.get('command_kind') == 'shift.create' else None)
        try:
            with transaction(engine, write, **options) as db:
                started = perf_counter()
                if timed:
                    @event.listens_for(db, 'after_commit')
                    def committed(session):
                        if not session.in_nested_transaction():
                            timings.append((timed, options.get('serialize', True), perf_counter() - started))
                held.phase = phase
                yield db
                callback = db.info.get('saved_native_callback')
            if callback:
                saved_callback.set()
        finally:
            held.phase = previous

    def count_work(target, name):
        original = getattr(target, name)

        def counted(*args, **kwargs):
            if getattr(held, 'phase', None):
                writer_work.append((held.phase, name))
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, counted)

    manifest = generation_evidence.generation_manifest

    def pause_manifest(*args, **kwargs):
        preparing_finish.set()
        assert resume_finish.wait(30)
        return manifest(*args, **kwargs)

    def reads(connection, _cursor, statement, _parameters, _context, _many):
        if getattr(held, 'phase', None) == 'finish' and statement.lstrip().startswith('SELECT'):
            finish_reads.append(statement)
        if callback_writing.is_set() and statement.startswith('SELECT pg_advisory_xact_lock('):
            if connection.info.get('rota_write', {}).get('context', {}).get('command_kind') == 'shift.create':
                save_waiting.set()

    prepare_candidate, checkpoint_job = worker.prepare_candidate_write, worker.checkpoint_job
    search, generate, dumps = cp_sat._search, cp_sat.generate, worker.json.dumps

    def pause_candidate(dialect, result):
        if len(result.get('candidate_evidence', [])) == len(rows) and not preparing_candidate.is_set():
            preparing_candidate.set()
            assert resume_candidate.wait(30)
        return prepare_candidate(dialect, result)

    def checkpoint_receipt(db, claim, state, **kwargs):
        full_candidate = len((state.get('result') or {}).get('candidate_evidence', [])) == len(rows)
        if full_candidate:
            assert getattr(held, 'phase', None) == 'heartbeat'
            callback_writing.set()
            assert save_waiting.wait(10), 'The concurrent save did not reach the held writer'
        alive = checkpoint_job(db, claim, state, **kwargs)
        if full_candidate and alive:
            db.info['saved_native_callback'] = True
        return alive

    def search_with_evidence(*args, **kwargs):
        result = search(*args, **kwargs)
        result['candidate_evidence'] = rows
        return result

    def native(snapshot, *args, checkpoint=None, **kwargs):
        if checkpoint is None:
            return generate(snapshot, *args, **kwargs)

        def receive(state):
            checkpoint(state)
            if len((state.get('result') or {}).get('candidate_evidence', [])) == len(rows):
                assert saved_callback.wait(30), 'The native callback did not commit through the heartbeat'
                with transaction(engine) as db:
                    job = db.get(m.Job, job_id)
                    assert job.status == 'running' and job.result['candidate_evidence'] == rows
                    assert job.result_summary['evidence']['candidate_evidence']['all']['total'] == len(rows)

        return generate(snapshot, *args, deterministic=True, checkpoint=receive, **kwargs)

    def inspect_json(value, *args, **kwargs):
        if getattr(held, 'phase', None) and isinstance(value, dict) and (
                {'additions', 'validation'} <= value.keys() or 'candidate_evidence' in value
                or 'hint' in value or 'shifts' in value or value.get('encoding') == 'gzip'):
            writer_work.append((held.phase, 'json.dumps'))
        return dumps(value, *args, **kwargs)

    def save(start, end, *, writer_free=True):
        nonlocal other
        if writer_free:
            with engine.begin() as db:
                assert db.scalar(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': database.WRITE_LOCK_KEY})
        payload = {'workspace_id': other['id'], 'assignment_type_id': pg.seed['type'],
                   'location_id': pg.seed['locations'][0], 'service_ids': [pg.seed['services'][0]],
                   'start': start, 'end': end, 'participants': [], 'attributes': {},
                   'override_reason': 'Synthetic assignment for independent validation'}
        started = perf_counter()
        saved = pg.command('coordinator', 'shift.create', payload, revision=other['revision'],
                           hydrate_validation=False)['workspace']
        committed = perf_counter()
        other = pg.detail(saved['id'])['workspace']
        hydrated = perf_counter()
        assert other['id'] == saved['id'] and other['revision'] == saved['revision']
        saves.append({'command': committed - started, 'followup_read': hydrated - committed, 'total': hydrated - started})

    monkeypatch.setattr(database, 'transaction', tracked)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .05)
    monkeypatch.setattr(worker, 'prepare_candidate_write', pause_candidate)
    monkeypatch.setattr(worker, 'checkpoint_job', checkpoint_receipt)
    monkeypatch.setattr(worker.json, 'dumps', inspect_json)
    monkeypatch.setattr(cp_sat, '_search', search_with_evidence)
    monkeypatch.setattr(cp_sat, 'generate', native)
    monkeypatch.setattr(generation_evidence, 'generation_manifest', pause_manifest)
    count_work(worker, 'prepare_candidate_write')
    count_work(worker, 'encoded_job_json')
    count_work(worker, 'generation_preparation_key')
    count_work(generation_evidence, 'generation_manifest')
    count_work(snapshots, 'domain_snapshot')
    count_work(worker, 'evaluate')
    count_work(generation_evidence, 'job_result_projection')
    count_work(serialization, 'refresh_job_result_projection')
    event.listen(engine, 'before_cursor_execute', reads)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(worker.process_one, engine, settings=replace(pg.settings, generation_engine='cp_sat'))
            try:
                assert preparing_candidate.wait(30)
                save('2026-12-06T08:00:00+03:00', '2026-12-06T12:00:00+03:00')
                resume_candidate.set()
                assert callback_writing.wait(30)
                save('2026-12-06T14:00:00+03:00', '2026-12-06T18:00:00+03:00', writer_free=False)
                assert preparing_finish.wait(30)
                save('2026-12-07T08:00:00+03:00', '2026-12-07T12:00:00+03:00')
            finally:
                resume_candidate.set()
                save_waiting.set()
                resume_finish.set()
            assert run.result(timeout=60)
    finally:
        event.remove(engine, 'before_cursor_execute', reads)

    print('Shared writer hold seconds by phase:', {phase: max(seconds for name, shared, seconds in timings
          if name == phase and shared) for phase, shared, _ in timings if shared},
          'candidate row write seconds:', [seconds for _, shared, seconds in timings if not shared],
          'save journey seconds:', saves)
    return engine, job_id, len(rows), writer_work, finish_reads, timings, saves


@pytest.mark.postgres
def test_department_generation_finish_prepares_before_the_writer(department_generation_finish):
    engine, job_id, evidence_count, writer_work, finish_reads, timings, saves = department_generation_finish
    assert writer_work == []
    assert len(saves) == 3
    # The lease heartbeat can commit the last checkpoint before the explicit flush.
    assert {(phase, shared) for phase, shared, _ in timings} - {('checkpoint', True)} == {
        ('heartbeat', True), ('stage_candidate', False), ('finish', True), ('shift.create', True)}
    # Count writer phases only; durations stay in the wall benchmark below.
    phases = [phase for phase, _, _ in timings]
    assert phases.count('shift.create') >= len(saves)
    assert 0 < len(finish_reads) <= 12
    assert not any(re.search(r'jobs\.(?:input_snapshot|result)\b|FROM workspace_baselines', sql)
                                    for sql in finish_reads)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and worker.validated_proposal(job.result, job.input_fingerprint)
        assert job.result[CANDIDATE_EVIDENCE_REF]['count'] == evidence_count
        assert db.scalar(select(func.count()).select_from(m.JobCandidateEvidence).where(
            m.JobCandidateEvidence.job_id == job_id)) == evidence_count


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_department_generation_writer_and_concurrent_save_budgets(department_generation_finish):
    *_, timings, saves = department_generation_finish
    assert max(save['command'] for save in saves) < 5
    assert max(seconds for _, shared, seconds in timings if shared) < 5


def role_scoped_generation(h):
    from .test_generation_population import create, scope

    workspace = h.shift(h.workspace(), people=[])['workspace']
    return create(h, workspace, scope('roles', 'staff'))['id']


def scoped_proposal(snapshot):
    assert snapshot['generation_scope'] and snapshot['generation_role_bindings']
    return {'status': 'candidate_with_gaps', 'input_fingerprint': snapshot['fingerprint'],
            'additions': [], 'removals': [], 'validation': worker.evaluate(snapshot)}


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_scoped_candidate_writers_do_not_read_frozen_input(cp_sat_engine, backend, monkeypatch):
    from packages.domain import cp_sat

    h = cp_sat_engine
    job_id = role_scoped_generation(h)
    engine = h.app.state.engine
    reads = {'stage_candidate': [], 'checkpoint': []}

    def observe(connection, _cursor, statement, *_args):
        phase = connection.info.get('rota_write', {}).get('context', {}).get('job_phase')
        if phase in reads and statement.lstrip().startswith('SELECT'):
            reads[phase].append(statement)

    def solve(snapshot, *, checkpoint, **_kwargs):
        proposal = scoped_proposal(snapshot)
        checkpoint({'key': 'candidate', 'result': proposal, 'has_solution': True})
        return proposal

    # Drain the pending incumbent through the explicit checkpoint writer after candidate staging.
    inactive_monitor = SimpleNamespace(start=lambda: None, join=lambda: None)
    monkeypatch.setattr(worker, 'threading', SimpleNamespace(Event=Event, Lock=Lock, Thread=lambda **_: inactive_monitor))
    monkeypatch.setattr(cp_sat, 'generate', solve)
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        assert worker.process_one(engine, settings=h.settings)
    finally:
        event.remove(engine, 'before_cursor_execute', observe)

    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and worker.validated_proposal(job.result, job.input_fingerprint)
    for statements in reads.values():
        assert any('SELECT identities.person_id, role_bindings.role' in sql for sql in statements)
    assert {phase: [sql for sql in statements if re.search(r'jobs\.input_snapshot\b', sql)]
            for phase, statements in reads.items()} == {'stage_candidate': [], 'checkpoint': []}
    assert JOB_GENERATION_CURRENCY not in worker.json.dumps(h.get('coordinator', f'/api/jobs/{job_id}?full=true'))


@pytest.mark.parametrize('engine_name', ['legacy', 'cp_sat'])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_unscoped_candidate_writers_are_stamped_and_do_not_read_frozen_input(request, backend, engine_name,
                                                                            monkeypatch):
    from packages.domain import cp_sat

    # Every real request freezes an engine, so an unscoped job is stamped without scope or role bindings.
    h = request.getfixturevalue('cp_sat_engine' if engine_name == 'cp_sat' else backend)
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    native = engine_name == 'cp_sat'
    reads = {'stage_candidate': [], **({'checkpoint': []} if native else {})}

    def observe(connection, _cursor, statement, *_args):
        phase = connection.info.get('rota_write', {}).get('context', {}).get('job_phase')
        if phase in reads and statement.lstrip().startswith('SELECT'):
            reads[phase].append(statement)

    def proposal(snapshot):
        assert snapshot['generation_engine'] == engine_name
        assert 'generation_scope' not in snapshot and 'generation_role_bindings' not in snapshot
        return {'status': 'candidate_with_gaps', 'input_fingerprint': snapshot['fingerprint'],
                'additions': [], 'removals': [], 'validation': worker.evaluate(snapshot)}

    def solve(snapshot, *, checkpoint, **_kwargs):
        result = proposal(snapshot)
        checkpoint({'key': 'candidate', 'result': result, 'has_solution': True})
        return result

    if native:
        # Drain the pending incumbent through the explicit checkpoint writer after candidate staging.
        inactive_monitor = SimpleNamespace(start=lambda: None, join=lambda: None)
        monkeypatch.setattr(worker, 'threading',
                            SimpleNamespace(Event=Event, Lock=Lock, Thread=lambda **_: inactive_monitor))
        monkeypatch.setattr(cp_sat, 'generate', solve)
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        assert worker.process_one(engine, settings=h.settings,
                                  scheduler=None if native else lambda snapshot, **_: proposal(snapshot))
    finally:
        event.remove(engine, 'before_cursor_execute', observe)

    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and worker.validated_proposal(job.result, job.input_fingerprint)
        assert job.read_metadata[JOB_GENERATION_CURRENCY] == digest({})
    assert all(reads.values())
    assert {phase: [sql for sql in statements if re.search(r'jobs\.input_snapshot\b', sql)]
            for phase, statements in reads.items()} == {phase: [] for phase in reads}
    assert JOB_GENERATION_CURRENCY not in worker.json.dumps(h.get('coordinator', f'/api/jobs/{job_id}?full=true'))


@pytest.mark.parametrize('change', ['requester', 'role_binding', 'rebound', 'build', 'attempt', 'fingerprint'])
def test_scoped_candidate_writers_refuse_changed_authority_or_lease(h, monkeypatch, change):
    from apps.api.snapshots import generation_role_bindings

    job_id = role_scoped_generation(h)
    engine = h.app.state.engine
    persist = worker.persist_generation_candidate
    writes = []

    def change_then_write(engine, claim, proposal, **kwargs):
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            if change == 'requester':
                db.get(m.Identity, job.requested_by).disabled = True
            elif change in {'role_binding', 'rebound'}:
                binding = db.scalar(select(m.RoleBinding).where(
                    m.RoleBinding.department_id == job.department_id, m.RoleBinding.role == 'staff',
                    m.RoleBinding.identity_id == h.seed['identities']['staff']))
                binding.revoked = True
                if change == 'rebound':
                    # A replacement can share the base fingerprint while binding a different set of roles.
                    bindings = generation_role_bindings(db, db.get(m.Workspace, job.workspace_id))
                    assert bindings != claim['input']['generation_role_bindings']
                    job.input_snapshot = {**job.input_snapshot, 'generation_role_bindings': bindings}
            elif change == 'build':
                monkeypatch.setattr(worker.proof_identity, 'identity', lambda: {'source_digest': 'different-build'})
            elif change == 'attempt':
                job.attempts += 1
            else:
                job.input_fingerprint = 'different-input'
        staged = persist(engine, claim, proposal, **kwargs)
        checkpointed = retry_write(engine, lambda db: worker.checkpoint_job(
            db, claim, {'key': 'candidate', 'has_solution': True, 'result': proposal}))
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            writes.append((staged, checkpointed, job.result, job.resume_state, job.resume_checkpoint))
        return staged

    monkeypatch.setattr(worker, 'persist_generation_candidate', change_then_write)
    assert worker.process_one(engine, settings=h.settings, scheduler=lambda snapshot, **_: scoped_proposal(snapshot))
    assert writes == [(False, False, None, None, None)]


def test_scoped_candidate_writers_support_legacy_metadata_without_preparation(h):
    job_id = role_scoped_generation(h)
    engine = h.app.state.engine
    claim = retry_write(engine, claim_job)
    assert claim['id'] == job_id and worker.prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.read_metadata = {key: value for key, value in job.read_metadata.items() if key != JOB_GENERATION_CURRENCY}
    proposal = scoped_proposal(claim['input'])
    assert retry_write(engine, lambda db: worker.checkpoint_job(
        db, claim, {'key': 'candidate', 'has_solution': True, 'result': proposal}))
    assert worker.persist_generation_candidate(engine, claim, proposal)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'running' and job.result == proposal
        assert job.resume_state and job.resume_checkpoint['key'] == 'candidate'
        assert 'result' not in job.resume_checkpoint


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_native_checkpoint_cannot_replace_repaired_candidate_before_lease_recovery(request, backend, monkeypatch):
    from packages.domain import cp_sat, generation
    from .test_greedy_required_cover import minimum_repair_world

    h = request.getfixturevalue(backend)
    data, short, _, _ = minimum_repair_world(h)
    workspace = h.detail(data['workspace']['id'])['workspace']
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        for queued in db.scalars(select(m.Job).where(m.Job.status == 'queued')):
            queued.status = 'cancelled'
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
                       'generation_options': {'diagnostic_seconds': 5}}, revision=workspace['revision'])['job']['id']
    previous = {'from_job_id': 'previous-run', 'previous_search_seconds': 12}
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.input_snapshot = {**job.input_snapshot, 'generation_engine': 'cp_sat', 'continuation': previous}

    original_generate, original_search, write = cp_sat.generate, cp_sat._search, worker.retry_write
    callbacks, staged = [], []
    before_repair = None

    def interrupted_search(snapshot, budget, workers, control, *args, **kwargs):
        nonlocal before_repair
        if '_minimum_repair_people' in snapshot:
            return original_search(snapshot, budget, workers, control, *args, **kwargs)
        control.search_spent = 2
        control.mark_stop('time_limit')
        checked = worker.evaluate(snapshot)
        before_repair = {'status': 'candidate_with_gaps', 'input_fingerprint': snapshot['fingerprint'],
                         'validation': checked, 'additions': [], 'removals': [],
                         'unmet_requirements': generation.unmet_requirements(checked)}
        return dict(before_repair)

    def native(snapshot, *args, checkpoint=None, **kwargs):
        if checkpoint is None:
            return original_generate(snapshot, *args, **kwargs)

        def receive(state):
            if state.get('result'):
                # The solver now emits the repaired result. Replay the older, validated candidate instead.
                candidate = {key: value for key, value in state['result'].items() if key != 'minimum_repair'}
                candidate.update(before_repair)
                state = {**state, 'result': candidate}
                callbacks.append(candidate)
            checkpoint(state)

        return original_generate(snapshot, *args, deterministic=True, checkpoint=receive, **kwargs)

    def interrupt_after_checkpoint(engine, operation, **kwargs):
        stored = write(engine, operation, **kwargs)
        phase = kwargs.get('context', {}).get('job_phase')
        if phase == 'stage_candidate':
            with transaction(engine) as db:
                staged.append(db.get(m.Job, job_id).result)
        if phase == 'checkpoint' and staged:
            assert stored
            raise InterruptedError('Worker stopped after the pending checkpoint committed')
        return stored

    # Keep the callback pending until the completion path drains it. The PostgreSQL scale
    # test separately exercises a live monitor consuming the full callback.
    inactive_monitor = SimpleNamespace(start=lambda: None, join=lambda: None)
    monkeypatch.setattr(worker, 'threading', SimpleNamespace(Event=Event, Lock=Lock, Thread=lambda **_: inactive_monitor))
    monkeypatch.setattr(cp_sat, '_search', interrupted_search)
    monkeypatch.setattr(cp_sat, 'generate', native)
    monkeypatch.setattr(worker, 'retry_write', interrupt_after_checkpoint)

    with pytest.raises(InterruptedError, match='pending checkpoint committed'):
        worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))

    before, = callbacks
    newest, = staged
    assert before['additions'] == [] and 'continuation' not in before
    assert {value['participant']['person_id'] for value in newest['additions']} == {short}
    assert newest['minimum_repair']['added'] == 1 and newest['validation'] != before['validation']
    assert newest['continuation'] == {**previous, 'search_seconds': 2, 'total_search_seconds': 14}
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'running' and job.result == newest and job.resume_checkpoint
        assert job.search_control['spent_seconds'] == 2

    retry_write(engine, lambda db: expire(db, job_id))
    assert retry_write(engine, worker.claim_job) is None
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.attempts == 1 and job.result == newest
        assert job.search_control['spent_seconds'] == 2
        assert job.resume_state is None and job.resume_checkpoint is None


@pytest.mark.parametrize('change', ['cancel', 'revoke', 'archive', 'input', 'role_binding'])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_generation_finish_rechecks_lease_and_authority(request, monkeypatch, change, backend):
    from apps.api.snapshots import generation_role_bindings

    h = request.getfixturevalue(backend)
    job_id = generation_job(h)
    engine = h.app.state.engine
    prepare = worker.prepare_generation_finish
    preparations = []
    def change_after_prepare(*args, **kwargs):
        if change == 'role_binding' and not preparations:
            with transaction(engine, write=True) as db:
                job = db.get(m.Job, job_id)
                bindings = generation_role_bindings(db, db.get(m.Workspace, job.workspace_id))
                assert bindings
                job.input_snapshot = {**job.input_snapshot, 'generation_role_bindings': bindings}
        plan = prepare(*args, **kwargs)
        preparations.append(plan[2][0]['error_code'])
        if len(preparations) == 1:
            with transaction(engine, write=True) as db:
                job = db.get(m.Job, job_id)
                if change == 'cancel':
                    job.status = 'cancelled'
                elif change == 'revoke':
                    db.get(m.Identity, job.requested_by).disabled = True
                elif change == 'archive':
                    db.get(m.Workspace, job.workspace_id).archived_at = m.now()
                elif change == 'role_binding':
                    binding = db.scalar(select(m.RoleBinding).where(
                        m.RoleBinding.department_id == job.department_id, m.RoleBinding.role == 'staff',
                        m.RoleBinding.identity_id == h.seed['identities']['staff']))
                    binding.revoked = True
                else:
                    job.input_fingerprint = 'different'
        return plan

    monkeypatch.setattr(worker, 'prepare_generation_finish', change_after_prepare)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'),
                              scheduler=lambda *_a, **_kw: {'status': 'requirements_conflict',
                                  'candidate_evidence': [{'shift_id': 'duty', 'exclusions': []}]})
    expected = {'cancel': None, 'revoke': 'ACCESS_REVOKED'}.get(change, 'STALE_INPUTS')
    assert preparations == ([None] if change == 'cancel' else [None, expected])
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == ('cancelled' if change == 'cancel' else 'failed')
        assert job.error_code == expected
        assert job.result is None
        assert not db.scalars(select(m.JobCandidateEvidence).where(m.JobCandidateEvidence.job_id == job_id)).all()


def test_generation_finish_does_not_promote_a_bare_checkpoint(h, monkeypatch):
    job_id = generation_job(h)
    engine = h.app.state.engine
    evaluated = []
    original_evaluate = worker.evaluate

    def evaluate(data):
        evaluated.append(data)
        return original_evaluate(data)

    def solve(snapshot, **_):
        # A legacy incumbent lacks both validation and a binding to a saved model.
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            job.result = {'status': 'candidate_with_gaps', 'input_fingerprint': snapshot['fingerprint'],
                          'checkpointed': True, 'additions': [], 'removals': []}
        return {'status': 'unknown_time_limit'}

    monkeypatch.setattr(worker, 'evaluate', evaluate)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'), scheduler=solve)
    assert evaluated == []
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.result['status'] == 'unknown_time_limit'
        assert not {'validation', 'additions', 'removals', 'checkpointed'} & job.result.keys()


def test_prepared_generation_finish_logs_a_baseline_refusal(h, monkeypatch, caplog):
    from apps.api import workspace_baselines
    from apps.api.errors import Problem

    job_id = generation_job(h)
    engine = h.app.state.engine
    private_detail = 'synthetic detail excluded from worker logs'

    def solve(*_args, **_kwargs):
        def reject_baseline(*_args):
            raise Problem(409, 'BASELINE_INVALID', private_detail)

        monkeypatch.setattr(workspace_baselines, 'verify_generation_snapshot', reject_baseline)
        return {'status': 'requirements_conflict'}

    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'),
                              scheduler=solve)
    receipt, = [row for row in caplog.records if row.message == 'job_finished' and row.job_id == job_id]
    assert (receipt.status, receipt.error_code, receipt.exception_type) == ('failed', 'BASELINE_INVALID', 'Problem')
    assert any(frame['function'] == 'prepare_generation_result' for frame in receipt.error_frames)
    assert private_detail not in str(receipt.__dict__)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert (job.status, job.error_code, job.result) == ('failed', 'BASELINE_INVALID', None)

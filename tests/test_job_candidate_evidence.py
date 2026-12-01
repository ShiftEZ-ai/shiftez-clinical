"""Retained generation evidence reads across both storage formats."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import re
from threading import Event, local
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import event, func, insert, inspect, select, text
from sqlalchemy.orm import Session

from apps.api import db as database, models as m
from apps.api.db import make_engine, retry_write, transaction
from apps.api.serialization import CANDIDATE_EVIDENCE_REF, CANDIDATE_EVIDENCE_VERSION, job_result_projection
from apps.worker import main as worker
from apps.worker.generation_preparation import candidate_evidence_for_followup
from apps.worker.main import claim_job, finish_job
from migrations import safety
from packages.domain.input_manifest import digest
from scripts import manage
from .conftest import postgres_database
from .test_autosched_reuse_p0 import followup
from .test_autoschedule_budget_worker import generation_job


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


@pytest.mark.postgres
def test_department_generation_finish_prepares_before_the_writer(scale_harness, monkeypatch):
    from apps.api import serialization, snapshots
    from apps.worker import generation_evidence
    from tests.test_backend_scale import scale_department

    pg = scale_harness('pg')
    workspace, data, _, _ = scale_department(pg, assigned=False)
    other = pg.workspace('Independent draft', start='2026-12-06', end='2026-12-13')
    engine = pg.app.state.engine
    with transaction(engine, write=True) as db:
        for job in db.scalars(select(m.Job).where(m.Job.status == 'queued')):
            job.status = 'cancelled'
    job_id = pg.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                        revision=workspace['revision'])['job']['id']
    rows = [{'shift_id': sid, 'person_id': pid, 'exclusions': [{'code': 'UNAVAILABLE'}]}
            for sid in sorted(data['focus_ids'])[:512] for pid in sorted(data['people'])[:150]]
    assert len(rows) == 512 * 150

    preparing, resume, held = Event(), Event(), local()
    writer_work, finish_reads = [], []

    @contextmanager
    def tracked(engine, write=False, **options):
        previous = getattr(held, 'finish', False)
        try:
            with transaction(engine, write, **options) as db:
                held.finish = write and options.get('serialize', True) and (
                    options.get('context', {}).get('job_phase') == 'finish')
                yield db
        finally:
            held.finish = previous

    def count_work(target, name):
        original = getattr(target, name)

        def counted(*args, **kwargs):
            if getattr(held, 'finish', False):
                writer_work.append(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, counted)

    manifest = generation_evidence.generation_manifest

    def pause_manifest(*args, **kwargs):
        preparing.set()
        assert resume.wait(30)
        return manifest(*args, **kwargs)

    def reads(_connection, _cursor, statement, _parameters, _context, _many):
        if getattr(held, 'finish', False) and statement.lstrip().startswith('SELECT'):
            finish_reads.append(statement)

    monkeypatch.setattr(database, 'transaction', tracked)
    monkeypatch.setattr(generation_evidence, 'generation_manifest', pause_manifest)
    count_work(generation_evidence, 'generation_manifest')
    count_work(snapshots, 'domain_snapshot')
    count_work(worker, 'evaluate')
    count_work(generation_evidence, 'job_result_projection')
    count_work(serialization, 'refresh_job_result_projection')
    event.listen(engine, 'before_cursor_execute', reads)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(worker.process_one, engine, settings=pg.settings,
                              scheduler=lambda *_a, **_kw: {'status': 'requirements_conflict',
                                                           'candidate_evidence': rows})
            try:
                assert preparing.wait(30)
                with engine.begin() as db:
                    assert db.scalar(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': database.WRITE_LOCK_KEY})
                assert pg.shift(other, start='2026-12-06T08:00:00+03:00',
                                end='2026-12-06T12:00:00+03:00', people=[])['workspace']
            finally:
                resume.set()
            assert run.result(timeout=60)
    finally:
        event.remove(engine, 'before_cursor_execute', reads)

    assert writer_work == []
    assert 0 < len(finish_reads) <= 12
    assert not any(re.search(r'jobs\.(?:input_snapshot|result)\b|FROM workspace_baselines', sql)
                                    for sql in finish_reads)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded'
        assert job.result[CANDIDATE_EVIDENCE_REF]['count'] == len(rows)
        assert db.scalar(select(func.count()).select_from(m.JobCandidateEvidence).where(
            m.JobCandidateEvidence.job_id == job_id)) == len(rows)


@pytest.mark.parametrize('change', ['cancel', 'revoke', 'archive', 'input'])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_generation_finish_rechecks_lease_and_authority(request, monkeypatch, change, backend):
    h = request.getfixturevalue(backend)
    job_id = generation_job(h)
    engine = h.app.state.engine
    prepare = worker.prepare_generation_finish
    preparations = []

    def change_after_prepare(*args, **kwargs):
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
                else:
                    job.input_fingerprint = 'different'
        return plan

    monkeypatch.setattr(worker, 'prepare_generation_finish', change_after_prepare)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'),
                              scheduler=lambda *_a, **_kw: {'status': 'requirements_conflict',
                                  'candidate_evidence': [{'shift_id': 'duty', 'exclusions': []}]})
    expected = {'cancel': None, 'revoke': 'ACCESS_REVOKED', 'archive': 'STALE_INPUTS',
                'input': 'STALE_INPUTS'}[change]
    assert preparations == ([None] if change == 'cancel' else [None, expected])
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == ('cancelled' if change == 'cancel' else 'failed')
        assert job.error_code == expected
        assert job.result is None
        assert not db.scalars(select(m.JobCandidateEvidence).where(m.JobCandidateEvidence.job_id == job_id)).all()


def test_generation_finish_validates_recovered_checkpoint_before_the_writer(h, monkeypatch):
    job_id = generation_job(h)
    engine = h.app.state.engine
    evaluated = []
    original_evaluate, original_transaction = worker.evaluate, database.transaction
    held = local()

    @contextmanager
    def tracked(engine, write=False, **options):
        with original_transaction(engine, write, **options) as db:
            previous = getattr(held, 'writer', False)
            held.writer = write
            try:
                yield db
            finally:
                held.writer = previous

    def evaluate(data):
        evaluated.append(getattr(held, 'writer', False))
        return original_evaluate(data)

    def solve(snapshot, **_):
        # An incumbent survived without its final validation.
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            job.result = {'status': 'candidate_with_gaps', 'input_fingerprint': snapshot['fingerprint'],
                          'checkpointed': True, 'additions': [], 'removals': []}
        return {'status': 'unknown_time_limit'}

    monkeypatch.setattr(database, 'transaction', tracked)
    monkeypatch.setattr(worker, 'evaluate', evaluate)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'), scheduler=solve)
    assert evaluated == [False]
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and isinstance(job.result['validation'], dict)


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

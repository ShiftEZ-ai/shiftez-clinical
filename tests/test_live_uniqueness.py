"""Database and application guarantees for live records."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, Table, event, inspect, select, update
from sqlalchemy.exc import IntegrityError

from apps.api import commands, models as m
from apps.api.db import make_engine, transaction
from apps.api.errors import integrity_problem, unique_violation
from apps.api.services import jobs
from apps.worker import main as worker
from scripts import manage
from .migration_support import add_historical_admin, historical_seed
from .test_accounts import invite, users_file, with_users_file
from .test_data_safety import session_limits_database  # noqa: F401


CATALOGUE_UNIQUENESS_REVISION = '0162_catalogue_uniqueness'


def job_row(seed, workspace, kind, **overrides):
    return {'department_id': seed['department_id'], 'requested_by': seed['identities']['coordinator'],
            'workspace_id': workspace, 'kind': kind, 'input_fingerprint': 'a' * 64,
            'input_snapshot': {}, **overrides}


def waiting_row(seed, **overrides):
    return {'department_id': seed['department_id'], 'created_by': seed['identities']['coordinator'],
            'name': 'Weekly duty limit', 'kind': 'catalogue', 'status': 'proposed', 'owner': 'Test',
            'source': 'Test', 'starts_on': date(2026, 1, 1), 'definition': {'rule': {'id': 'duties_per_week'}},
            **overrides}


def reserved_code_row(seed, **overrides):
    return {'organisation_id': seed['organisation_id'], 'display_name': 'Former staff (test)',
            'short_code': 'CODE01', 'active': False, **overrides}


@pytest.mark.parametrize('model, row, index_name', [
    (m.Person, reserved_code_row, 'uq_people_organisation_short_code'),
    (m.Policy, waiting_row, 'uq_catalogue_rule_waiting'),
])
@pytest.mark.parametrize('duplicate', [False, True])
def test_catalogue_uniqueness_preflight_preserves_retained_rows(session_limits_database, model, row, index_name, duplicate):
    url = session_limits_database
    config = manage.alembic_config(url)
    revision = CATALOGUE_UNIQUENESS_REVISION
    previous = ScriptDirectory.from_config(config).get_revision(revision).down_revision
    command.upgrade(config, previous)
    engine = make_engine(url)
    table = model.__table__
    read_rows = select(table).order_by(table.c.id)
    try:
        with engine.begin() as db:
            seed = historical_seed(db)  # reads the 0161 schema; current models may have later columns
            distinct = {'short_code': ''} if model is m.Person else {'status': 'retired'}
            db.execute(table.insert(), [row(seed), row(seed, **distinct)])
            if duplicate:
                db.execute(table.insert(), row(seed))
            retained = db.execute(read_rows).all()

        if duplicate:
            with pytest.raises(SystemExit, match=revision + '.*duplicate rows'):
                manage.check_migrations(url)
        else:
            assert manage.check_migrations(url)[0] == revision
            command.upgrade(config, revision)
        with engine.connect() as db:
            assert MigrationContext.configure(db).get_current_revision() == (previous if duplicate else revision)
            if db.dialect.name == 'postgresql':
                found = db.exec_driver_sql('SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()').scalars()
            else:
                found = db.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'index'").scalars()
            assert (index_name in set(found)) is not duplicate
            assert db.execute(read_rows).all() == retained
    finally:
        engine.dispose()


def test_catalogue_uniqueness_upgrade_allows_empty_codes_and_independent_rule_versions(session_limits_database):
    url = session_limits_database
    config = manage.alembic_config(url)
    revision = CATALOGUE_UNIQUENESS_REVISION
    command.upgrade(config, ScriptDirectory.from_config(config).get_revision(revision).down_revision)
    engine = make_engine(url)
    try:
        with engine.begin() as db:
            seed = historical_seed(db)
            other_department = m.uid()
            add_historical_admin(db, other_department, organisation_id=seed['organisation_id'])
        command.upgrade(config, revision)
        people, policies = m.Person.__table__, m.Policy.__table__
        empty_codes = [reserved_code_row(seed, id=m.uid(), short_code='') for _ in range(2)]
        versions = [waiting_row(seed), waiting_row(seed, department_id=other_department),
                    waiting_row(seed, status='retired'), waiting_row(seed, status='active')]
        with engine.begin() as db:
            db.execute(people.insert(), empty_codes)
            db.execute(policies.insert(), versions)
        with engine.connect() as db:
            assert db.scalars(select(people.c.short_code).where(
                people.c.id.in_([row['id'] for row in empty_codes]))).all() == ['', '']
            assert sorted(db.execute(select(policies.c.department_id, policies.c.status)).all()) == sorted(
                (row['department_id'], row['status']) for row in versions)
    finally:
        engine.dispose()


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('collision, refusal', [
    ('person', 'SHORT_CODE_TAKEN'),
    ('proposal', 'PROPOSAL_WAITING'),
    ('exact_tag', 'TAG_NAME_TAKEN'),
    ('account', 'USERNAME_TAKEN'),
    ('local_identity', 'USERNAME_TAKEN'),
])
def test_command_refuses_database_collision_after_application_check(h, tmp_path, collision, refusal):
    seed = h.seed
    username = 'duplicate.account'
    if collision == 'person':
        table, values = m.Person.__table__, reserved_code_row(seed)
        write = lambda: h.configure('people', {'display_name': 'Other staff (test)', 'short_code': 'CODE01'}, status=409)
    elif collision == 'proposal':
        table, values = m.Policy.__table__, waiting_row(seed)
        spec = {'catalogue_id': 'duties_per_week', 'lines': [{'id': m.uid(), 'numbers': {'max': {'value': 5}}}],
                'reason': 'Set weekly duty limit'}
        write = lambda: h.command('coordinator', 'rule.propose', spec, status=409)
    elif collision == 'exact_tag':
        spec = {'name': 'Test label', 'labels': ['people']}
        table, values = m.Tag.__table__, {**spec, 'department_id': seed['department_id']}
        write = lambda: h.configure('tags', spec, status=409)
    else:
        h = with_users_file(h, tmp_path)
        if collision == 'account':
            table, values = m.Account.__table__, {'username': username, 'identity_id': seed['identities']['staff'],
                                                'email': 'staff@example.test'}
        else:
            table, values = m.Identity.__table__, {'issuer': 'local-development', 'subject': username,
                                                 'display_name': 'Other staff (test)'}
        write = lambda: invite(h, username, status=409)

    # The API has passed its duplicate check when it attempts the insert. PostgreSQL admits a separate
    # committing writer. SQLite serializes writers, so inject the collision into the same transaction.
    engine = h.app.state.engine
    postgres = engine.dialect.name == 'postgresql'
    winner_id = m.uid()
    injected = False

    def insert_winner(connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal injected
        if injected or not statement.startswith(f'INSERT INTO {table.name} ('):
            return
        injected = True
        insert = table.insert().values(id=winner_id, **values)
        if postgres:
            with engine.begin() as writer:
                writer.execute(insert)
        else:
            connection.execute(insert)

    with engine.connect() as conn:
        before = set(conn.scalars(select(table.c.id)))
    event.listen(engine, 'before_cursor_execute', insert_winner)
    try:
        assert write()['error']['code'] == refusal
    finally:
        event.remove(engine, 'before_cursor_execute', insert_winner)
    assert injected
    with engine.connect() as conn:
        assert set(conn.scalars(select(table.c.id))) == (before | {winner_id} if postgres else before)
    if collision in {'account', 'local_identity'}:
        assert username not in users_file(h)


@pytest.mark.parametrize('duplicate', [None, 'calendar_feed', 'validation', 'generation'])
def test_seeded_upgrade_preflights_retained_rows(session_limits_database, duplicate):
    url = session_limits_database
    config = manage.alembic_config(url)
    command.upgrade(config, '0157_leave_balance_policy')
    engine = make_engine(url)
    try:
        with engine.begin() as db:
            seed = historical_seed(db)  # reads the 0157 schema; current models may have later columns
            owner = seed['identities']['coordinator']
            workspace_id = m.uid()
            workspaces = Table('workspaces', MetaData(), autoload_with=db)
            db.execute(workspaces.insert().values(
                id=workspace_id, department_id=seed['department_id'], name='Retained test rota',
                starts_on=date(2026, 1, 1), ends_on=date(2026, 1, 2), status='draft',
                created_by=owner, last_edited_by=owner, revision=1, content_revision=1, created_at=m.now()))
            if duplicate == 'calendar_feed':
                table = Table('calendar_feeds', MetaData(), autoload_with=db)
                values = [{'id': m.uid(), 'revision': 1, 'created_at': m.now(),
                           'department_id': seed['department_id'], 'identity_id': seed['identities']['staff'],
                           'person_id': seed['people'][0], 'token_hash': uuid4().hex} for _ in range(2)]
                index_name = 'uq_calendar_feeds_active'
            elif duplicate:
                table = m.Job.__table__
                snapshot = {'validation_request_key': 'retained-test-key'} if duplicate == 'validation' else {}
                values = [job_row(seed, workspace_id, duplicate, input_snapshot=snapshot) for _ in range(2)]
                index_name = f'uq_jobs_live_{duplicate}'
            if duplicate:
                db.execute(table.insert(), values)
                retained = db.execute(select(table).order_by(table.c.id)).all()
        if duplicate:
            with pytest.raises(SystemExit, match='0158_live_uniqueness.*duplicate rows') as refusal:
                manage.check_migrations(url)
            assert 'retained-test-key' not in str(refusal.value)
            with engine.connect() as db:
                assert MigrationContext.configure(db).get_current_revision() == '0157_leave_balance_policy'
                assert index_name not in {index['name'] for index in inspect(db).get_indexes(table.name)}
                assert db.execute(select(table).order_by(table.c.id)).all() == retained
            return
        assert manage.check_migrations(url)[0] == '0158_live_uniqueness'
        command.upgrade(config, 'head')
        with transaction(engine) as db:
            assert db.get(m.Department, seed['department_id']) is not None
            workspace = db.get(m.Workspace, workspace_id)
            assert workspace.name == 'Retained test rota' and workspace.context_draft_id is None
    finally:
        engine.dispose()


def live_index_collision(h, name):
    seed = h.seed
    if name == 'uq_calendar_feeds_active':
        table = m.CalendarFeed.__table__
        values = {'department_id': seed['department_id'], 'identity_id': seed['identities']['staff'],
                  'person_id': seed['people'][0], 'token_hash': uuid4().hex}
        second = {**values, 'token_hash': uuid4().hex}
    else:
        table = m.Job.__table__
        workspace = h.workspace()['id']
        kind = {'uq_jobs_live_validation': 'validation', 'uq_jobs_live_generation': 'generation'}[name]
        values = job_row(seed, workspace, kind)
        if kind == 'validation':
            values['input_snapshot'] = {'validation_request_key': 'raw-key'}
        second = values
    return table, values, second


@pytest.mark.parametrize('name,refusal', [
    ('uq_calendar_feeds_active', 'INTEGRITY_CONFLICT'),
    ('uq_jobs_live_validation', 'STALE_INPUTS'),
    ('uq_jobs_live_generation', 'JOB_ALREADY_RUNNING'),
])
def test_sqlite_maps_live_index_collisions(h, name, refusal):
    table, values, second = live_index_collision(h, name)
    with h.app.state.engine.begin() as db:
        db.execute(table.insert().values(**values))
        with pytest.raises(IntegrityError) as conflict:
            db.execute(table.insert().values(**second))
    assert (unique_violation(conflict.value), integrity_problem(conflict.value).code) == (name, refusal)


@pytest.mark.postgres
@pytest.mark.parametrize('name,refusal', [
    ('uq_calendar_feeds_active', 'INTEGRITY_CONFLICT'),
    ('uq_jobs_live_validation', None),
    ('uq_jobs_live_generation', 'JOB_ALREADY_RUNNING'),
])
def test_postgres_refuses_duplicate_raw_writes(pg, monkeypatch, name, refusal):
    engine = pg.app.state.engine
    table, values, second = live_index_collision(pg, name)

    # The second connection remains open across the first commit. Both bypass all API checks.
    with engine.connect() as first, engine.connect() as second_connection:
        first.execute(table.insert().values(**values))
        first.commit()
        with pytest.raises(IntegrityError) as conflict:
            second_connection.execute(table.insert().values(**second))
        assert unique_violation(conflict.value) == name
        second_connection.rollback()

    if refusal:
        def conflict_at_dispatch(*args, **kwargs):
            raise conflict.value

        monkeypatch.setattr(commands, 'dispatch', conflict_at_dispatch)
        result = pg.command('staff', 'calendar_feed.create', status=409)
        assert result['error']['code'] == refusal
        assert set(result['error']) == {'code', 'message'}
        assert 'path' not in result


@pytest.mark.postgres
@pytest.mark.parametrize('winner_statuses', [
    ('queued',), ('failed',), ('cancelled', 'queued'), ('failed', 'cancelled'),
], ids=['live-winner', 'fresh-insert', 'second-live-winner', 'bounded-conflict'])
def test_validation_conflict_recovers_live_work_or_refuses(pg, monkeypatch, winner_statuses):
    engine = pg.app.state.engine
    workspace_id = pg.workspace()['id']
    seed = pg.seed
    actor = SimpleNamespace(department_id=seed['department_id'], identity_id=seed['identities']['coordinator'])
    # Workspace creation queues its own check. Commit its cancellation before starting the race.
    with engine.begin() as db:
        db.execute(update(m.Job).where(m.Job.workspace_id == workspace_id, m.Job.kind == 'validation')
                   .values(status='cancelled'))
    winners = []

    def commit_winner(session, *_):
        contender = next((row for row in session.new if isinstance(row, m.Job)), None)
        if contender is None or len(winners) == len(winner_statuses):
            return
        winner = str(uuid4())
        key = contender.input_snapshot['validation_request_key']
        with engine.begin() as other:
            other.execute(m.Job.__table__.insert().values(**job_row(seed, workspace_id, 'validation',
                id=winner, input_snapshot={'validation_request_key': key})))
        winners.append(winner)

    def end_winner_after_collision(error):
        name = unique_violation(error)
        if name == 'uq_jobs_live_validation':
            status = winner_statuses[len(winners) - 1]
            if status != 'queued':
                with engine.begin() as other:
                    other.execute(update(m.Job).where(m.Job.id == winners[-1])
                                  .values(status=status, completed_at=m.now()))
        return name

    def queue_check():
        with transaction(engine, write=True) as db:
            workspace = db.get(m.Workspace, workspace_id)
            event.listen(db, 'before_flush', commit_winner)
            db.execute(m.Tag.__table__.insert().values(department_id=actor.department_id, name='Outer write'))
            job = jobs.queue_validation(db, actor, workspace, {'fingerprint': 'a' * 64, 'validation_basis': 'current'})
            assert job.status == 'queued'
            return job.id

    monkeypatch.setattr(jobs, 'unique_violation', end_winner_after_collision)
    refused = winner_statuses == ('failed', 'cancelled')
    if refused:
        with pytest.raises(IntegrityError) as conflict:
            queue_check()
        assert integrity_problem(conflict.value).code == 'STALE_INPUTS'
    else:
        queued = queue_check()
        if winner_statuses[-1] == 'queued':
            assert queued == winners[-1]
        else:
            assert queued not in winners
    assert len(winners) == len(winner_statuses)
    with transaction(engine) as db:
        assert (db.scalar(select(m.Tag.id).where(m.Tag.name == 'Outer write')) is None) == refused
        assert [db.get(m.Job, winner).status for winner in winners] == list(winner_statuses)
        assert db.scalars(select(m.Job.id).where(m.Job.workspace_id == workspace_id,
                                                m.Job.kind == 'validation', m.Job.status == 'queued')).all() == (
            [] if refused else [queued])


@pytest.mark.postgres
def test_live_heavy_slot_leaves_another_kind_queued(pg):
    engine = pg.app.state.engine
    workspace = pg.workspace()['id']
    pending = str(uuid4())
    with engine.begin() as db:
        db.execute(update(m.Job).where(m.Job.workspace_id == workspace, m.Job.kind == 'validation')
                   .values(status='cancelled'))
        db.execute(m.Job.__table__.insert().values(
            **job_row(pg.seed, workspace, 'catalogue_proof', status='running', started_at=m.now())))
        db.execute(m.Job.__table__.insert().values(**job_row(pg.seed, workspace, 'generation', id=pending)))
    assert worker.claim_pending(engine) is None
    with transaction(engine) as db:
        assert (db.get(m.Job, pending).status, db.get(m.Job, pending).attempts) == ('queued', 0)


@pytest.mark.postgres
def test_competing_interactive_claims_share_the_last_cpu_slot(pg):
    settings = replace(pg.settings, worker_interactive_slots=1, worker_long_solve_slots=1, worker_cpu_cap=2)
    engine = pg.app.state.engine.execution_options(rota_write_settings=settings)
    workspace = pg.workspace()['id']
    now = m.now()
    with engine.begin() as db:
        db.execute(update(m.Job).where(m.Job.workspace_id == workspace).values(status='cancelled'))
        db.execute(m.Job.__table__.insert(), [
            job_row(pg.seed, workspace, 'generation', status='running', started_at=now),
            job_row(pg.seed, workspace, 'fill_options', status='queued', started_at=None),
            job_row(pg.seed, workspace, 'feasibility', status='queued', started_at=None),
        ])
    contenders = Barrier(2)

    def claim(kinds):
        contenders.wait(timeout=30)
        return worker.claim_pending(engine, kinds=kinds)

    with ThreadPoolExecutor(max_workers=2) as workers:
        fill = workers.submit(claim, worker.INTERACTIVE_KINDS)
        check = workers.submit(claim, worker.CHECK_KINDS)
        winner, = [value for value in (fill.result(timeout=30), check.result(timeout=30)) if value]
    assert worker.claim_pending(engine) is None
    usage = pg.get('auditor', '/api/operations')['metrics']['worker_slots']
    assert (usage['department_interactive_in_use'], usage['department_long_solve_in_use']) == (1, 1)
    with transaction(engine, write=True) as db:
        running = set(db.scalars(select(m.Job.kind).where(m.Job.status == 'running')))
        assert running == {'generation', winner['kind']}
        db.get(m.Job, winner['id']).status = 'succeeded'
    assert worker.claim_pending(engine)['kind'] == ({'feasibility', 'fill_options'} - {winner['kind']}).pop()

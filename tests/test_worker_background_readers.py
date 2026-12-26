"""No background reader looks at an organisation's guarded rows before it names the organisation (background_readers.py)."""
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.main import create_app
from apps.api.services import published_changes
from apps.api.services.read_projection_warming import warm_all, warm_process
from apps.worker import main as worker, score_check
from apps.worker.orderly_stop import OrderlyStop
from packages.contracts.tenancy import JOB_PAYLOADS
from packages.domain import cp_sat
from packages.domain.solver_control import Cancelled
from packages.domain.time import aware
from . import test_catalogue_proof_jobs_rc12 as proof, test_generation_sequence as sequence, test_score_check_ai as reading
from .background_readers import READERS, guard_published_rotas, opens_the_database, watched
from .clock_support import freeze_clock
from .governance_support import transition
from .test_current_label_in_answers import start_job
from .test_postgres_roles import runtime  # noqa: F401 (the worker's own connection)
from .test_open_offer_continuation import change_published_by_a_person, give
from .test_staff_swaps import _build_source_pair


def test_every_background_reader_is_listed():
    unlisted = opens_the_database() - READERS.keys()
    assert not unlisted, f'List {sorted(unlisted)} in tests/background_readers.py with the case that runs it'


@pytest.fixture
def h(pg):
    """The owner's connection queues the work; the worker's own connection does it."""
    pg.settings = replace(pg.settings, generation_engine='cp_sat')
    pg.app = create_app(pg.settings, engine=pg.app.state.engine)
    pg.process_jobs = lambda: worker.process_one(pg.app.state.engine, settings=pg.settings, solver_workers=1)
    return pg


def queue(h, kind):
    if kind == 'catalogue_proof':
        h.shift(proof.fixture(h))
        proof.queue(h)
    elif kind == 'generation_sequence':
        sequence.begin(h, sequence.linked(h))
    elif kind == 'swap_audience':
        publication, first, _, _ = _build_source_pair(h)
        h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': first,
            'reason': 'Synthetic open offer', 'expires_at': (m.now() + timedelta(hours=6)).isoformat()})
    else:
        start_job(h, kind, *h.seed['people'][:2])


def states(h, kind):
    with transaction(h.app.state.engine) as db:
        return [tuple(row) for row in db.execute(select(m.Job.status, m.Job.error_code).where(m.Job.kind == kind))]


def work(h, engine):
    for _ in range(12):
        if not worker.process_one(engine, settings=h.settings, solver_workers=1):
            return
    pytest.fail('The worker still had work')


@pytest.mark.postgres
def test_a_run_names_its_organisation_first(h, runtime, monkeypatch):  # noqa: F811
    """A run that meets a conflict, its follow-up that shows a schedule with gaps, and one that breaks off."""
    engine = runtime.worker_engine

    def generate(draft, **options):
        h.command('coordinator', 'job.create', {'workspace_id': draft, 'kind': 'generation', **options},
                  revision=h.detail(draft)['workspace']['revision'])
    with watched(engine) as seen:
        queue(h, 'generation')
        work(h, engine)
        with transaction(h.app.state.engine) as db:
            draft = db.scalar(select(m.Job.workspace_id).where(m.Job.kind == 'generation'))
        generate(draft, diagnostic_proposal=True)
        work(h, engine)
        with monkeypatch.context() as broken:
            broken.setattr(cp_sat, 'generate', lambda *args, **kwargs: {'status': 'translation_error'})
            generate(draft)
            work(h, engine)
    seen.check('generation')
    with transaction(h.app.state.engine) as db:
        found = db.scalars(select(m.Job.result['status'].as_string()).where(m.Job.kind == 'generation')
                           .order_by(m.Job.created_at, m.Job.id)).all()
    assert found == ['requirements_conflict', 'candidate_with_gaps', 'translation_error']


@pytest.mark.postgres
@pytest.mark.parametrize('kind', sorted(JOB_PAYLOADS.keys() - {'generation'}))
def test_a_job_names_its_organisation_first(h, runtime, kind):  # noqa: F811
    """The kinds come from the list that scripts/check_tenancy.py holds complete; runs have the test above."""
    queue(h, kind)
    with watched(runtime.worker_engine) as seen:
        work(h, runtime.worker_engine)
    seen.check(kind)
    done = states(h, kind)
    assert done and all(state in ('succeeded', 'applied') for state, _ in done), done


@pytest.mark.postgres
def test_a_lost_run_names_its_organisation_first(h, runtime, monkeypatch):  # noqa: F811
    engine = runtime.worker_engine
    queue(h, 'generation')
    monkeypatch.setattr(worker, '_RECOVERY_RETRIES', {})
    monkeypatch.setattr(worker, '_LEASES_TO_END', {})
    claim = worker.claim_pending(engine)
    assert claim['kind'] == 'generation'
    recover = worker.recover_job
    with watched(engine) as seen:
        with monkeypatch.context() as broken:
            broken.setattr(worker, 'recover_job', lambda db, job: 1 / 0)
            worker.claim_pending(engine, recovering_worker=worker.WORKER_ID)  # a restart that cannot recover it
        assert worker.recover_job is recover and states(h, 'generation') == [('running', None)]
        worker._RECOVERY_RETRIES.clear()
        work(h, engine)
    seen.check('lost run')
    assert [state for state, _ in states(h, 'generation')] == ['succeeded']


@pytest.mark.postgres
def test_an_orderly_stop_names_its_organisation_first(h, runtime, monkeypatch):  # noqa: F811
    """A stop breaks off the search of a run and gives the run up; the next pass takes it at once and finishes it."""
    engine = runtime.worker_engine
    queue(h, 'generation')
    stop = OrderlyStop(lambda job_id, attempt, **given: worker.hand_over_job(engine, job_id, attempt, **given))

    def searching(*args, cancelled, **kwargs):
        stop.ask()
        assert cancelled()
        raise Cancelled()

    def run():
        with transaction(h.app.state.engine) as db:
            return tuple(db.execute(select(m.Job.status, m.Job.attempts, m.Job.worker_id, m.Job.error_code)
                                    .where(m.Job.kind == 'generation')).one())
    with watched(engine) as seen:
        with monkeypatch.context() as at:
            at.setattr(cp_sat, 'generate', searching)
            assert worker.process_one(engine, settings=h.settings, solver_workers=1, stop=stop)
        stop.wait()
        assert run() == ('running', 1, None, None)  # given up, without a failed try
        work(h, engine)
    seen.check('orderly stop')
    assert run() == ('succeeded', 2, worker.WORKER_ID, None)


@pytest.mark.postgres
def test_reading_a_file_names_its_organisation_first(h, runtime, monkeypatch):  # noqa: F811
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).score_check_enabled = True
    reading.queued_file(h)

    def extract(profile, prompt, files, schema, *, settings, audit, validate):
        audit({'attempt': 1, 'result': 'started', 'kind': 'extraction', 'model': 'synthetic-model'})
        raise score_check.provider.ProviderError('SCORE_PROVIDER_REFUSED')
    monkeypatch.setattr(score_check.provider, 'extract', extract)
    with watched(runtime.worker_engine) as seen:
        assert score_check.process_one(runtime.worker_engine, h.settings)
    seen.check('file reading')


@pytest.mark.postgres
def test_starting_up_names_an_organisation_first(h, runtime):  # noqa: F811
    h.publish(h.shift(h.workspace())['workspace'])
    with watched(runtime.worker_engine) as seen:
        warm_process(runtime.worker_engine)
        assert warm_all(runtime.worker_engine, settings=h.settings) == 1
    seen.check('start')


def agreed_give_away(h, monkeypatch):
    """The first person's duty for the second one, agreed and in review, and the duty of a third person."""
    day_before = m.now() - timedelta(days=1)  # an offer runs for a day and has to end before the duty begins
    freeze_clock(monkeypatch, lambda: day_before)
    publication, first, _, source = _build_source_pair(h, third=True)
    row = give(h, publication, first, recipient=h.seed['people'][1])
    row = transition(h, transition(h, row, 'accept', 'staff_two')['swap'], 'confirm')['swap']
    assert row['status'] == 'reviewing'
    duties = sorted(source['shifts'], key=lambda shift: shift['start'])
    return publication, row, duties


@pytest.mark.postgres
def test_an_agreed_swap_is_carried_on_and_watched_in_its_organisation(h, runtime, monkeypatch):  # noqa: F811
    """The worker's own login checks it, prepares its change again and reminds its approver."""
    engine = runtime.worker_engine
    publication, row, duties = agreed_give_away(h, monkeypatch)
    work(h, engine)
    change_published_by_a_person(h, publication, duties[2]['participants'][0]['id'], person_id=h.seed['people'][0])
    soon = aware(duties[0]['start']) - timedelta(hours=1)
    guard_published_rotas(h.app.state.engine)
    with watched(engine) as seen:
        work(h, engine)
        freeze_clock(monkeypatch, lambda: soon)
        worker._agreed_swaps_watched.pop(engine, None)
        assert worker.watch_agreed_swaps(engine) == 1
    seen.check('agreed swaps')
    with transaction(h.app.state.engine) as db:
        again = db.scalar(select(m.SwapRequest).where(m.SwapRequest.reopened_from_id == row['id']))
        assert again.status == 'reviewing' and db.get(m.Workspace, again.workspace_id).status == 'submitted'


@pytest.mark.postgres
def test_swaps_that_ended_earlier_are_told_in_their_organisation(h, runtime, monkeypatch):  # noqa: F811
    engine = runtime.worker_engine
    publication, _, duties = agreed_give_away(h, monkeypatch)
    with monkeypatch.context() as earlier:
        earlier.setattr(published_changes, 'continue_swaps', lambda *_args: None)
        change_published_by_a_person(h, publication, duties[2]['participants'][0]['id'], person_id=h.seed['people'][0])
    guard_published_rotas(h.app.state.engine)
    with watched(engine) as seen:
        worker._ended_earlier_due[engine] = 0
        assert worker.tell_swaps_ended_earlier(engine) == 2
    seen.check('swaps ended earlier')

"""A new live stream goes on from the last pulse a page got on the one it replaces, or names nothing (issue 4482)."""
import asyncio
import base64
from dataclasses import replace
import json
import multiprocessing
from datetime import date

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.requests import Request

from apps.api import live, models as m
from apps.api.db import transaction
from apps.api.main import create_app
from scripts.system_command import LEGACY_PREFIX
from tests.governance_support import identity
from tests.test_event_stream_keep_cursor import BOTH, LEAVE, _access_goes, _also_staff, _ends, _job, _parse_sse, _tell_department, _tell_job

DATA_KEY_ATTR = f'{LEGACY_PREFIX}_data_key'  # the settings field still has its old name


class Streams:
    """The live stream endpoint on one loop, as one API process serves it."""
    def __init__(self, h):
        self.h, self.open = h, []
        self.serve(h.app)

    def serve(self, app):
        self.endpoint = next(route.endpoint for route in app.routes if route.path == '/api/events')

    async def first(self, since=None, jobs=(), who='coordinator'):
        """A stream opened now: its first pulse, and a reader of the next events."""
        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        cookie = self.h.client(who).cookies['rota_session']
        request = Request({'type': 'http', 'path': '/api/events', 'headers': [(b'cookie', f'rota_session={cookie}'.encode())]}, receive)
        body = (await self.endpoint(request, once=False, workspace_id=None, job_id=list(jobs), since=since)).body_iterator
        self.open.append(body)
        assert await anext(body) == ': connected\n\n'

        async def following():
            return _parse_sse(await asyncio.wait_for(anext(body), 30))
        event, pulse = await following()
        assert event == 'pulse'
        return pulse, following


def on_streams(h, monkeypatch, scenario):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, 'sleep', lambda _delay: real_sleep(0))  # no 300 ms burst pause

    async def run():
        live.attach(asyncio.get_running_loop())
        streams = Streams(h)
        try:
            await scenario(streams)
        finally:
            for body in streams.open:
                await body.aclose()
            live.detach(asyncio.get_running_loop())

    asyncio.run(run())


async def told():
    """Everything announced so far is heard (live.changed hands it to the loop in two steps)."""
    for _ in range(4):
        await asyncio.wait_for(asyncio.to_thread(lambda: None), 5)


def followed(job):
    return {'scope': 'jobs', 'id': job}


@BOTH
def test_a_new_stream_names_what_changed_since_the_last_pulse(h, monkeypatch):
    """The check ends and a colleague writes while the page changes streams. A check that ended before the last pulse is
    named too, as the old stream did not follow it; one still going is not."""
    rota = h.workspace()
    early, job, going = _job(h, rota), _job(h, rota), _job(h, rota)

    async def scenario(streams):
        first, following = await streams.first()
        assert first['changes'] is None
        _ends(h, early)
        _tell_job(h, early)
        _tell_department(h, 'before')
        _, heard = await following()
        assert heard['changes'] == [{'scope': 'availability', 'id': 'before'}]
        _ends(h, job)
        _tell_job(h, job)
        _tell_department(h)
        await told()
        now, following = await streams.first(heard['cursor'], [early, job, going])
        assert now['changes'] == [LEAVE, followed(job), followed(early)]
        _tell_department(h, 'later')
        _, later = await following()
        assert later['changes'] == [{'scope': 'availability', 'id': 'later'}]
        same, _ = await streams.first(later['cursor'], [going])
        assert same['changes'] == []

    on_streams(h, monkeypatch, scenario)


def test_a_change_heard_while_the_first_pulse_is_read_is_named_in_it(h, monkeypatch):
    """Its counters are in that pulse already: unnamed, they would make the page read everything."""
    job, counted, reads = _job(h, h.workspace()), live.activity, []

    async def scenario(streams):
        since = (await streams.first())[0]['cursor']

        def count(db, department_id):
            reads.append(department_id)
            if len(reads) == 1:
                _tell_department(h)
            return counted(db, department_id)
        monkeypatch.setattr(live, 'activity', count)
        pulse, _ = await streams.first(since, [job])
        assert pulse['changes'] == [LEAVE] and len(reads) == 2
        await streams.first(None, [job])
        assert len(reads) == 3

    on_streams(h, monkeypatch, scenario)


@BOTH
@pytest.mark.parametrize('how', ['a role lost', 'a role gained', 'another person', 'another department', 'a restart', 'a listener reconnect',
                                 'a gap', 'a write nobody named', 'a lost connection', 'access changed', 'no job', 'nonsense', 'no cursor',
                                 'a made-up place', 'a future place', 'a place not encrypted', 'cut short', 'another secret'])
def test_without_proof_a_new_stream_names_nothing(h, monkeypatch, how):
    _also_staff(h)
    job = _job(h, h.workspace())

    async def scenario(streams):
        _, following = await streams.first()
        _tell_department(h, 'before')
        since, who, jobs = (await following())[1]['cursor'], 'coordinator', [job]
        if how == 'a role lost':
            _access_goes(h, 'role')
            jobs = []  # its check may no longer be followed at all
        elif how == 'a role gained':
            with transaction(h.app.state.engine, write=True) as db:
                db.add(m.RoleBinding(identity_id=h.seed['identities']['coordinator'], department_id=h.seed['department_id'],
                                     role='approver', starts_on=date(2020, 1, 1)))
        elif how == 'another person':
            identity(h, 'second', ['coordinator', 'staff'])
            who = 'second'
        elif how == 'another department':
            # The same person with the same roles there: only the department differs in what the cursor was given for.
            with transaction(h.app.state.engine, write=True) as db:
                here = db.get(m.Department, h.seed['department_id'])
                other = m.Department(organisation_id=here.organisation_id, name='Synthetic separate department')
                db.add(other)
                db.flush()
                for role in ('coordinator', 'staff'):
                    db.add(m.RoleBinding(identity_id=h.seed['identities']['coordinator'], department_id=other.id, role=role, starts_on=date(2020, 1, 1)))
                for session in db.scalars(select(m.Session).filter_by(identity_id=h.seed['identities']['coordinator'])):
                    session.department_id = other.id
            jobs = []
        elif how == 'a restart':
            live.attach(asyncio.get_running_loop())
        elif how == 'a listener reconnect':
            live.invalidate()
        elif how == 'a gap':
            for n in range(live._history_size + 1):
                live._bump(h.seed['department_id'], {**LEAVE, 'id': str(n)})
        elif how == 'a write nobody named':
            live._bump(h.seed['department_id'])
        elif how == 'a lost connection':
            live._hears(False)
        elif how == 'access changed':  # a role lost and given back: the roles are what they were
            live._bump(h.seed['department_id'], {'scope': 'access', 'id': None})
        elif how == 'a made-up place':
            made = bytearray(base64.urlsafe_b64decode(since))
            made[12 + len(live._process) + 1] ^= 1  # another digit in the place, were it only encrypted and not authenticated
            since = base64.urlsafe_b64encode(made).decode()
        elif how == 'a future place':
            here = live.position()
            process, number, commit = here.split('.')
            with monkeypatch.context() as ahead:
                ahead.setattr(live, 'position', lambda: f'{process}.{int(number) + 99}.{commit}')
                since = (await streams.first())[0]['cursor']
        elif how == 'a place not encrypted':
            since = live.position()
        elif how == 'cut short':
            since = since[:8]
        elif how == 'another secret':
            streams.serve(create_app(replace(h.settings, **{DATA_KEY_ATTR: '5a' * 32}), h.app.state.engine))
        elif how == 'no job':
            jobs = []
        elif how == 'nonsense':
            since = 'x' + since[::-1]
        elif how == 'no cursor':
            since = None
        pulse, _ = await streams.first(since, jobs, who)
        assert pulse['changes'] is None
        # It says no more than to a page that sends no position at all.
        plain, _ = await streams.first(None, jobs, who)
        same = lambda p: {k: v for k, v in p.items() if k not in ('as_of', 'cursor')}
        assert same(pulse) == same(plain)

    on_streams(h, monkeypatch, scenario)


def test_a_cursor_tells_neither_number_it_holds(h, monkeypatch):
    """The changes of every organisation and the commits of the whole database are counted in it: neither may be read, not
    from the value, not from its length and not from two values for the same place."""
    async def scenario(streams):
        given = []
        for number, commit in ((0, ''), (7, '9'), (7, '9'), (4182736455, '7310298465'), (2**64 - 1, str(2**64 - 1))):
            monkeypatch.setattr(live, '_sequence', number)
            monkeypatch.setattr(live, '_commit', commit)
            place = live.position()
            assert place.split('.')[1:] == [str(number), commit]
            cursor = (await streams.first())[0]['cursor']
            raw = base64.urlsafe_b64decode(cursor)
            assert live._process not in cursor and live._process.encode() not in raw
            if number > 7:
                for value in (number, int(commit)):
                    size = (value.bit_length() + 7) // 8
                    assert str(value) not in cursor and str(value).encode() not in raw
                    assert value.to_bytes(size, 'big') not in raw and value.to_bytes(size, 'little') not in raw
            given.append(cursor)
        assert len(set(given)) == len(given) and len({len(cursor) for cursor in given}) == 1
        # What two cursors have in common would tell how far apart they are: next to nothing is equal, even for one place.
        one, two = (base64.urlsafe_b64decode(cursor) for cursor in given[1:3])
        assert sum(a == b for a, b in zip(one, two)) < len(one) / 4

    on_streams(h, monkeypatch, scenario)


@pytest.mark.parametrize('secret', ['', '5a' * 32], ids=['no secret', 'a secret'])
def test_api_processes_with_one_secret_read_each_others_cursors(h, monkeypatch, secret):
    """The second process shares nothing with the first but the secret, the database and what PostgreSQL told both."""
    settings = replace(h.settings, **{DATA_KEY_ATTR: secret})
    here = h.seed['department_id']

    async def scenario(streams):
        streams.serve(create_app(settings, h.app.state.engine))
        await _process([_commit(7, 'a', here), _commit(8, 'b', here)])
        since, first = (await streams.first())[0]['cursor'], live._process
        streams.serve(create_app(settings, h.app.state.engine))
        await _process([_commit(7, 'a', here), _commit(8, 'b', here), _commit(9, 'c', here)])
        assert live._process != first
        pulse, _ = await streams.first(since)
        assert pulse['changes'] is None  # it also follows its rotas, of which the cursor says nothing
        pulse, _ = await streams.first(since, [job])
        assert [change['id'] for change in pulse['changes']] == ['b', 'c']

    job = _job(h, h.workspace())
    on_streams(h, monkeypatch, scenario)


def test_a_role_changed_while_the_stream_opens_names_nothing(h, monkeypatch):
    job, place = _job(h, h.workspace()), live.position

    async def scenario(streams):
        since = (await streams.first())[0]['cursor']

        def then_the_role(*_):
            monkeypatch.setattr(live, 'position', place)
            _also_staff(h)
            return place()
        monkeypatch.setattr(live, 'position', then_the_role)
        pulse, _ = await streams.first(since, [job])
        assert 'staff' in pulse['roles'] and pulse['changes'] is None
        again, _ = await streams.first(pulse['cursor'], [job])  # the cursor is for the roles of now
        assert again['changes'] == []

    on_streams(h, monkeypatch, scenario)


def test_each_page_of_a_person_goes_on_from_its_own_position(h, monkeypatch):
    job = _job(h, h.workspace())

    async def scenario(streams):
        (one, _), (two, following) = await streams.first(), await streams.first()
        _tell_department(h, 'both')
        _, heard = await following()
        _tell_department(h, 'later')
        await told()
        first, _ = await streams.first(one['cursor'], [job])
        second, _ = await streams.first(heard['cursor'], [job])
        assert [[c['id'] for c in pulse['changes']] for pulse in (first, second)] == [['both', 'later'], ['later']]

    on_streams(h, monkeypatch, scenario)


def test_losing_or_getting_a_role_is_announced_as_access():
    for kind in ('role.grant', 'role.revoke', 'role.restore'):
        assert 'access' in [change['scope'] for change in live.command_changes(kind, {}, {}, target_id='binding')]


def test_a_cursor_opens_no_job_the_reader_may_not_follow(h, monkeypatch):
    from apps.api.errors import Problem
    _also_staff(h)
    job = _job(h, h.workspace())

    async def scenario(streams):
        since = (await streams.first())[0]['cursor']
        _access_goes(h, 'role')
        with pytest.raises(Problem) as refused:
            await streams.first(since, [job])
        assert refused.value.status == 403

    on_streams(h, monkeypatch, scenario)


def _commit(number, record_id, topic='department'):
    return json.dumps({'department_id': topic, 'scope': 'availability', 'id': record_id, 'commit': str(number)})


async def _process(payloads):
    """An API process that has heard these notifications; None: its listener connected again."""
    live.attach(asyncio.get_running_loop())
    for payload in payloads:
        live.receive(payload) if payload else live.invalidate()
        await told()


def test_another_api_process_goes_on_from_the_last_commit_both_heard():
    """PostgreSQL gives each process the same commits in the same order. A commit's changes are named again as a whole:
    the page may have got the first of them only."""
    heard = [_commit(7, 'a'), _commit(8, 'b'), _commit(8, 'c'), _commit(9, 'd')]

    async def continued(there, here):
        try:
            await _process(there)
            place = live.position()
            await _process(here)
            changes = live.continued(('department',), place)
            return changes if changes is None else [c['id'] for c in changes]
        finally:
            live.detach(asyncio.get_running_loop())

    assert asyncio.run(continued(heard[:2], heard)) == ['b', 'c', 'd']
    assert asyncio.run(continued(heard, heard)) == ['d']
    assert asyncio.run(continued(heard[:1], [None, *heard])) == ['a', 'b', 'c', 'd']
    # Not proven: this process has not heard that commit yet, started after it, or lost its connection since.
    assert asyncio.run(continued(heard, heard[:3])) is None
    assert asyncio.run(continued(heard[:1], heard[1:])) is None
    assert asyncio.run(continued(heard[:2], [*heard[:2], None, *heard[2:]])) is None
    # A writer of the release before names no commit: what it wrote after the last known one is named again.
    assert asyncio.run(continued([heard[0], heard[1].replace(', "commit": "8"', '')], heard)) == ['a', 'b', 'c', 'd']


@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_a_notification_carries_its_commit_and_an_exact_repetition_goes_once(h):
    import psycopg
    from sqlalchemy.engine import make_url
    url = make_url(h.settings.database_url).set(drivername='postgresql').render_as_string(hide_password=False)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f'LISTEN {live.CHANNEL}')
        with transaction(h.app.state.engine, write=True) as db:
            for ident in ('a', 'b', 'a'):
                live.signal(db, h.seed['department_id'], scope='availability', id=ident)
            commit = db.scalar(text('SELECT pg_current_xact_id()::text'))
        notes = [json.loads(note.payload) for note in conn.notifies(timeout=5, stop_after=2)]
    assert notes == [{'department_id': h.seed['department_id'], 'scope': 'availability', 'id': ident, 'commit': commit} for ident in 'ab']


def _api_process(url, topic, pipe):
    """What one API process hears over its own connection; it answers `position`, or `continued` from another's."""
    async def serve():
        live.attach(asyncio.get_running_loop())
        live.listen(url)
        while live.sequence() == 0:  # until its connection is there (`invalidate`)
            await live.wait(topic, 0, 30)
        pipe.send('ready')
        while asked := await asyncio.to_thread(pipe.recv):
            pipe.send(live.position() if asked == 'position' else live.continued((topic,), asked))
        live.detach(asyncio.get_running_loop())
    asyncio.run(serve())


class Processes:
    """API processes beside each other, each with its own LISTEN connection."""
    def __init__(self, h):
        self.h, self.topic, self.open = h, h.seed['department_id'], []

    def start(self):
        here, there = multiprocessing.get_context('fork').Pipe()
        process = multiprocessing.get_context('fork').Process(target=_api_process, args=(self.h.settings.database_url, self.topic, there), daemon=True)
        process.start()
        self.open.append((process, here))
        assert here.poll(30) and here.recv() == 'ready'
        return here

    def close(self):
        for process, pipe in self.open:
            pipe.send(None)
            process.join(10)
            process.kill()

    def ask(self, pipe, what):
        """`position`, or the ids changed since one (None: not proven)."""
        pipe.send(what)
        assert pipe.poll(30)
        reply = pipe.recv()
        return reply if what == 'position' or reply is None else [c['id'] for c in reply]

    def until(self, pipe, place, idents):
        """A notification takes a moment."""
        for _ in range(3000):
            if (found := self.ask(pipe, place)) == idents:
                return
        raise AssertionError(found)

    def write(self, *idents, db=None):
        if db is None:
            with transaction(self.h.app.state.engine, write=True) as db:
                return self.write(*idents, db=db)
        for ident in idents:
            live.signal(db, self.topic, scope='availability', id=ident)


@pytest.fixture
def processes(h):
    made = Processes(h)
    yield made
    made.close()


ON_POSTGRES = pytest.mark.parametrize('h', ['postgresql'], indirect=True)


@ON_POSTGRES
def test_two_api_processes_name_the_same_changes(processes):
    p = processes
    first, second = p.start(), p.start()
    start = p.ask(first, 'position')
    assert p.ask(second, start) is None  # nothing heard by both yet
    p.write('a', 'b')
    p.until(first, start, ['a', 'b'])
    place = p.ask(first, 'position')
    p.write('c')
    p.write('d', 'e')
    p.until(first, place, ['c', 'd', 'e'])
    p.until(second, place, ['a', 'b', 'c', 'd', 'e'])  # the last commit both know, and all after it
    p.until(second, p.ask(first, 'position'), ['d', 'e'])


@ON_POSTGRES
def test_a_process_started_after_a_position_was_given_names_nothing(processes):
    p = processes
    first = p.start()
    start = p.ask(first, 'position')
    p.write('a')
    p.until(first, start, ['a'])
    place = p.ask(first, 'position')
    late = p.start()
    p.write('b')
    p.until(first, place, ['b'])
    p.until(late, p.ask(first, 'position'), ['b'])  # it has heard that one, and still not what `place` rests on
    assert p.ask(late, place) is None


@ON_POSTGRES
def test_a_process_whose_connection_was_lost_names_nothing_from_before(processes):
    p = processes
    pipe = p.start()
    start = p.ask(pipe, 'position')
    p.write('a')
    p.until(pipe, start, ['a'])
    place = p.ask(pipe, 'position')
    with transaction(p.h.app.state.engine, write=True) as db:
        lost = db.execute(text("""SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
            WHERE datname = current_database() AND query LIKE 'LISTEN %'""")).scalar()
    assert lost == 1
    p.write('missed')  # it connects again after a second
    p.until(pipe, place, None)
    deaf = p.ask(pipe, 'position')
    p.write('missed too')
    assert p.ask(pipe, deaf) is None
    for n in range(3000):  # until it hears again
        p.write(f'heard {n}')
        now = p.ask(pipe, 'position')
        p.write('last')
        if any(p.ask(pipe, now) for _ in range(20)):
            break
    assert p.ask(pipe, place) is None and p.ask(pipe, deaf) is None


@ON_POSTGRES
def test_a_commit_that_ends_last_is_named_last(processes):
    """Two transactions at once: the one that began first commits after the position was given. The number of a commit only
    says which one it is; its place is where PostgreSQL delivers it, for every process alike."""
    p = processes
    first, second = p.start(), p.start()
    start = p.ask(first, 'position')
    with Session(p.h.app.state.engine) as slow, Session(p.h.app.state.engine) as quick:
        p.write('slow', db=slow)
        p.write('quick', db=quick)
        began = [int(db.scalar(text('SELECT pg_current_xact_id()::text'))) for db in (slow, quick)]
        assert began[0] < began[1]
        quick.commit()
        p.until(first, start, ['quick'])
        place = p.ask(first, 'position')
        assert p.ask(first, place) == []
        slow.commit()
    p.until(first, place, ['slow'])
    p.until(second, place, ['quick', 'slow'])
    p.until(second, p.ask(first, 'position'), ['slow'])

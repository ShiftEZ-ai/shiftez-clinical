"""An issue resolution's reply, its same-key replay and its receipt read, sent alone (`issues.resolve`) or as a bulk
change over the issues collection (`bulk.apply`, whose child replies sit under both `items[].results[]` and
`rows[].results[]`): the replacement plan, the people it names and the findings it resolved reach only a current reader
with planning access, with or without seats or a merged patch. A stale one asks for a reread with only the rota's
revision, content revision and Undo and, for a bulk change, its counts and each row's outcome, naming a row's target only
when it is a rota or session the reader was just proved to read; a reader who can no longer see the rota gets only the
acknowledgement, and so does any reader of a reply whose detail names no rota, whatever its siblings' rotas say. A
staged change restores its rota bindings (an issue's key names its person) only while that rota is readable and current,
a binding without that proof fails closed, and a stage bound to no rota is unaffected. The stored receipt keeps its
stamp in one exact shape and no staged payload, and never changes; no reply, replay or receipt read shows the stamp;
each replay and receipt read on its own writes (or attempts), signals and notifies nothing, and reads rotas a bounded
number of times however many rows and drafts it covers.

Synthetic people and records only."""
from contextlib import contextmanager
from copy import deepcopy
import json
import re
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.engine import make_url

from apps.api import live, models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services import planning
from apps.api.services.issues import issue_key, stored_findings
from .test_bulk import REASON as BULK_REASON, preview as bulk_preview
from .test_bulk_nested_limits import limits
from .test_resolve_issues import _build_leave_rota, issues, preview
from .unit_seed import fast_shift, fast_workspace

POSTGRES = pytest.param('postgresql', marks=pytest.mark.postgres)
SENTINELS = ('Synthetic resolve sentinel one', 'Synthetic resolve sentinel two', 'Synthetic resolve sentinel three')
DETAIL = ('validation', 'health', 'issues', 'fix_list', 'fix_list_delta', 'seat_currency', 'plan')
UNDO_IDENTITY = ('id', 'revision', 'content_revision', 'undo_change_id')
# Literal allowlists, independent of the service's own constants: what a stale reply may keep.
REREAD = {'workspace_reread_required': True, 'delta': None, 'shifts': [], 'removed_shift_ids': []}
ACKNOWLEDGED = ('id', 'revision', 'content_revision', 'undo_change_id', 'can_undo')
STALE_WORKSPACE = ('id', 'revision', 'content_revision', 'undo_change_id', 'can_undo', 'undo_edit')
STALE_BULK = ('batch_id', 'count', 'item_kinds', 'counts', 'staged_count', 'message', 'items', 'rows', 'workspace',
              'workspace_reread_required', 'delta', 'shifts', 'removed_shift_ids')
STALE_ITEMS_ROW = ('index', 'target_id', 'result', 'undoable', 'reversible_count', 'irreversible_count', 'results')
STALE_ROWS_ROW = ('index', 'target_id', 'result', 'undoable', 'reversible_count', 'irreversible_count', 'results')
STALE_CHILD = ('workspace', 'workspace_reread_required', 'delta', 'shifts', 'removed_shift_ids')
LISTS = {'items': STALE_ITEMS_ROW, 'rows': STALE_ROWS_ROW}
# Every table a replay or a receipt read must leave as it was, by row identity and by every column's value.
EVIDENCE = (m.ChangeSet, m.AuditEvent, m.CommandReceipt, m.Outbox, m.Job)
WATCHED = frozenset(table.__tablename__ for table in (*EVIDENCE, m.Workspace, m.Shift, m.Assignment, m.BulkStaged))
WRITE = re.compile(r'^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+"?(\w+)"?', re.IGNORECASE)
# A whole transaction's end only: `ROLLBACK TO SAVEPOINT` undoes the savepoint's statements, never the outer ones.
ENDS = re.compile(r'^\s*(COMMIT|ROLLBACK|END)(?:\s+(?:WORK|TRANSACTION))?\s*;?\s*$', re.IGNORECASE)
SAVEPOINT = re.compile(r'^\s*SAVEPOINT\s+"?(\w+)"?', re.IGNORECASE)
ROLLBACK_TO = re.compile(r'^\s*ROLLBACK\s+(?:WORK\s+|TRANSACTION\s+)?TO\s+(?:SAVEPOINT\s+)?"?(\w+)"?', re.IGNORECASE)
RELEASE = re.compile(r'^\s*RELEASE\s+(?:SAVEPOINT\s+)?"?(\w+)"?', re.IGNORECASE)
SELECTED = re.compile(r'\b(?:FROM|JOIN)\s+"?(\w+)"?', re.IGNORECASE)
# The stored stamp's literal shape (`planning.seat_currency`), and a staged row's rota binding key (literal, independent
# of `bulk.WORKSPACE_SOURCE`).
CURRENCY = frozenset({'revisions', 'input_revision', 'availability_revision'})
SOURCE = '_bulk_workspace_source'
# Statements whose transaction the database itself refuses only at COMMIT, on SQLite and PostgreSQL alike: a temporary
# row whose deferred foreign key names no parent (checked at commit, never before).
DEFERRED_FAILURE = (
    'CREATE TEMP TABLE IF NOT EXISTS synthetic_deferred_parent (id INTEGER PRIMARY KEY)',
    'CREATE TEMP TABLE IF NOT EXISTS synthetic_deferred_child '
    '(parent INTEGER REFERENCES synthetic_deferred_parent (id) DEFERRABLE INITIALLY DEFERRED)',
    'INSERT INTO synthetic_deferred_child (parent) VALUES (1)')
# The title a retained batch's people row writes.
RETAINED_TITLE = 'Synthetic retained title'


def topic_of(change):
    """The topic a change is delivered on: a job change on the job's own topic (`job:<department>:<job>`), everything
    else on the topic it was signalled for. Literal, independent of `live.job_topic`."""
    topic = change.get('department_id')
    if (change.get('scope') == 'jobs' and change.get('id') and isinstance(topic, str)
            and not topic.startswith('job:')):
        return f"job:{topic}:{change['id']}"
    return topic


def signature(change):
    """A live change as a reader tells it apart: the topic it arrives on, its scope, record and job, and (only with
    its trusted writer) command key."""
    return (topic_of(change), change.get('scope'), change.get('id'), change.get('job_id'), change.get('command'),
            change.get('writer_id'))


def asked_signature(change):
    """What a signal asked to deliver, as a reader would tell it apart, from its arguments alone and independent of the
    producer's normalisation: its delivery topic, its scope, its record and job as text, and its command key only with
    a trusted (non-empty text) writer. A signal the producer drops (a scope outside the contract, a value it cannot
    send) is still asked for, so the inventory catches the drop."""
    command, writer = change.get('command'), change.get('writer_id')
    trusted = isinstance(command, str) and isinstance(writer, str) and bool(writer)
    return (topic_of(change), change.get('scope'), *(None if change.get(field) is None else str(change[field])
                                                     for field in ('id', 'job_id')),
            command if trusted else None, writer if trusted else None)


def multiset(changes):
    """Changes as a multiset of signatures, ordered by their JSON text so keyed and unkeyed (None) values compare
    safely."""
    return sorted((signature(change) for change in changes), key=json.dumps)


def notified_payloads(parameters):
    """The JSON payloads a `pg_notify` statement sent, from its bound parameters (named or positional)."""
    values = (parameters.values() if isinstance(parameters, dict) else
              parameters if isinstance(parameters, (list, tuple)) else ())
    found = []
    for value in values:
        if isinstance(value, str) and value.startswith('{'):
            try:
                payload = json.loads(value)
            except ValueError:
                continue
            if isinstance(payload, dict) and isinstance(payload.get('department_id'), str):
                found.append(value)
    return found


def normal(text):
    """A notification payload as its JSON value, independent of key order and spacing."""
    return json.dumps(json.loads(text), sort_keys=True)


class Watch:
    """What actually committed, from the statements and live signals each connection ran up to its commit: a
    rolled-back transaction counts for nothing and a rolled-back savepoint drops only its own statements, never the
    outer transaction's. Every write a read even attempts on the watched tables is kept too. Committed signals are
    proved delivered: on SQLite each reaches `live.changed` once, after its transaction committed; on PostgreSQL each
    committed `pg_notify` payload is delivered to a LISTEN established before the command, read up to a barrier of its
    own so every earlier notification has arrived (identical payload text in one transaction folds into one, as
    PostgreSQL documents for NOTIFY, and the committed signals fold the same way per transaction, compared as the exact
    payload the producer normalised and sent, its size fallback included, never as the arguments it was given). Every
    department topic counts: the department's own, its generation and its job topics, keyed or unkeyed. Nothing is
    promoted at the pre-commit connection event: what a connection's root transaction asked to commit is held for the
    session that began that transaction on it (`after_begin`) and promoted only when that same session reports
    `after_commit` (after the database accepted it). Another session's commit, a savepoint's release (whose
    `after_commit` finds nothing held) and a rolled-back or failed commit promote nothing: the owning session's root
    transaction end (`after_transaction_end`, reached after a commit the database refused too, where no connection
    rollback event fires) drops whatever it still held, and no window inherits a held commit. Connections are keyed by
    identity and pinned for the watch's lifetime (`alive`), and owners are compared as objects, so an id never stands
    for another connection or session. Separately from that actual folding, every committed signal a writer asked for
    (a topic and a scope given) is kept as asked (`asked_signature`), so a signal the producer dropped is caught by
    comparing the two inventories (`assert_inventory`). Direct `live.changed` calls are counted on both databases."""

    def __init__(self, h, monkeypatch, request):
        self.engine, self.department = h.app.state.engine, h.seed['department_id']
        self.writer = h.seed['identities']['coordinator']
        self.pending, self.marks, self.held, self.owners, self.alive = {}, {}, {}, {}, {}
        self.committed, self.attempted, self.signals, self.committed_signals = [], [], [], []
        self.asked_signals = []
        self.notifies, self.changed, self.clock, self.receipt_commit = [], [], 0, None
        self.succeeded, self.listener = {}, None
        for name, hook in (('after_cursor_execute', self.executed), ('commit', self.commit),
                           ('rollback', self.rollback)):
            event.listen(self.engine, name, hook)
            request.addfinalizer(lambda name=name, hook=hook: event.remove(self.engine, name, hook))
        with transaction(self.engine) as db:
            sessions = type(db)  # the application's own session class, as every transaction makes it
        for name, hook in (('after_begin', self.began), ('after_commit', self.accepted),
                           ('after_transaction_end', self.ended)):
            event.listen(sessions, name, hook)
            request.addfinalizer(lambda name=name, hook=hook: event.remove(sessions, name, hook))
        signal, changed = live.signal, live.changed

        def signalled(db, topic, **change):
            asked = {'department_id': topic, **change}
            self.signals.append(asked)
            info = getattr(db, 'info', None)
            queued = len(info.get('_live_changes', ())) if isinstance(info, dict) else 0
            conn = db.connection() if callable(getattr(db, 'connection', None)) else db
            key = self.pin(conn)
            sent = len(self.pending.get(key, ()))
            result = signal(db, topic, **change)
            # Exactly what the producer queued for delivery, as it normalised it (`live.signal`: its job topic, the
            # contract's fields and the 8000-byte fallback, or nothing at all): SQLite's queued change, PostgreSQL's
            # NOTIFY payload text, each with the text it folds by (none on SQLite).
            if self.listener is None:
                later = info.get('_live_changes', ()) if isinstance(info, dict) else ()
                produced = [(None, {'department_id': name, **value}) for name, value in later[queued:]
                            if value is not None]
            else:
                produced = [(text, json.loads(text)) for kind, text in self.pending.get(key, [])[sent:]
                            if kind == 'notify']
            # Bound to the signalling transaction: it commits, rolls back or leaves with a savepoint as its writes.
            # What was asked (a topic and a scope given, the contract's literal precondition) is kept on its own,
            # whatever the producer made of it.
            entries = self.pending.setdefault(key, [])
            if topic and change.get('scope') is not None:
                entries.append(('asked', asked))
            entries.extend(('signal', value) for value in produced)
            return result

        def delivered(topic, **change):
            self.clock += 1
            self.changed.append((self.clock, {'department_id': topic, **change}))
            return changed(topic, **change)
        monkeypatch.setattr(live, 'signal', signalled)
        monkeypatch.setattr(live, 'changed', delivered)
        self.listener = None
        if self.engine.dialect.name == 'postgresql':
            import psycopg
            conninfo = make_url(h.settings.database_url).set(drivername='postgresql').render_as_string(
                hide_password=False)
            self.listener = psycopg.connect(conninfo, autocommit=True)
            request.addfinalizer(self.listener.close)
            self.listener.execute(f'LISTEN {live.CHANNEL}')

    def related(self, topic):
        return isinstance(topic, str) and (topic == self.department or topic.startswith(
            (f'generation:{self.department}', f'job:{self.department}:')))

    def pin(self, conn):
        """`conn`'s key: its id, the object itself kept alive for the watch's lifetime so that id is never reused."""
        self.alive[id(conn)] = conn
        return id(conn)

    def executed(self, conn, cursor, statement, parameters, context, executemany):
        key = self.pin(conn)
        if found := ROLLBACK_TO.match(statement):
            marks = self.marks.get(key, [])
            for index in range(len(marks) - 1, -1, -1):
                if marks[index][0] == found.group(1):
                    del self.pending.setdefault(key, [])[marks[index][1]:]
                    del marks[index + 1:]
                    break
        elif found := RELEASE.match(statement):
            marks = self.marks.get(key, [])
            for index in range(len(marks) - 1, -1, -1):
                if marks[index][0] == found.group(1):
                    del marks[index:]
                    break
        elif found := SAVEPOINT.match(statement):
            self.marks.setdefault(key, []).append((found.group(1), len(self.pending.get(key, ()))))
        elif found := ENDS.match(statement):
            (self.rollback if found.group(1).upper() == 'ROLLBACK' else self.commit)(conn)
        elif (found := WRITE.match(statement)) and found.group(1) in WATCHED:
            write = (found.group(1), statement.split(None, 1)[0].upper())
            self.attempted.append(write)
            self.pending.setdefault(key, []).append(('write', write))
        elif 'pg_notify' in statement:
            self.pending.setdefault(key, []).extend(('notify', text) for text in notified_payloads(parameters))

    def began(self, session, transaction, connection):
        """A session began a transaction on `connection`: it, and only it (the same object), owns what that
        connection commits next. Anything the connection still held for another owner is dropped."""
        key = self.pin(connection)
        if self.owners.get(key) is not session:
            self.held.pop(key, None)
        self.owners[key] = session

    def commit(self, conn):
        """The pre-commit connection event of a root transaction (a savepoint's release is not one): what it asks the
        database to commit, held for its owning session. Nothing is promoted here."""
        key = self.pin(conn)
        self.clock += 1
        self.marks.pop(key, None)
        self.held[key] = (self.clock, self.pending.pop(key, []))

    def accepted(self, session):
        """The owning session's commit the database accepted: only its own connections' held transactions are
        promoted, each once. A savepoint's `after_commit` finds nothing held and promotes nothing."""
        self.clock += 1
        for key in [key for key, owner in self.owners.items() if owner is session and key in self.held]:
            asked, entries = self.held.pop(key)
            self.succeeded[asked] = self.clock
            self.promote(asked, entries)

    def ended(self, session, transaction):
        """A session's root transaction ended (committed, rolled back, or abandoned after the database refused its
        commit, when no connection rollback event fires): nothing it still held, marked or left pending is ever
        promoted, and its connections are no longer its own. A savepoint's end changes nothing here."""
        if transaction.parent is not None or transaction.nested:
            return
        for key in [key for key, owner in self.owners.items() if owner is session]:
            for kept in (self.pending, self.marks, self.held):
                kept.pop(key, None)
            del self.owners[key]

    def promote(self, asked, entries):
        sent, folded = [], []
        for kind, value in entries:
            if kind == 'write':
                self.committed.append(value)
                if value == (m.CommandReceipt.__tablename__, 'INSERT'):
                    self.receipt_commit = asked
            elif kind == 'signal':
                # PostgreSQL folds identical payload text within one transaction, compared as the producer's exact
                # text; SQLite delivers each queued change.
                text, change = value
                if text is None or text not in folded:
                    folded.append(text)
                    self.committed_signals.append(change)
            elif kind == 'asked':
                self.asked_signals.append(value)
            elif value not in sent:  # NOTIFY folds identical payload text within one transaction
                sent.append(value)
        self.notifies.extend(sent)

    def rollback(self, conn):
        """A root rollback: nothing pending or held on this connection is ever promoted."""
        key = self.pin(conn)
        self.marks.pop(key, None)
        self.pending.pop(key, None)
        self.held.pop(key, None)

    def delivered(self):
        """Every department topic's notification delivered before a fresh barrier, as sent (none on SQLite)."""
        if self.listener is None:
            return []
        barrier = json.dumps({'department_id': 'synthetic-barrier', 'barrier': str(uuid4())})
        self.listener.execute('SELECT pg_notify(%s, %s)', (live.CHANNEL, barrier))
        seen, notes = [], self.listener.notifies(timeout=30)
        try:
            for note in notes:
                if note.payload == barrier:
                    return seen
                payload = json.loads(note.payload)
                if self.related(payload.get('department_id')):
                    assert payload.pop('commit').isdecimal()  # PostgreSQL adds it to what was sent (live.NOTIFY)
                    seen.append(json.dumps(payload))
        finally:
            notes.close()
        raise AssertionError('The delivery barrier never arrived')

    def start(self):
        self.delivered()  # earlier commits' notifications belong to no window here
        for kept in (self.committed, self.attempted, self.signals, self.committed_signals, self.asked_signals,
                     self.notifies, self.changed):
            kept.clear()
        self.receipt_commit = None
        self.succeeded.clear()
        # No window inherits a commit asked before it (one the database refused, or one no session reported), nor
        # anything pending, marked or owned on a connection with no open transaction.
        self.held.clear()
        for key, conn in self.alive.items():
            if callable(getattr(conn, 'in_transaction', None)) and not conn.in_transaction():
                for kept in (self.pending, self.marks, self.owners):
                    kept.pop(key, None)

    def ours(self):
        return [change for change in self.signals if self.related(change['department_id'])]

    def called(self):
        """Every direct `live.changed` call on a department topic in this window, on either database (on PostgreSQL
        a callback that bypasses NOTIFY entirely)."""
        return [change for _, change in self.changed if self.related(change['department_id'])]

    def arrived(self, delivered):
        """What reached readers in this window: SQLite's `live.changed` calls, PostgreSQL's delivered payloads."""
        if self.listener is None:
            return self.called()
        return [json.loads(text) for text in delivered]

    def inventory(self):
        """The committed signals as asked (`asked_signature`, from their arguments) and as the producer actually
        queued them (`signature`, after its normalisation)."""
        return [asked_signature(change) for change in self.asked_signals], [
            signature(change) for change in self.committed_signals]

    def assert_inventory(self):
        """Every committed signal asked for was produced, and nothing else: exactly, with multiplicity, on SQLite
        (each queued change is delivered); as distinct signatures on PostgreSQL, whose actual folding of identical
        payload text is checked separately against what arrived."""
        asked, produced = self.inventory()
        if self.listener is None:
            assert sorted(asked, key=json.dumps) == sorted(produced, key=json.dumps), (asked, produced)
        else:
            assert set(asked) == set(produced), (asked, produced)

    @contextmanager
    def command(self, key, *tables):
        """The command's own commit, the positive control that this watch sees writes, signals and delivery: every
        committed signal arrives exactly once (multiplicity, topic, scope, record and job alike, keyed and unkeyed),
        after the commit that stored the receipt succeeded; the receipt is then durable under this key; and every
        change on the department's own topic carries this command's exact key and its writer, the coordinator."""
        self.start()
        yield
        delivered = self.delivered()
        assert set(tables) <= {table for table, _ in self.committed}, (tables, self.committed)
        assert self.receipt_commit is not None, 'The command stored its receipt'
        success = self.succeeded.get(self.receipt_commit)
        assert success is not None, 'The database accepted the commit that stored the receipt'
        with transaction(self.engine) as db:
            assert db.scalar(select(m.CommandReceipt.id).where(m.CommandReceipt.key == key)), 'The receipt is durable'
        assert [change for change in self.committed_signals if change['department_id'] == self.department], (
            self.signals)
        assert self.asked_signals, 'The command asked for its signals'
        self.assert_inventory()
        arrived = self.arrived(delivered)
        assert multiset(arrived) == multiset(self.committed_signals), (arrived, self.committed_signals)
        own = [change for change in arrived if change['department_id'] == self.department]
        assert own and all((change.get('command'), change.get('writer_id')) == (key, self.writer) for change in own), (
            own)
        if self.listener is None:
            assert self.changed and all(clock > success for clock, _ in self.changed), (success, self.changed)
        else:
            # The actual payloads: what each committed transaction sent (folded within it), normalised, is exactly
            # what arrived, with multiplicity (topic, scope, record, job, command and writer already matched above).
            sent = [text for text in self.notifies if self.related(json.loads(text)['department_id'])]
            assert sorted(map(normal, delivered)) == sorted(map(normal, sent)), (delivered, sent)

    @contextmanager
    def window(self, *, allowed=(), quiet=True):
        """One read: nothing committed to, or even attempted on, the watched tables beyond `allowed` and, when
        `quiet`, no signal, direct `live.changed` call (PostgreSQL's included) or NOTIFY on any department topic;
        otherwise none naming a rota."""
        self.start()
        yield
        arrived, called = self.arrived(self.delivered()), self.called()
        assert not [entry for entry in self.committed if entry[0] not in allowed], self.committed
        assert not [entry for entry in self.attempted if entry[0] not in allowed], self.attempted
        if quiet:
            assert not self.ours() and not arrived and not called, (self.ours(), arrived, called)
        else:
            assert not [change for change in (*self.ours(), *arrived, *called)
                        if change.get('scope') == 'workspace'], (self.ours(), arrived, called)


def rename(h):
    with transaction(h.app.state.engine, write=True) as db:
        for person, name in zip(h.seed['people'], SENTINELS):
            db.get(m.Person, person).display_name = name


def resolution(h, action):
    """The seed people renamed to unique sentinels, then the leave rota (one person on leave on two sessions) and
    the resolve command for its two leave issues. Replace seats the sentinels; unassign and remove leave no seat."""
    rename(h)
    w = _build_leave_rota(h)  # built live after the renaming, never a cached scenario
    keys = [issue_key(f) for f in issues(h, w, 'UNAVAILABLE')]
    assert len(keys) == 2
    plan_hash = preview(h, w, keys)['plan_hash'] if action == 'replace' else None
    return w, keys, {'kind': 'issues.resolve', 'target_id': None, 'expected_revision': w['revision'], 'payload': {
        'workspace_id': w['id'], 'action': action, 'keys': keys, 'reason': 'Synthetic resolution',
        **({'plan_hash': plan_hash} if plan_hash else {})}}


def bulk_resolution(h, action):
    """The sentinels and the leave rota with an advisory weekly maximum, and one bulk change over the issues
    collection resolving one issue: a leave issue removed (`remove`), or an advisory issue accepted (`accept`: no
    seats and no merged patch). Its sibling leave issue is not selected and stays open. Returns the rota, the
    selected issue's key and bulk row id, the sibling's key, every finding's key and code, and the command."""
    rename(h)
    h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, severity='advisory')
    w = _build_leave_rota(h)
    found = issues(h, w)
    leave = [issue_key(f) for f in found if f['code'] == 'UNAVAILABLE']
    chosen = [issue_key(f) for f in found if (f['severity'] != 'error' if action == 'accept' else f['code'] == 'UNAVAILABLE')]
    assert len(leave) == 2 and chosen
    key = chosen[0]
    sibling = next(value for value in leave if value != key)
    row_id = str(uuid5(NAMESPACE_URL, w['id'] + key))  # the issues collection's row id (`bulk_selection`)
    body = {'changes': [{'item_kind': 'issues.resolve', 'payload': {'action': action}}], 'reason': BULK_REASON,
            'items': [{'target_id': row_id, 'expected_revision': w['revision']}]}
    limits(h, 2)
    checked = bulk_preview(h, 'coordinator', body)
    assert checked['counts']['ready'] == 1, checked
    private = (row_id, *{issue_key(f) for f in found}, *{f['code'] for f in found})
    return w, key, row_id, sibling, private, {'kind': 'bulk.apply', 'payload': body,
                                              'expected_fingerprint': checked['fingerprint']}


def replies(h, watch, client, key, command, workspace_id, *, tables=EVIDENCE, allowed=(), quiet=True, seen=None):
    """The same-key replay and then the receipt read, each in a window of its own: nothing committed, attempted or
    signalled (`Watch.window`), every persisted row and field as before that read, and never the stored stamp on the
    wire. As (status, body, text), the receipt read's body being its committed envelope's result. With `seen`
    (`observe`), each read's own restore decisions and pre-projection results are kept in `seen['reads']`."""
    found = []
    for read in ('replay', 'receipt'):
        before = durable(h, workspace_id, tables)
        marks = {name: len(seen[name]) for name in ('decisions', 'restored')} if seen is not None else {}
        with watch.window(allowed=allowed, quiet=quiet):
            response = (client.post('/api/commands', headers={'idempotency-key': key}, json=command)
                        if read == 'replay' else client.get(f'/api/commands/{key}'))
        if seen is not None:
            seen['reads'].append({name: seen[name][mark:] for name, mark in marks.items()})
        assert durable(h, workspace_id, tables) == before, read
        assert 'seat_currency' not in response.text, read
        body = response.json() if response.status_code == 200 else None
        if body is not None and read == 'receipt':
            assert set(body) == {'status', 'result'} and body['status'] == 'committed', set(body)
            body = body['result']
        found.append((response.status_code, body, response.text))
    return found


def stored(h, key):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(m.CommandReceipt.result).where(m.CommandReceipt.key == key))


def content(db, table, *where):
    """Every row of `table` (optionally filtered) by id, as each column's stored value."""
    columns = [attribute.key for attribute in table.__mapper__.column_attrs]
    return {str(row.id): json.dumps({column: getattr(row, column) for column in columns}, sort_keys=True, default=str)
            for row in db.scalars(select(table).where(*where))}


def durable(h, workspace_id, tables=EVIDENCE):
    """Every evidence row's identity and stored content by table; the rota's row as stored, every one of its sessions
    and seats as stored, its revisions, accepted issues and open findings; the organisation's input and availability
    revisions; and every staged change as stored."""
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, workspace_id)
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        sessions = select(m.Shift.id).where(m.Shift.workspace_id == workspace_id)
        return {'rows': {table.__tablename__: frozenset(db.scalars(select(table.id))) for table in tables},
                'content': {table.__tablename__: content(db, table) for table in tables},
                'workspace': content(db, m.Workspace, m.Workspace.id == workspace_id),
                'shifts': content(db, m.Shift, m.Shift.workspace_id == workspace_id),
                'assignments': content(db, m.Assignment, m.Assignment.shift_id.in_(sessions)),
                'state': (workspace.revision, workspace.content_revision,
                          tuple(sorted(row['key'] for row in workspace.accepted_issues or ())),
                          tuple(sorted(stored_findings(workspace))),
                          organisation.input_revision, organisation.availability_revision),
                'staged': content(db, m.BulkStaged)}


# Where each organisation input revision sits in `durable(...)['state']`.
STATE_INDEX = {'input_revision': 4, 'availability_revision': 5}


def advanced(h, settled, workspace_id, moved, tables=EVIDENCE):
    """The intentional input advance and nothing else: everything durable is as `settled` but the one organisation
    revision `moved`, exactly one higher. Returns the new baseline for the reads that follow."""
    after = durable(h, workspace_id, tables)
    state = list(settled['state'])
    state[STATE_INDEX[moved]] += 1
    assert after == {**settled, 'state': tuple(state)}, 'Only the intended input revision moved'
    return after


def holds(part, value):
    """Whether `value` sits anywhere in `part`, as the whole or as any nested value."""
    if part == value:
        return True
    if isinstance(part, dict):
        return any(holds(nested, value) for nested in part.values())
    if isinstance(part, list):
        return any(holds(nested, value) for nested in part)
    return False


def kept_stamp(h, key, revisions, inputs, persisted=()):
    """The stored receipt's stamp in exactly its shape and value (`revisions`: every server-proved rota at its exact
    post-write revision; both organisation input revisions after the write), and no staged or review payload, nor any
    rota binding, anywhere in it: every stage and review row (an unbound review included) kept with exactly an empty
    payload, and no persisted envelope (`persisted`), its items or any non-empty item payload copied anywhere."""
    kept = stored(h, key)
    assert isinstance(kept.get('seat_currency'), dict), 'The receipt is stamped'
    assert set(kept['seat_currency']) == CURRENCY, set(kept['seat_currency'])
    assert kept['seat_currency'] == {'revisions': revisions, **inputs}, kept['seat_currency']
    assert not bindings(kept) and SOURCE not in json.dumps(kept), 'No staged payload copy in the receipt'
    for row in [kept.get('staged'), *(kept.get('reviews') or ())]:
        if row is not None:
            assert isinstance(row, dict) and 'payload' in row and row['payload'] == {}, 'No payload copy in the receipt'
    for envelope in persisted:
        copies = [envelope, envelope['items'], *(item['payload'] for item in envelope['items'] if item.get('payload'))]
        assert not any(holds(kept, copy) for copy in copies), 'No persisted payload copied into the receipt'
    return kept


def currency(h):
    """The organisation's scheduling and availability input revisions, as a stamp records them."""
    with transaction(h.app.state.engine) as db:
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        return {'input_revision': organisation.input_revision,
                'availability_revision': organisation.availability_revision}


def stage_payload(h, staged_id):
    """A staged change's payload exactly as persisted."""
    with transaction(h.app.state.engine) as db:
        return deepcopy(db.get(m.BulkStaged, staged_id).payload)


def bindings(part):
    """Every rota binding (`SOURCE`) anywhere in a staged payload, in order."""
    if isinstance(part, dict):
        return [*([part[SOURCE]] if SOURCE in part else []), *(found for value in part.values()
                                                               for found in bindings(value))]
    if isinstance(part, list):
        return [found for value in part for found in bindings(value)]
    return []


def stage_decisions(monkeypatch):
    """Each stage restore's input and decision, as the replay or receipt read made it: the payload the currency check
    was given (`planning.staged_drafts_current`, looked up at call time) and whether the stage may restore it. The
    restored result between that decision and the reply's final projection is `observe`'s."""
    seen, original = [], planning.staged_drafts_current

    def decide(db, actor, payload):
        decided = original(db, actor, payload)
        seen.append((deepcopy(payload), decided))
        return decided
    monkeypatch.setattr(planning, 'staged_drafts_current', decide)
    return seen


def observe(monkeypatch, *, decide=None):
    """Each read's stage restores and its result before projection, at the two boundaries the replay and receipt read
    already cross (`planning.staged_drafts_current`, then `planning.seat_projections`, both looked up at call time):
    every restore's input payload and decision, and the restored result handed to the projection, stamp included.
    `decide` replaces the restore decision (a refused restore), still recorded as made."""
    seen = {'decisions': [], 'restored': [], 'reads': []}
    restore, projection = planning.staged_drafts_current, planning.seat_projections

    def decided(db, actor, payload):
        verdict = decide(db, actor, payload) if decide is not None else restore(db, actor, payload)
        seen['decisions'].append((deepcopy(payload), verdict))
        return verdict

    def projected(db, actor, result):
        seen['restored'].append(deepcopy(result))
        return projection(db, actor, result)
    monkeypatch.setattr(planning, 'staged_drafts_current', decided)
    monkeypatch.setattr(planning, 'seat_projections', projected)
    return seen


@contextmanager
def selects(h):
    """SELECT statements by each table they read, counted once per statement."""
    counts = {}

    def count(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(('SELECT', 'WITH')):
            for table in set(SELECTED.findall(statement)):
                counts[table] = counts.get(table, 0) + 1
    event.listen(h.app.state.engine, 'before_cursor_execute', count)
    try:
        yield counts
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', count)


def added(before, after, table):
    return after['rows'][table.__tablename__] - before['rows'][table.__tablename__]


def committed(h, before, after, key, kind, workspace_id, reply_workspace):
    """The command is durable before any replay, and each piece names the others: the rota moved on to the revision
    the reply names; one change set (its Undo) by the coordinator on that rota; one receipt under this key for this
    command, coordinator and department; and the coordinator's own audit in that department. A draft edit's live
    signal is a notification, never an outbox row (`live.signal`), so the outbox and job identities read here, after
    the commit and before any replay, are the ones every read must leave as they are."""
    coordinator, department = h.seed['identities']['coordinator'], h.seed['department_id']
    assert after['state'][0] > before['state'][0]
    assert after['state'][0] == reply_workspace['revision'], 'The reply names the durable revision'
    assert added(before, after, m.ChangeSet) == {reply_workspace['undo_change_id']}
    with transaction(h.app.state.engine) as db:
        change = db.get(m.ChangeSet, reply_workspace['undo_change_id'])
        assert (change.workspace_id, change.actor_id) == (workspace_id, coordinator)
        receipts = [(row.key, row.actor_id, row.department_id, row.command_kind) for row in (
            db.get(m.CommandReceipt, ident) for ident in added(before, after, m.CommandReceipt))]
        audits = [(row.actor_id, row.department_id) for row in (
            db.get(m.AuditEvent, ident) for ident in added(before, after, m.AuditEvent))]
    assert receipts == [(key, coordinator, department, kind)]
    assert audits and set(audits) == {(coordinator, department)}, audits


def assert_private_free(h, text, private):
    for value in (*h.seed['people'], *SENTINELS, *private):
        assert value not in text, value
    assert 'seat_currency' not in text and '"plan"' not in text


def withdraw_rota(h, workspace_id):
    """The coordinator keeps their role (and so their receipts), but the rota becomes another person's private
    sandbox: they may no longer read it."""
    with transaction(h.app.state.engine, write=True) as db:
        access = m.WorkspaceAccessVersion(workspace_id=workspace_id, visibility='private', purpose='sandbox',
                                          actor_id=h.seed['identities']['coordinator'], reason='Synthetic withdrawn rota')
        db.add(access)
        db.flush()
        workspace = db.get(m.Workspace, workspace_id)
        workspace.access_version_id, workspace.created_by = access.id, h.seed['identities']['approver']


def move_inputs(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def move_availability(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1


def revision(h, workspace_id):
    with transaction(h.app.state.engine) as db:
        return db.get(m.Workspace, workspace_id).revision


def revoke_planning(h):
    """The coordinator keeps their login but only as staff: no role the command or its receipt needs."""
    coordinator = h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:
        for binding in db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == coordinator)):
            db.add(m.RoleBinding(identity_id=coordinator, department_id=binding.department_id, role='staff',
                                 starts_on=binding.starts_on))
            binding.revoked = True


def audits(h):
    with transaction(h.app.state.engine) as db:
        return {row.id: (row.actor_id, row.department_id, row.action, row.target_id, row.reason,
                         json.dumps(row.detail, sort_keys=True, default=str))
                for row in db.scalars(select(m.AuditEvent))}


def refused(h, watch, client, key, command, workspace_id, private):
    """The same-key replay and the receipt read after the role is gone, each in a window of its own: 403 naming no
    plan, person, finding or stamp. The replay records exactly one refusal audit (`command_refusals.record_refusal`):
    under its deterministic id (department, coordinator, key, command kind and error code), the coordinator's in this
    department, `command.refused` with its fixed reason and payload-free detail, naming none of the command's private
    values; the receipt read records no audit at all. Each read is silent on every channel (no signal, `live.changed`
    call or NOTIFY on any department topic) and attempts no write beyond that one audit insert, committed once. Every
    other evidence row and field is as before each read."""
    quiet = tuple(table for table in EVIDENCE if table is not m.AuditEvent)
    coordinator, department = h.seed['identities']['coordinator'], h.seed['department_id']
    kind = command['kind']
    for read in ('replay', 'receipt'):
        before, audited = durable(h, workspace_id, quiet), audits(h)
        with watch.window(allowed=(m.AuditEvent.__tablename__,) if read == 'replay' else ()):
            response = (client.post('/api/commands', headers={'idempotency-key': key}, json=command)
                        if read == 'replay' else client.get(f'/api/commands/{key}'))
        refusal = [(m.AuditEvent.__tablename__, 'INSERT')] if read == 'replay' else []
        assert watch.attempted == refusal and watch.committed == refusal, (read, watch.attempted, watch.committed)
        assert response.status_code == 403, (read, response.text)
        assert_private_free(h, response.text, private)
        assert durable(h, workspace_id, quiet) == before, read
        after = audits(h)
        assert {ident: after[ident] for ident in audited} == audited, 'Earlier audits are unchanged'
        if read == 'receipt':
            assert after == audited, 'A refused receipt read records no audit'
            continue
        code = response.json()['error']['code']
        ident = str(uuid5(NAMESPACE_URL, f'{department}:{coordinator}:{key}:{kind}:{code}'))
        target = command.get('target_id') or command['payload'].get('workspace_id')
        detail = {'error_code': code, 'command_kind': kind, 'status': 403, 'target_id': target,
                  'target_kind': kind.split('.', 1)[0], 'roles': []}
        assert set(after) - set(audited) == {ident}, (read, set(after) - set(audited))
        assert after[ident] == (coordinator, department, 'command.refused', target, 'Command refused',
                                json.dumps(detail, sort_keys=True, default=str)), after[ident]
        for value in (*SENTINELS, *private):
            assert value not in json.dumps(after[ident]), (read, value)


def mixed_resolution(h):
    """The sentinels and the leave rota, and one bulk change over its two leave issues of which only the first is
    applied (`only`): it removes that leave session's seat and advances the rota, while the second stays staged,
    bound to the same rota at the revision before the batch. Returns the rota, both issue keys, both row ids (each
    derived from its key, and so from the person) and the command."""
    rename(h)
    w = _build_leave_rota(h)
    keys = [issue_key(f) for f in issues(h, w, 'UNAVAILABLE')]
    assert len(keys) == 2
    row_ids = [str(uuid5(NAMESPACE_URL, w['id'] + key)) for key in keys]
    limits(h, 4)
    body = {'changes': [{'item_kind': 'issues.resolve', 'payload': {'action': 'remove'}}], 'reason': BULK_REASON,
            'items': [{'target_id': row, 'expected_revision': w['revision']} for row in row_ids], 'only': [0]}
    return w, keys, row_ids, {'kind': 'bulk.apply', 'payload': body}


# What an unproved row (its target not a rota or session just proved for this reader) keeps in a stale reread: exactly
# its position and outcome, no target, children, Undo flag, counts or anything derived from them.
UNPROVED_ROW = frozenset({'index', 'result'})


def assert_stale_rows(rows, source, targets, alias):
    """One alias (`items` or `rows`) of a stale reread, on its own: as many rows as `source`, in its order, each with
    exactly its own index value and outcome; an unproved row (`targets[i]` None) exactly `{index, result}` with those
    values; a proved row its own target, only literal fields each equal to its source's, and exactly as many children
    as its source, each only its reread and its source child's own Undo identity values."""
    assert len(rows) == len(source), alias
    for position, row in enumerate(rows):
        expected = source[position]
        assert (row.get('index'), row.get('result')) == (expected['index'], expected['result']), (alias, position)
        if targets[position] is None:
            assert row == {'index': expected['index'], 'result': expected['result']}, (alias, position, row)
            continue
        assert set(row) <= set(LISTS[alias]) and row['target_id'] == targets[position] == expected['target_id'], (
            alias, position, row)
        for field in set(row) - {'results'}:
            assert row[field] == expected[field], (alias, position, field)
        children = expected.get('results') or []
        assert len(row.get('results') or []) == len(children), (alias, position)
        for reply, child in zip(row.get('results') or [], children):
            assert set(reply) <= set(STALE_CHILD) and {k: reply[k] for k in REREAD} == REREAD, (alias, set(reply))
            assert set(reply.get('workspace', {})) <= set(STALE_WORKSPACE), alias
            assert reply.get('workspace', {}) == {k: v for k, v in (child.get('workspace') or {}).items()
                                                  if k in reply.get('workspace', {})}, (alias, position)
            assert {k: reply.get('workspace', {}).get(k) for k in UNDO_IDENTITY} == {
                k: (child.get('workspace') or {}).get(k) for k in UNDO_IDENTITY}, (alias, position, 'Undo identity')


def assert_stale_bulk(body, fresh, private, h, targets):
    """A stale bulk reply on the wire: literal allowlists for the reply, and for `items` and `rows` each on its own
    (`assert_stale_rows`): a row's target only when listed in `targets` (by row position), every other row exactly
    its index and outcome."""
    assert body['workspace_reread_required'] is True
    assert (body['delta'], body['shifts'], body['removed_shift_ids']) == (None, [], [])
    assert set(body) <= set(STALE_BULK), set(body)
    assert not set(DETAIL) & body.keys()
    for rows in LISTS:
        assert_stale_rows(body[rows], fresh[rows], targets, rows)
    assert_private_free(h, json.dumps(body), private)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('action', ['replace', 'unassign', 'remove'])
def test_a_stale_resolution_replay_and_receipt_keep_no_plan_people_or_findings(h, action, monkeypatch, request):
    """Current: the reply, its replay and its receipt read carry the plan and the issues, seats or not. Once the
    inputs move: the replay and the receipt read ask for a reread with only the revision, content revision and Undo,
    and name no person, sentinel name or resolved finding. The stored receipt keeps its plan and its stamp in exactly
    one shape and never changes; no reply, replay or receipt read shows the stamp. The input advance is the only
    durable change between the phases, and each read changes nothing."""
    w, keys, command = resolution(h, action)
    client, key = h.client('coordinator'), str(uuid4())
    watch = Watch(h, monkeypatch, request)
    before = durable(h, w['id'])
    with watch.command(key, m.CommandReceipt.__tablename__, m.ChangeSet.__tablename__, m.AuditEvent.__tablename__):
        fresh = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
    assert fresh.status_code == 200, fresh.text
    assert 'seat_currency' not in fresh.text, 'The fresh reply never shows the stamp'
    fresh = fresh.json()
    committed(h, before, durable(h, w['id']), key, command['kind'], w['id'], fresh['workspace'])
    assert 'workspace_reread_required' not in fresh and set(keys) <= set(fresh['issues']['removed'])
    if action == 'replace':
        assert fresh['plan'] and {row['replacement_name'] for row in fresh['plan']} <= set(SENTINELS[1:])
        assert any(row['participants'] for row in fresh['shifts'])
    else:  # no seat in the reply: its plan and issues still pass the same checks
        assert fresh['plan'] is None and not any(row.get('participants') for row in fresh['shifts'])
    kept = kept_stamp(h, key, {w['id']: fresh['workspace']['revision']}, currency(h))
    assert 'plan' in kept
    settled = durable(h, w['id'])
    for status, body, text in replies(h, watch, client, key, command, w['id']):  # current and authorised: the same
        assert status == 200, text
        assert 'workspace_reread_required' not in body
        assert (body['plan'], body['issues']) == (fresh['plan'], fresh['issues'])
    assert durable(h, w['id']) == settled, 'The current reads changed nothing'

    move_inputs(h)
    settled = advanced(h, settled, w['id'], 'input_revision')
    for status, body, text in replies(h, watch, client, key, command, w['id']):
        assert status == 200, text
        assert body['workspace_reread_required'] is True
        assert (body['delta'], body['shifts'], body['removed_shift_ids']) == (None, [], [])
        assert not set(DETAIL) & body.keys()
        assert set(body['workspace']) <= set(STALE_WORKSPACE)
        assert {k: body['workspace'].get(k) for k in UNDO_IDENTITY} == {k: fresh['workspace'].get(k) for k in UNDO_IDENTITY}
        assert body['workspace']['undo_change_id']
        assert_private_free(h, json.dumps(body), keys)
    assert stored(h, key) == kept, 'The stored receipt is unchanged'
    assert durable(h, w['id']) == settled, 'No write, receipt, audit, outbox event or job from a replay or receipt read'


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('action', ['remove', 'accept'])
def test_a_stale_bulk_resolution_replay_and_receipt_keep_no_plan_people_or_findings_in_any_row(
        h, action, monkeypatch, request):
    """The same through `bulk.apply`: each child reply carries the plan and the issues under `items[].results[]` and
    `rows[].results[]` (accept: no seats and no merged patch, so no top-level rota), the reply is stamped for the
    child's rota and a current coordinator keeps it all, the issue row's target included. Once the inputs move, each
    list on its own keeps only every row's outcome and each child's Undo identity, the bulk change its counts, and
    nothing names a person or finding: not even the issue row's target, whose id derives from its issue key. The
    sibling issue was never touched."""
    w, chosen, row_id, sibling, private, command = bulk_resolution(h, action)
    client, key = h.client('coordinator'), str(uuid4())
    watch = Watch(h, monkeypatch, request)
    before = durable(h, w['id'])
    with watch.command(key, m.CommandReceipt.__tablename__, m.ChangeSet.__tablename__, m.AuditEvent.__tablename__):
        fresh = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
    assert fresh.status_code == 200, fresh.text
    assert 'seat_currency' not in fresh.text, 'The fresh reply never shows the stamp'
    fresh = fresh.json()
    assert 'workspace_reread_required' not in fresh
    if action == 'accept':
        assert fresh['delta'] is None and 'workspace' not in fresh
    children = {}
    for rows in ('items', 'rows'):  # each list on the wire, on its own
        assert [row['target_id'] for row in fresh[rows]] == [row_id], rows
        (child,) = fresh[rows][0]['results']
        assert child['plan'] is None and 'issues' in child, rows
        assert not any(row.get('participants') for row in child['shifts']), rows
        assert sibling not in json.dumps(child['issues']), rows
        children[rows] = child
    child = children['items']
    assert child['workspace']['id'] == w['id']
    after = durable(h, w['id'])
    committed(h, before, after, key, command['kind'], w['id'], child['workspace'])
    accepted, open_findings = after['state'][2], after['state'][3]
    assert (chosen in accepted) if action == 'accept' else (chosen not in open_findings)
    assert sibling in open_findings and sibling not in accepted, 'The unselected sibling issue is untouched'
    kept = kept_stamp(h, key, {w['id']: after['state'][0]}, currency(h))
    settled = durable(h, w['id'])
    for status, body, text in replies(h, watch, client, key, command, w['id']):  # current: every child as it was
        assert status == 200, text
        assert 'workspace_reread_required' not in body
        for rows in ('items', 'rows'):
            assert [row['target_id'] for row in body[rows]] == [row_id], rows
            (reply,) = body[rows][0]['results']
            assert (reply['plan'], reply['issues']) == (children[rows]['plan'], children[rows]['issues']), rows
    assert durable(h, w['id']) == settled, 'The current reads changed nothing'

    move_inputs(h)
    settled = advanced(h, settled, w['id'], 'input_revision')
    for status, body, text in replies(h, watch, client, key, command, w['id']):
        assert status == 200, text
        assert body['counts'] == fresh['counts'] and body['batch_id'] == fresh['batch_id']
        # Ruling: the issue row's target derives from its issue key, so the row is unproved: exactly its index and
        # outcome in each list, no child or Undo identity under it; only a merged top-level rota keeps its Undo.
        assert_stale_bulk(body, fresh, private, h, [None])
        if 'workspace' in fresh:
            assert {k: body['workspace'].get(k) for k in UNDO_IDENTITY} == {
                k: fresh['workspace'].get(k) for k in UNDO_IDENTITY}
        else:
            assert 'workspace' not in body, set(body)
    assert stored(h, key) == kept, 'The stored receipt is unchanged'
    assert durable(h, w['id']) == settled, 'No write, receipt, audit, outbox event or job from a replay or receipt read'


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('dialect', ['issues.resolve', 'bulk.apply'])
def test_a_resolution_replay_for_a_reader_who_cannot_see_the_rota_is_exactly_the_acknowledgement(
        h, dialect, monkeypatch, request):
    """The coordinator keeps their role and receipts, but the rota is now someone else's private sandbox: a same-key
    replay and a receipt read each succeed with exactly the committed acknowledgement (the rota's id, revisions and
    Undo identity and the reread marker), never a plan, row, person or finding, and nothing changes."""
    if dialect == 'issues.resolve':
        w, private, command = resolution(h, 'replace')
    else:
        w, _, _, _, private, command = bulk_resolution(h, 'remove')
    client, key = h.client('coordinator'), str(uuid4())
    watch = Watch(h, monkeypatch, request)
    before = durable(h, w['id'])
    with watch.command(key, m.CommandReceipt.__tablename__, m.ChangeSet.__tablename__):
        fresh = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
    assert fresh.status_code == 200, fresh.text
    fresh = fresh.json()
    assert 'workspace_reread_required' not in fresh
    child = fresh if dialect == 'issues.resolve' else fresh['items'][0]['results'][0]
    committed(h, before, durable(h, w['id']), key, command['kind'], w['id'], child['workspace'])
    workspace = fresh.get('workspace') or {}
    acknowledgement = {'workspace': {k: workspace[k] for k in ACKNOWLEDGED if k in workspace}, **REREAD}
    withdraw_rota(h, w['id'])
    kept, settled = stored(h, key), durable(h, w['id'])
    for status, body, text in replies(h, watch, client, key, command, w['id']):
        assert status == 200, text
        assert body == acknowledgement
        assert_private_free(h, text, private)
    assert stored(h, key) == kept, 'The stored receipt is unchanged'
    assert durable(h, w['id']) == settled, 'No write, receipt, audit, outbox event or job from a replay or receipt read'


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('action', ['replace', 'unassign'])
def test_a_resolution_replay_after_losing_the_planning_role_is_refused(h, action, monkeypatch, request):
    """A separate control: the coordinator loses the role the command needs (keeping their login), so the same-key
    replay and the receipt read are each refused outright, naming no plan, person or finding. The replay audits its
    refusal exactly once, as the coordinator and never as the command; nothing else is written, attempted, queued or
    announced on any channel, and the stored receipt stays as it was."""
    w, keys, command = resolution(h, action)
    client, key = h.client('coordinator'), str(uuid4())
    assert client.post('/api/commands', headers={'idempotency-key': key}, json=command).status_code == 200
    watch = Watch(h, monkeypatch, request)
    quiet = tuple(table for table in EVIDENCE if table is not m.AuditEvent)
    kept, settled = stored(h, key), durable(h, w['id'], quiet)
    revoke_planning(h)
    refused(h, watch, client, key, command, w['id'], keys)
    assert stored(h, key) == kept
    assert durable(h, w['id'], quiet) == settled


def synthetic_coordinator(h):
    return Actor(identity_id=h.seed['identities']['coordinator'], department_id=h.seed['department_id'],
                 organisation_id=h.seed['organisation_id'], display_name='Synthetic coordinator',
                 roles=frozenset({'coordinator'}), person_id=None, session_id='synthetic')


def rota_with_session(h, name, person):
    w = fast_workspace(h, name)
    w = fast_shift(h, w, people=[person])['workspace']
    with transaction(h.app.state.engine) as db:
        (session,) = db.scalars(select(m.Shift.id).where(m.Shift.workspace_id == w['id']))
    return w, session


def resolved_child(workspace, person, name):
    """A child reply resolving one person's issue with a replacement plan (no seats), on `workspace` or on none."""
    reply = {'plan': [{'person_id': person, 'replacement_name': name}], 'issues': {'removed': [f'UNAVAILABLE:{person}']},
             'shifts': [], 'removed_shift_ids': [], 'delta': None}
    if workspace is not None:
        reply['workspace'] = {'id': workspace['id'], 'revision': workspace['revision'],
                              'content_revision': workspace.get('content_revision'),
                              'undo_change_id': str(uuid4()), 'can_undo': True}
    return reply


def bulk_reply(rows, stamp=None):
    """A bulk reply with (target, child replies) per row, under `items` and `rows` alike, with person-naming records,
    commands and Undo beside them."""
    built = [{'index': index, 'target_id': target, 'result': 'applied', 'undoable': True, 'reversible_count': 1,
              'irreversible_count': 0, 'before': {'display_name': SENTINELS[0]}, 'results': children}
             for index, (target, children) in enumerate(rows)]
    return {'batch_id': str(uuid4()), 'count': len(built), 'item_kinds': ['issues.resolve'],
            'counts': {'applied': len(built)}, 'staged_count': 0, 'message': 'Synthetic bulk change',
            'items': built, 'rows': deepcopy(built), 'warnings': [{'person_id': rows[0][0]}],
            'undo': {'payload': {'items': [{'target_id': target} for target, _ in rows]}},
            **({'seat_currency': stamp} if stamp is not None else {})}


def stamp_for(h, actor, *workspaces):
    with transaction(h.app.state.engine) as db:
        return planning.seat_currency(db, actor, [db.get(m.Workspace, w['id']) for w in workspaces])


def project(h, actor, result):
    with transaction(h.app.state.engine) as db:
        return planning.seat_projections(db, actor, deepcopy(result))


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_a_stale_mixed_bulk_reread_names_only_proved_rota_and_session_targets(h, monkeypatch):
    """One bulk reply mixing a person row, an issue row (its id derived from the issue key), a session and the rota
    the reader can read, a foreign rota's session and the foreign rota, and a missing record, each list under its own
    distinct sentinels. Current and authorised, the reader gets the proved detail and the readable targets back as
    they were, but never a foreign or missing record's target. Stale, each list keeps a target only for the proved
    rota and its session; every other row is exactly its index and outcome. Both rotas are proved in one query for
    all rows, never one read per rota."""
    rename(h)
    actor, people = synthetic_coordinator(h), h.seed['people']
    w, session = rota_with_session(h, 'Synthetic proved rota', people[0])
    w2, _ = rota_with_session(h, 'Synthetic second proved rota', people[1])
    foreign, foreign_session = rota_with_session(h, 'Synthetic foreign rota', people[2])
    withdraw_rota(h, foreign['id'])
    issue_row, missing = str(uuid5(NAMESPACE_URL, w['id'] + f'UNAVAILABLE:{people[1]}')), str(uuid4())
    w, w2 = ({**rota, 'revision': revision(h, rota['id'])} for rota in (w, w2))
    rows = [(people[1], [resolved_child(w, people[1], SENTINELS[1])]),
            (issue_row, [resolved_child(w2, people[2], SENTINELS[2])]),
            (session, []), (w['id'], []), (foreign_session, []), (foreign['id'], []), (missing, [])]
    current = bulk_reply(rows, stamp_for(h, actor, w, w2))
    assert planning.seat_workspaces(current) == sorted([w['id'], w2['id']])

    def refuse(*args, **kwargs):
        raise AssertionError('A rota is proved one row at a time')
    monkeypatch.setattr(planning, 'scoped', refuse)
    reads = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if re.search(r'\bFROM\s+"?workspaces"?\s', statement) and statement.lstrip().upper().startswith('SELECT'):
            reads.append(statement)
    event.listen(h.app.state.engine, 'before_cursor_execute', count)
    try:
        shown = project(h, actor, current)
        assert len(reads) == 1, reads
        move_inputs(h)
        reads.clear()
        stale = project(h, actor, current)
        assert len(reads) == 1, reads
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', count)
    current_detail(shown, current, {session, w['id']})
    for rows_key in ('items', 'rows'):  # the readable rows exactly as they were, each alias on its own
        assert [shown[rows_key][index] for index in (2, 3)] == [current[rows_key][index] for index in (2, 3)], rows_key
    for value in (foreign_session, foreign['id'], missing):
        assert value not in json.dumps(shown), ('A current reply echoes no foreign or missing record', value)
    assert_stale_bulk(stale, current, (issue_row, foreign_session, foreign['id'], missing), h,
                      [None, None, session, w['id'], None, None, None])


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('order', ['unproved_first', 'unproved_last'])
@pytest.mark.parametrize('stamp', ['legacy_sibling_stamp', 'unstamped'])
def test_a_bulk_reply_with_detail_on_no_rota_beside_a_valid_sibling_fails_closed(h, order, stamp):
    """A child reply with a plan but no rota, beside a sibling on a rota the reader can read now. The bus stamps
    nothing for it; a receipt stamped for the sibling's rota alone (as before this check) or unstamped is read, in
    either order, as exactly the acknowledgement: no plan, person, finding, target or count."""
    rename(h)
    actor, people = synthetic_coordinator(h), h.seed['people']
    w, _ = rota_with_session(h, 'Synthetic sibling rota', people[0])
    w = {**w, 'revision': revision(h, w['id'])}
    unproved = (people[2], [resolved_child(None, people[2], SENTINELS[2])])
    valid = (people[1], [resolved_child(w, people[1], SENTINELS[1])])
    rows = [unproved, valid] if order == 'unproved_first' else [valid, unproved]
    result = bulk_reply(rows, stamp_for(h, actor, w) if stamp == 'legacy_sibling_stamp' else None)
    assert planning.has_seats(result) and planning.seat_workspaces(result) is None, 'The bus stamps nothing'
    body = project(h, actor, result)
    assert body == {'workspace': {}, **REREAD}
    assert_private_free(h, json.dumps(body), ())


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('where', ['foreign', 'missing'])
def test_a_bulk_reply_with_a_child_on_a_foreign_or_missing_rota_is_exactly_the_acknowledgement(h, where):
    """A child on a rota the reader cannot see, or on none that exists, beside one they can: the reader gets only the
    acknowledgement, stamped or not."""
    rename(h)
    actor, people = synthetic_coordinator(h), h.seed['people']
    w, _ = rota_with_session(h, 'Synthetic readable rota', people[0])
    w = {**w, 'revision': revision(h, w['id'])}
    if where == 'foreign':
        other, _ = rota_with_session(h, 'Synthetic foreign rota', people[1])
        withdraw_rota(h, other['id'])
    else:
        other = {'id': str(uuid4()), 'revision': 1}
    rows = [(people[1], [resolved_child(w, people[1], SENTINELS[1])]),
            (people[2], [resolved_child(other, people[2], SENTINELS[2])])]
    for result in (bulk_reply(rows, stamp_for(h, actor, w)), bulk_reply(rows)):
        body = project(h, actor, result)
        assert body == {'workspace': {}, **REREAD}
        assert_private_free(h, json.dumps(body), (other['id'],))


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('stamp', ['unstamped', 'legacy_shape'])
def test_a_legacy_stamp_on_a_proved_bulk_reply_rereads_without_detail(h, stamp):
    """A receipt from before the stamp, or with a stamp of another shape, for a child on a rota the reader can read:
    a reread, never the plan, and no unproved target."""
    rename(h)
    actor, people = synthetic_coordinator(h), h.seed['people']
    w, _ = rota_with_session(h, 'Synthetic legacy rota', people[0])
    w = {**w, 'revision': revision(h, w['id'])}
    legacy = None if stamp == 'unstamped' else {'revisions': {w['id']: w['revision']}}
    result = bulk_reply([(people[1], [resolved_child(w, people[1], SENTINELS[1])])], legacy)
    assert_stale_bulk(project(h, actor, result), result, (), h, [None])


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('change', ['revision', 'access'])
def test_a_staged_replay_restores_a_second_drafts_bindings_only_while_current_and_readable(
        h, change, monkeypatch, request):
    """A change staged over one issue on a second draft binds that rota, its revision and the issue's key (which names
    its person); the draft's other active issue is never selected or named. Current and permitted, the stage's replay
    and receipt read restore the payload as kept. Once only the second draft changes (its revision moves, or it
    becomes another person's private sandbox) each, in a silent window of its own, keeps the stage's identity and
    status with an empty payload, naming no issue, row, person or sentinel. The first draft is untouched."""
    rename(h)
    first = fast_workspace(h, 'Synthetic first draft')
    second = _build_leave_rota(h)
    keys = [issue_key(f) for f in issues(h, second, 'UNAVAILABLE')]
    assert len(keys) == 2
    chosen, sibling = keys
    row_id = str(uuid5(NAMESPACE_URL, second['id'] + chosen))
    limits(h, 2)
    body = {'changes': [{'item_kind': 'issues.resolve', 'payload': {'action': 'remove'}}], 'reason': BULK_REASON,
            'items': [{'target_id': row_id, 'expected_revision': second['revision']}]}
    command = {'kind': 'bulk.stage', 'payload': {'payload': body}}
    client, key = h.client('coordinator'), str(uuid4())
    watch = Watch(h, monkeypatch, request)
    with watch.command(key, m.CommandReceipt.__tablename__, m.BulkStaged.__tablename__):
        fresh = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
    assert fresh.status_code == 200, fresh.text
    staged = fresh.json()['staged']
    assert chosen in json.dumps(staged['payload']) and second['id'] in json.dumps(staged['payload'])
    assert sibling not in fresh.text, 'The unselected active issue is never bound'
    kept = stored(h, key)
    for status, reply, text in replies(h, watch, client, key, command, second['id']):
        assert status == 200, text
        assert reply['staged']['payload'] == staged['payload'], 'Current and permitted: the stage as kept'

    first_revision = revision(h, first['id'])
    if change == 'revision':
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, second['id']).revision += 1
    else:
        withdraw_rota(h, second['id'])
    assert revision(h, first['id']) == first_revision, 'Only the second draft changed'
    settled = durable(h, second['id'])
    for status, reply, text in replies(h, watch, client, key, command, second['id']):
        assert status == 200, text
        assert reply['staged']['payload'] == {}
        assert {k: reply['staged'][k] for k in ('id', 'status')} == {k: staged[k] for k in ('id', 'status')}
        for value in (chosen, sibling, row_id, *h.seed['people'], *SENTINELS):
            assert value not in text, value
    assert stored(h, key) == kept, 'The stored receipt is unchanged'
    assert durable(h, second['id']) == settled, 'No write from a replay or receipt read'


def staged_issue_items(h, w, count):
    """A real stage (`bulk.stage`) of the first `count` open leave issues on rota `w`, resolved and bound by the
    server: its persisted envelope as a whole, whose items inherit their one action from its top-level `changes`, each
    item bound to `w` at its current revision under its own issue's key, its target the issues collection row the
    server resolved for that key. Returns (envelope, keys)."""
    current = revision(h, w['id'])
    keys = [issue_key(f) for f in issues(h, {**w, 'revision': current}, 'UNAVAILABLE')][:count]
    assert len(keys) == count, keys
    limits(h, max(2, count))
    body = {'changes': [{'item_kind': 'issues.resolve', 'payload': {'action': 'remove'}}], 'reason': BULK_REASON,
            'items': [{'target_id': str(uuid5(NAMESPACE_URL, w['id'] + key)), 'expected_revision': current}
                      for key in keys]}
    response = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())},
                                            json={'kind': 'bulk.stage', 'payload': {'payload': body}})
    assert response.status_code == 200, response.text
    envelope = stage_payload(h, response.json()['staged']['id'])
    items = envelope['items']
    assert [item['target_id'] for item in items] == [item['target_id'] for item in body['items']]
    assert [change.get('item_kind') for change in envelope['changes']] == ['issues.resolve'], envelope['changes']
    assert all(not item.get('changes') and not item.get('item_kind') for item in items), 'Each row inherits its action'
    assert [(marker.get('workspace_id'), marker.get('revision'), marker.get('issue_key'))
            for marker in bindings(items)] == [(w['id'], current, key) for key in keys], 'Bound by the server'
    assert revision(h, w['id']) == current, 'Staging never moves the rota'
    return envelope, keys


def staged_case(h, case):
    """A stage the coordinator may read now and whose rota (if any) is current: bound to no rota (`unbound`, a people
    change, then every input, availability and an unrelated rota move on), a session on a rota at a revision of its
    own (`session_revision`), the same with no expected revision sent (`omitted_revision`) or one sent as an explicit
    null (`null_revision`, present but empty, distinct from omitted), or the staged remainder of an applied bulk change
    on the rota that batch itself advanced (`same_batch_advance`, a flat `bulk.apply` whose rows sit in
    `payload.items`; every other case is a wrapped `bulk.stage`, its rows in `payload.payload.items`). The people
    change is genuine: its writer may apply it now (a ready preview). Returns the command, a rota to watch, the tables
    its commit writes and the drift to apply before reading it again."""
    if case == 'same_batch_advance':
        w, _, _, command = mixed_resolution(h)
        return command, w['id'], (m.CommandReceipt, m.ChangeSet, m.BulkStaged), None
    rename(h)
    if case == 'unbound':
        w = fast_workspace(h, 'Synthetic unrelated draft')
        person = next(row for row in h.get('coordinator', '/api/catalogues')['people']
                      if row['id'] == h.seed['people'][0])
        body = {'item_kind': 'catalogue.update', 'common': {'catalogue': 'people'}, 'reason': BULK_REASON,
                'items': [{'target_id': person['id'], 'expected_revision': person['revision'],
                           'changes': [{'field': 'title', 'value': 'Synthetic staged title'}]}]}
        assert bulk_preview(h, 'coordinator', body)['counts']['ready'] == 1, 'Its writer may apply it now'

        def drift():
            move_inputs(h)
            move_availability(h)
            with transaction(h.app.state.engine, write=True) as db:
                db.get(m.Workspace, w['id']).revision += 1
        return {'kind': 'bulk.stage', 'payload': {'payload': body}}, w['id'], (m.CommandReceipt, m.BulkStaged), drift
    w = fast_workspace(h, 'Synthetic session draft')
    first = fast_shift(h, w)
    fast_shift(h, first['workspace'], '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    session = first['shifts'][0]
    assert session['revision'] != revision(h, w['id']), 'The session and its rota are at distinct revisions'
    item = {'target_id': session['id'],
            **({'expected_revision': session['revision']} if case == 'session_revision' else
               {'expected_revision': None} if case == 'null_revision' else {})}
    body = {'item_kind': 'shift.update', 'items': [item], 'reason': BULK_REASON,
            'changes': [{'field': 'location_id', 'value': h.seed['locations'][1]}]}
    return {'kind': 'bulk.stage', 'payload': {'payload': body}}, w['id'], (m.CommandReceipt, m.BulkStaged), None


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_the_watch_keeps_an_outer_write_when_a_savepoint_inside_it_rolls_back(h, monkeypatch, request):
    """The instrument's own control: one write transaction updates the rota, then a savepoint updates a session and
    rolls back, and the transaction commits. The watch counts the outer write as committed and the savepoint's as
    attempted only, and the stored content agrees: the rota moved, the session did not. A transaction that fails
    before its commit promotes nothing; nor does a root commit the database itself refuses at COMMIT (a deferred
    constraint), after its pre-commit event held its writes: nothing it held survives its end, and the next window's
    commit promotes exactly its own write. The signal inventory as asked matches the producer's for a contract
    scope and catches one the producer drops; a direct `live.changed` call on a department topic breaks a quiet
    window on either database, one on another department's does not. A held commit is promoted only by its owning
    session's `after_commit`, once, never by another session's or by its owner's before the root commit."""
    w, session = rota_with_session(h, 'Synthetic savepoint rota', h.seed['people'][0])
    watch = Watch(h, monkeypatch, request)
    before = durable(h, w['id'], (m.Shift,))
    watch.start()
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w['id']).revision += 1
        db.flush()
        nested = db.begin_nested()
        db.get(m.Shift, session).cancellation_reason = 'Synthetic rolled-back write'
        db.flush()
        nested.rollback()
    assert (m.Workspace.__tablename__, 'UPDATE') in watch.committed, watch.committed
    assert (m.Shift.__tablename__, 'UPDATE') not in watch.committed, watch.committed
    assert (m.Shift.__tablename__, 'UPDATE') in watch.attempted, watch.attempted
    after = durable(h, w['id'], (m.Shift,))
    assert after['state'][0] == before['state'][0] + 1
    assert after['content'][m.Shift.__tablename__] == before['content'][m.Shift.__tablename__]
    # A transaction that fails before its commit: its write was attempted, never promoted, and nothing moved.
    watch.start()
    with pytest.raises(RuntimeError):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, w['id']).revision += 1
            db.flush()
            raise RuntimeError('Synthetic failed transaction')
    assert (m.Workspace.__tablename__, 'UPDATE') in watch.attempted, watch.attempted
    assert not watch.committed, watch.committed
    assert durable(h, w['id'], (m.Shift,)) == after
    # An actual failed root commit: the database refuses the COMMIT itself (a deferred foreign key, checked only
    # then), after the connection's pre-commit event held the transaction's writes for its session, which never
    # reports `after_commit`. Nothing is promoted, nothing held or pending survives the transaction's end, and nothing
    # moved.
    watch.start()
    asked = watch.clock
    with pytest.raises(Exception) as refused_commit:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, w['id']).revision += 1
            db.flush()
            for statement in DEFERRED_FAILURE:
                db.connection().exec_driver_sql(statement)
    assert type(refused_commit.value).__name__ == 'IntegrityError', repr(refused_commit.value)
    assert watch.clock > asked, 'The connection asked the database to commit'
    assert (m.Workspace.__tablename__, 'UPDATE') in watch.attempted, watch.attempted
    assert not watch.committed and not watch.succeeded, (watch.committed, watch.succeeded)
    assert not watch.held and not any(watch.pending.values()), (watch.held, watch.pending)
    assert durable(h, w['id'], (m.Shift,)) == after
    # The next window inherits nothing from it: a later commit promotes exactly its own write, once.
    watch.start()
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w['id']).revision += 1
    assert watch.committed == [(m.Workspace.__tablename__, 'UPDATE')], watch.committed
    assert durable(h, w['id'], (m.Shift,))['state'][0] == after['state'][0] + 1
    # The independent signal inventory: a committed signal in the contract's scope is asked and produced alike; one
    # whose scope the producer drops is still asked, so the inventories differ and the drop is caught.
    department = h.seed['department_id']
    watch.start()
    with transaction(h.app.state.engine, write=True) as db:
        live.signal(db, department, scope='workspace', id=w['id'])
    asked, produced = watch.inventory()
    assert asked == produced == [(department, 'workspace', w['id'], None, None, None)], (asked, produced)
    watch.assert_inventory()
    watch.start()
    with transaction(h.app.state.engine, write=True) as db:
        live.signal(db, department, scope='workspace', id=w['id'])
        live.signal(db, department, scope='synthetic-dropped-scope', id=w['id'])
    asked, produced = watch.inventory()
    assert asked == [(department, 'workspace', w['id'], None, None, None),
                     (department, 'synthetic-dropped-scope', w['id'], None, None, None)], asked
    assert produced == [(department, 'workspace', w['id'], None, None, None)], produced
    with pytest.raises(AssertionError):
        watch.assert_inventory()
    # Silence counts direct `live.changed` callbacks on either database: one on a department topic breaks a quiet
    # window; one on another department's topic does not.
    with pytest.raises(AssertionError):
        with watch.window():
            live.changed(department, scope='workspace', id=w['id'])
    with watch.window():
        live.changed('synthetic-other-department', scope='workspace', id=w['id'])
    # Promotion is tied to the owning session: a held commit is not promoted by another session's `after_commit`, nor
    # by its owner's before the root commit (a savepoint's release), and is promoted once by its owner's.
    watch.start()
    owner, stranger, conn = object(), object(), object()
    watch.began(owner, None, conn)
    watch.pending[id(conn)] = [('write', (m.Workspace.__tablename__, 'UPDATE'))]
    watch.accepted(owner)
    assert not watch.committed, 'Nothing held before the root commit'
    watch.commit(conn)
    watch.accepted(stranger)
    assert not watch.committed and not watch.succeeded, 'Another session never promotes it'
    watch.accepted(owner)
    watch.accepted(owner)
    assert watch.committed == [(m.Workspace.__tablename__, 'UPDATE')], watch.committed


def assert_merged_undo(body, fresh):
    """A stale bulk reread keeps the merged rota's Undo identity exactly when the fresh reply merged one."""
    if isinstance(fresh.get('workspace'), dict):
        assert {k: body['workspace'].get(k) for k in UNDO_IDENTITY} == {
            k: fresh['workspace'].get(k) for k in UNDO_IDENTITY}
    else:
        assert 'workspace' not in body, set(body)


def assert_reads_restored(seen, payloads, decided, restored=None, stamp=None):
    """Each read on its own (`observe`): exactly one restore per persisted payload, in `payloads` order (the stage,
    then each review), each from that persisted payload, each a boolean and `decided` (one for all, or one per
    payload; None: not demanded either way, as when the currency is deferred to the projection before exposure).
    With `restored` (the payload each restores to on a yes, never empty), exactly one result handed to the
    projection, whose stage and review payloads agree with that read's own decisions: each yes exactly its `restored`
    payload, each no exactly empty (a no never lets a non-empty payload through), with the stored stamp still inside
    it, exactly `stamp` when given."""
    verdicts = decided if isinstance(decided, list) else [decided] * len(payloads)
    assert len(verdicts) == len(payloads) and seen['reads'], (verdicts, 'Every read was observed')
    assert restored is None or (len(restored) == len(payloads) and all(restored)), 'A yes restores a payload'
    for index, read in enumerate(seen['reads']):
        assert [payload for payload, _ in read['decisions']] == payloads, (index, 'One restore per persisted payload')
        made = [verdict for _, verdict in read['decisions']]
        assert all(isinstance(verdict, bool) for verdict in made), (index, made)
        assert all(demanded is None or verdict is demanded for verdict, demanded in zip(made, verdicts)), (
            index, made, verdicts)
        if restored is not None:
            assert len(read['restored']) == 1, (index, 'The restored result reached the projection once')
            (result,) = read['restored']
            shown = [row['payload'] for row in [result['staged'], *result.get('reviews', [])]]
            assert shown == [value if verdict else {} for value, verdict in zip(restored, made)], (index, made)
            assert set(result['seat_currency']) == CURRENCY, index
            assert stamp is None or result['seat_currency'] == stamp, (index, 'The stored stamp, unchanged')


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_an_actual_mixed_bulk_apply_is_current_then_stale_then_withdrawn_then_refused(h, monkeypatch, request):
    """One real bulk change over two leave issues on one rota: the first applied, the second kept staged (`only`).
    Its commit is durable and announced once, keyed to this command and writer; the stored receipt keeps the stamp's
    exact shape (the rota at its committed revision and the organisation's input revisions) and no copy of the staged
    payload, and no reply, replay or receipt read ever shows the stamp. Current: each read names exactly each row's
    own target in each list, keeps both outcomes, the applied child's plan and issues and the stage as the owner got
    it: its own batch's advance never makes it stale, so each read's restore decides yes from the persisted payload
    and hands the restored stage to the projection. Stale: the restore still decides yes and restores, but the reply
    keeps each list's rows as exactly their index and outcome (each target derives from an issue key), the merged
    rota's Undo identity and no stage, review, binding, person or finding. Withdrawn: the restore decides no (access,
    not currency) and the reply is exactly the acknowledgement. Without the role: 403 and exactly the refusal's own
    audit. The persisted stage and the receipt never change."""
    w, keys, row_ids, command = mixed_resolution(h)
    client, key = h.client('coordinator'), str(uuid4())
    watch = Watch(h, monkeypatch, request)
    before = durable(h, w['id'])
    with watch.command(key, m.CommandReceipt.__tablename__, m.ChangeSet.__tablename__, m.AuditEvent.__tablename__,
                       m.BulkStaged.__tablename__):
        response = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
    assert response.status_code == 200, response.text
    assert 'seat_currency' not in response.text
    fresh = response.json()
    assert 'workspace_reread_required' not in fresh
    for rows in ('items', 'rows'):
        assert [row.get('target_id') for row in fresh[rows]] == row_ids, rows
        assert [row['result'] == 'staged' for row in fresh[rows]] == [False, True], rows
        (child,) = fresh[rows][0]['results']
        assert child['workspace']['id'] == w['id'] and 'issues' in child, rows
        assert not fresh[rows][1].get('results'), rows
    child = fresh['items'][0]['results'][0]
    after = durable(h, w['id'])
    committed(h, before, after, key, command['kind'], w['id'], child['workspace'])
    assert keys[0] not in after['state'][3] and keys[1] in after['state'][3], 'Only the applied issue is resolved'
    staged_id = fresh['staged']['id']
    persisted = stage_payload(h, staged_id)
    assert [item['target_id'] for item in persisted['items']] == [row_ids[1]]
    (binding,) = bindings(persisted)
    assert (binding.get('workspace_id'), binding.get('revision')) == (w['id'], w['revision'])
    assert revision(h, w['id']) > w['revision'], 'The batch advanced the rota its staged remainder is bound to'
    kept = kept_stamp(h, key, {w['id']: revision(h, w['id'])}, currency(h))
    assert kept['staged']['id'] == staged_id
    assert fresh['staged']['payload'], 'The owner got the staged payload with the fresh reply'
    private = (*row_ids, *keys, 'UNAVAILABLE', SOURCE)

    seen = observe(monkeypatch)
    for status, body, text in replies(h, watch, client, key, command, w['id'], seen=seen):
        assert status == 200, text
        assert 'workspace_reread_required' not in body
        assert body['staged']['id'] == staged_id
        assert body['staged']['payload'] == fresh['staged']['payload'], 'Its own batch never makes the stage stale'
        for rows in ('items', 'rows'):
            assert [row['result'] for row in body[rows]] == [row['result'] for row in fresh[rows]], rows
            assert [row.get('target_id') for row in body[rows]] == row_ids, rows
            (reply,) = body[rows][0]['results']
            expected = fresh[rows][0]['results'][0]
            assert (reply['plan'], reply['issues']) == (expected['plan'], expected['issues']), rows
        assert stage_payload(h, staged_id) == persisted, 'The persisted stage survives the read'
    assert_reads_restored(seen, [persisted], True, [fresh['staged']['payload']])

    move_inputs(h)
    seen['reads'].clear()
    for status, body, text in replies(h, watch, client, key, command, w['id'], seen=seen):
        assert status == 200, text
        assert body['counts'] == fresh['counts'] and body['batch_id'] == fresh['batch_id']
        assert not {'staged', 'reviews'} & body.keys(), set(body)
        assert_stale_bulk(body, fresh, private, h, [None, None])
        assert_merged_undo(body, fresh)
        assert stage_payload(h, staged_id) == persisted, 'The persisted stage survives the read'
    assert_reads_restored(seen, [persisted], True, [fresh['staged']['payload']])

    workspace = fresh.get('workspace') or {}
    acknowledgement = {'workspace': {k: workspace[k] for k in ACKNOWLEDGED if k in workspace}, **REREAD}
    withdraw_rota(h, w['id'])
    seen['reads'].clear()
    for status, body, text in replies(h, watch, client, key, command, w['id'], seen=seen):
        assert status == 200, text
        assert body == acknowledgement
        assert_private_free(h, text, private)
        assert stage_payload(h, staged_id) == persisted, 'The persisted stage survives the read'
    assert_reads_restored(seen, [persisted], False, [fresh['staged']['payload']])

    revoke_planning(h)
    refused(h, watch, client, key, command, w['id'], private)
    assert stored(h, key) == kept, 'The stored receipt is unchanged'
    assert stage_payload(h, staged_id) == persisted


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('case', ['unbound', 'omitted_revision', 'session_revision', 'same_batch_advance',
                                  'null_revision'])
def test_a_readable_current_stage_restores_its_persisted_payload_on_replay_and_receipt(h, case, monkeypatch, request):
    """Positive controls for a stage's restore, comparing three points: the payload as persisted, the restore's own
    input and decision (`stage_decisions`), and the wire. A stage bound to no rota survives every input, availability
    and unrelated rota move, and its receipt names no rota; a session's stage is bound to its rota, and a bulk
    change's staged remainder is not made stale by its own batch. Three separate proofs for a bound stage: the draft
    the actual persisted marker names; the consent that marker keeps, exactly as the row was sent (a wrapped stage's
    `payload.payload.items`, a flat bulk change's `payload.items`): the session's own revision, None when omitted or
    sent as null, or the revision the batch consented to before it advanced the draft, never the draft's revision nor
    a refreshed one; and, in the saved stamp, that draft at its own post-write revision read independently and both
    organisation input revisions. Each read restores exactly the owner's fresh payload. The receipt keeps no copy of
    it."""
    command, workspace_id, tables, drift = staged_case(h, case)
    client, key = h.client('coordinator'), str(uuid4())
    draft_revision = revision(h, workspace_id)  # the draft's revision resolved independently, before the command
    sent_items = (command['payload']['payload']['items'] if command['kind'] == 'bulk.stage'
                  else command['payload']['items'])
    watch = Watch(h, monkeypatch, request)
    with watch.command(key, *(table.__tablename__ for table in tables)):
        response = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
    assert response.status_code == 200, response.text
    assert 'seat_currency' not in response.text
    staged = response.json()['staged']
    persisted = stage_payload(h, staged['id'])
    assert persisted and staged['payload'], 'The owner gets the staged payload with the fresh reply'
    assert [item.get('target_id') for item in staged['payload']['items']] == [
        item.get('target_id') for item in persisted['items']]
    (sent,) = [item for item in sent_items if item.get('target_id') == persisted['items'][0]['target_id']]
    found = bindings(persisted)
    if case == 'unbound':
        assert not found, found
        kept = stored(h, key)
        assert workspace_id not in json.dumps(kept), 'A stage bound to no rota names none in its receipt'
    else:
        (binding,) = found
        # First: the draft the actual marker names, resolved by the server.
        assert binding.get('workspace_id') == workspace_id, binding
        # Second: the consent it keeps, present and exactly as sent for that row, never refreshed.
        assert 'revision' in binding, binding
        assert binding['revision'] == sent.get('expected_revision'), (case, binding, sent)
        if case == 'same_batch_advance':
            assert binding['revision'] is not None and revision(h, workspace_id) > binding['revision'], (
                'Its own batch advanced the rota after the consent it keeps')
        else:
            assert binding.get('collection') == 'sessions', binding
            assert revision(h, workspace_id) == draft_revision, 'Staging never moves the rota'
            assert ('expected_revision' in sent) is (case != 'omitted_revision'), (case, sent)
            if case == 'session_revision':
                assert sent['expected_revision'] is not None and sent['expected_revision'] != draft_revision, (
                    'The session sent a revision of its own, never the draft revision')
            else:
                assert binding['revision'] is None, (case, binding)
        # Third, separately: the saved stamp names that draft at its own post-write revision, read independently, and
        # both organisation input revisions, in its one shape, with no copy of the persisted payload.
        kept = kept_stamp(h, key, {workspace_id: revision(h, workspace_id)}, currency(h), [persisted])
    assert kept['staged']['payload'] == {}, 'No stored copy of the payload'
    assert not bindings(kept) and SOURCE not in json.dumps(kept), 'No binding copy in the receipt'
    if drift:
        drift()
    decisions = stage_decisions(monkeypatch)
    seen = observe(monkeypatch)
    read = replies(h, watch, client, key, command, workspace_id, seen=seen)
    assert decisions and all(payload == persisted for payload, _ in decisions), (case, 'restore input')
    assert all(decided for _, decided in decisions), (case, 'restore decision', persisted)
    # Each read on its own: a yes from the persisted payload. A stage-only receipt carries no seat or plan, so its
    # restored result is the final one (no projection runs); a bulk change's is checked before projection too.
    assert_reads_restored(seen, [persisted], True, [staged['payload']] if case == 'same_batch_advance' else None)
    for status, reply, text in read:
        assert status == 200, text
        assert {k: reply['staged'][k] for k in ('id', 'status')} == {k: staged[k] for k in ('id', 'status')}
        assert reply['staged']['payload'] == staged['payload'], case
    assert stage_payload(h, staged['id']) == persisted, 'The persisted stage survives every read'
    assert stored(h, key) == kept, 'The stored receipt is unchanged'


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('drift', ['input_only', 'availability_only'])
@pytest.mark.parametrize('dialect', ['issues.resolve', 'bulk.apply'])
def test_input_only_or_availability_only_drift_each_asks_for_a_reread(h, drift, dialect, monkeypatch, request):
    """Each input revision on its own: moving only the scheduling inputs, or only availability (the rota and the other
    revision unchanged), makes the replay and the receipt read a reread naming no plan, person or finding. The stored
    stamp keeps both revisions as committed, in its exact shape, and never changes."""
    if dialect == 'issues.resolve':
        w, private, command = resolution(h, 'unassign')
    else:
        w, _, _, _, private, command = bulk_resolution(h, 'accept')
    client, key = h.client('coordinator'), str(uuid4())
    watch = Watch(h, monkeypatch, request)
    with watch.command(key, m.CommandReceipt.__tablename__):
        response = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
    assert response.status_code == 200, response.text
    assert 'seat_currency' not in response.text
    fresh = response.json()
    kept, inputs, rota = stored(h, key), currency(h), revision(h, w['id'])
    assert set(kept['seat_currency']) == CURRENCY
    assert {k: kept['seat_currency'][k] for k in inputs} == inputs
    moved = 'input_revision' if drift == 'input_only' else 'availability_revision'
    (move_inputs if drift == 'input_only' else move_availability)(h)
    assert currency(h) == {**inputs, moved: inputs[moved] + 1} and revision(h, w['id']) == rota, 'Only one input moved'
    for status, body, text in replies(h, watch, client, key, command, w['id']):
        assert status == 200, text
        assert body['workspace_reread_required'] is True
        if dialect == 'bulk.apply':
            assert_stale_bulk(body, fresh, private, h, [None])
        else:
            assert not set(DETAIL) & body.keys()
            assert set(body['workspace']) <= set(STALE_WORKSPACE)
            assert_private_free(h, text, private)
    assert stored(h, key) == kept, 'The stored receipt is unchanged'


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('binding', ['malformed_id', 'not_a_mapping', 'missing_id', 'null_id', 'missing_revision',
                                     'stale_revision', 'null_revision', 'forged_issue_key', 'forged_target'])
@pytest.mark.parametrize('order', ['odd_first', 'odd_last'])
def test_a_staged_binding_without_a_current_rota_proof_fails_closed_beside_a_canonical_one(h, binding, order):
    """Provisional restoration only (`planning.staged_drafts_current` called directly), never final disclosure,
    which the reply's own stamp and projection still decide. Two rows the server itself staged and bound on one leave
    rota (`staged_issue_items`), always read inside the real persisted envelope (their action inherited from its
    top-level changes): each is restorable alone and together, and a genuine people stage (bound to no rota) is
    unaffected. Beside its canonical sibling, before or after it, the odd row decides the whole stage, by this truth
    table. No: an id that is not a string, a binding that is not a mapping, a marker whose rota id is absent as a key
    or present as null (with the revision it was consented at or an earlier one: a missing id never proves a stage
    unbound), a marker with no revision key at all, or a forged same-rota binding whose issue key, or whose row
    target, belongs to a third issue on that rota (each row's target and key distinct from the other row's, so no
    duplicate stands in for the mismatch). Yes, the binding otherwise as the server proved it: a revision present as
    null, or the original consent the server bound at, now earlier than the draft (the draft moved on after staging;
    the marker is never refreshed). Every marker keeps the revision it is given, and no check changes a payload."""
    rename(h)
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, severity='advisory')  # a third issue, same rota
    w = _build_leave_rota(h)
    envelope, (canonical_key, sibling_key) = staged_issue_items(h, w, 2)
    canonical, sibling = envelope['items']
    actor, consent = synthetic_coordinator(h), revision(h, w['id'])
    third_key = next(issue_key(f) for f in issues(h, {**w, 'revision': consent})
                     if issue_key(f) not in (canonical_key, sibling_key))
    third_target = str(uuid5(NAMESPACE_URL, w['id'] + third_key))
    real_pairs = {(canonical['target_id'], canonical_key), (sibling['target_id'], sibling_key),
                  (third_target, third_key)}
    marker = sibling['payload'][SOURCE]
    assert (marker.get('workspace_id'), marker.get('revision'), marker.get('issue_key')) == (w['id'], consent,
                                                                                             sibling_key)
    if binding == 'stale_revision':  # the draft moves on after the server bound both rows at `consent`
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, w['id']).revision += 1
    current = revision(h, w['id'])
    forged = {
        'malformed_id': {**marker, 'workspace_id': 7},
        'not_a_mapping': f"{w['id']}:{consent}",
        'missing_id': {field: value for field, value in marker.items() if field != 'workspace_id'},
        'null_id': {**marker, 'workspace_id': None},
        'missing_revision': {field: value for field, value in marker.items() if field != 'revision'},
        'stale_revision': deepcopy(marker),  # exactly as persisted: the original consent
        'null_revision': {**marker, 'revision': None},
        'forged_issue_key': {**marker, 'issue_key': third_key},
        'forged_target': deepcopy(marker)}[binding]
    if binding == 'missing_id':  # structurally distinct from a null id: the key itself is absent
        assert 'workspace_id' not in forged and set(forged) == set(marker) - {'workspace_id'}, forged
    elif binding == 'null_id':  # present, and null
        assert 'workspace_id' in forged and forged['workspace_id'] is None and set(forged) == set(marker), forged
    elif binding == 'missing_revision':  # the key itself is absent, never present as null
        assert 'revision' not in forged and set(forged) == set(marker) - {'revision'}, forged
    elif binding == 'null_revision':  # present, and null
        assert 'revision' in forged and forged['revision'] is None and set(forged) == set(marker), forged
    elif binding == 'stale_revision':
        assert forged == marker and forged['revision'] == consent < current, 'The original consent, never refreshed'

    def envelope_with(*rows):
        return {**deepcopy(envelope), 'items': deepcopy(list(rows))}

    def with_marker(value, target=None):
        odd = deepcopy(sibling)
        odd['payload'][SOURCE] = value
        if target is not None:
            odd['target_id'] = target
        return envelope_with(*([odd, canonical] if order == 'odd_first' else [canonical, odd]))

    staged = with_marker(forged, third_target if binding == 'forged_target' else None)
    if binding in ('forged_issue_key', 'forged_target'):
        pairs = [(row['target_id'], row['payload'][SOURCE]['issue_key']) for row in staged['items']]
        assert len({target for target, _ in pairs}) == len({key for _, key in pairs}) == 2, ('No duplicate', pairs)
        assert [pair in real_pairs for pair in pairs] == ([False, True] if order == 'odd_first' else [True, False]), (
            'Exactly the odd row is a same-draft mismatch', pairs)
    # The genuine people stage: a real `bulk.stage` its writer may apply now, persisted with no rota binding.
    person = next(row for row in h.get('coordinator', '/api/catalogues')['people'] if row['id'] == h.seed['people'][0])
    people_body = {'item_kind': 'catalogue.update', 'common': {'catalogue': 'people'}, 'reason': BULK_REASON,
                   'items': [{'target_id': person['id'], 'expected_revision': person['revision'],
                              'changes': [{'field': 'title', 'value': 'Synthetic staged title'}]}]}
    assert bulk_preview(h, 'coordinator', people_body)['counts']['ready'] == 1, 'Its writer may apply it now'
    response = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())},
                                            json={'kind': 'bulk.stage', 'payload': {'payload': people_body}})
    assert response.status_code == 200, response.text
    people_stage = stage_payload(h, response.json()['staged']['id'])
    assert [item['target_id'] for item in people_stage['items']] == [person['id']] and not bindings(people_stage)
    earlier = ([with_marker({**forged, 'revision': consent - 1})] if binding in ('missing_id', 'null_id') else [])
    checked = [envelope, envelope_with(canonical), envelope_with(sibling), people_stage, staged, *earlier]
    frozen = deepcopy(checked)
    with transaction(h.app.state.engine) as db:
        assert planning.staged_drafts_current(db, actor, envelope) is True, 'The persisted stage as bound'
        for real in (canonical, sibling):
            assert planning.staged_drafts_current(db, actor, envelope_with(real)) is True, 'Each real row alone'
        assert planning.staged_drafts_current(db, actor, people_stage) is True, 'A genuine stage bound to no rota'
        decided = planning.staged_drafts_current(db, actor, staged)
        later = [planning.staged_drafts_current(db, actor, value) for value in earlier]
    assert checked == frozen, 'The check reads its payloads and never changes them'
    if binding in ('stale_revision', 'null_revision'):  # otherwise server-proved: provisionally restorable
        assert decided is True, (binding, order, decided)
    else:  # a missing or null rota id never proves the stage unbound, at its consent or an earlier revision
        assert decided is False and later == [False] * len(earlier), (binding, order, decided, later)
    assert revision(h, w['id']) == current, 'No check moves the rota'


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_a_stage_currency_check_reads_its_rotas_once_however_many_rows_and_drafts(h):
    """One server-bound row on one draft, or four server-bound rows over two drafts (each staged and bound by the
    server, `staged_issue_items`): the same SELECTs, one of them on the rotas."""
    rename(h)
    w = _build_leave_rota(h)
    w2 = _build_leave_rota(h, ('06',))  # adjacent leave, so the second rota has issues of its own
    envelope, _ = staged_issue_items(h, w, 2)
    first, second = envelope['items'], staged_issue_items(h, w2, 2)[0]['items']
    actor = synthetic_coordinator(h)
    measured = []
    for payload in ({**deepcopy(envelope), 'items': deepcopy(first[:1])},
                    {**deepcopy(envelope), 'items': deepcopy([*first, *second])}):
        with transaction(h.app.state.engine) as db:
            with selects(h) as counts:
                assert planning.staged_drafts_current(db, actor, payload) is True
        measured.append(dict(counts))
    assert len({marker['workspace_id'] for marker in bindings([*first, *second])}) == 2, 'Two distinct drafts'
    assert measured[0] == measured[1], measured
    assert measured[1].get(m.Workspace.__tablename__) == 1, measured


def current_detail(current, result, valid, absent=()):
    """Helper-level only (`planning.seat_projections` on a constructed receipt, never the wire): a current projection
    for an authorised reader is no reread; each alias present, on its own, keeps every row's exact index and outcome,
    every valid target in place, as many children as its own source row and every child on a proved rota (one the
    receipt names, `planning.seat_workspaces`) exactly as kept, plan, issues and Undo identity alike; and it echoes no
    foreign or missing record (`absent`). An alias the receipt lacks is never invented."""
    assert 'workspace_reread_required' not in current, set(current)
    assert 'seat_currency' not in json.dumps(current)
    for value in absent:
        assert value not in json.dumps(current), ('A current reply echoes no foreign or missing record', value)
    assert {key for key in ('items', 'rows') if key in current} == {key for key in ('items', 'rows') if key in result}
    proved = set(planning.seat_workspaces(result) or ())
    assert proved, 'A current projection proves at least one rota'
    for rows in [key for key in ('items', 'rows') if key in result]:
        assert len(current[rows]) == len(result[rows]), rows
        for index, row in enumerate(result[rows]):
            shown = current[rows][index]
            assert (shown.get('index'), shown.get('result')) == (row['index'], row['result']), (rows, index)
            if row['target_id'] in valid:
                assert shown['target_id'] == row['target_id'], (rows, index)
            children = row.get('results') or []
            assert len(shown.get('results') or []) == len(children), (rows, index)
            for position, child in enumerate(children):
                if isinstance(child.get('workspace'), dict) and child['workspace'].get('id') in proved:
                    assert shown['results'][position] == child, (rows, index, position)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('alias', ['items', 'rows', 'divergent'])
def test_a_legacy_bulk_reply_projects_each_row_alias_on_its_own(h, alias):
    """A receipt carrying only `items` or only `rows`, or both diverging in targets and children (the same row a
    proved session with no child in `items` but a person with a child of its own in `rows`, and the first row's child
    a different Undo in each): stale, each alias present is reduced on its own (an absent one is never invented) to
    each row's exact index and outcome, the proved session's target only where that alias names it and each kept
    child's own Undo identity, naming no person, sentinel, finding or unproved record, and nothing one alias holds
    leaks into the other. Current (helper level): each alias's proved children and valid targets (`current_detail`)."""
    rename(h)
    actor, people = synthetic_coordinator(h), h.seed['people']
    w, session = rota_with_session(h, 'Synthetic legacy alias rota', people[0])
    w = {**w, 'revision': revision(h, w['id'])}
    missing = str(uuid4())
    result = bulk_reply([(people[1], [resolved_child(w, people[1], SENTINELS[1])]), (session, []), (missing, [])],
                        stamp_for(h, actor, w))
    expected = {'items': [None, session, None], 'rows': [None, session, None]}
    only_rows = ()
    if alias == 'divergent':
        result['rows'][0]['results'] = [resolved_child(w, people[1], SENTINELS[1])]
        result['rows'][1]['target_id'] = people[2]
        result['rows'][1]['results'] = [resolved_child(w, people[2], SENTINELS[2])]
        expected['rows'] = [None, None, None]
        only_rows = tuple(child['workspace']['undo_change_id'] for row in result['rows'][:2] for child in row['results'])
        assert not set(only_rows) & {child['workspace']['undo_change_id'] for row in result['items']
                                     for child in row['results']}, 'The aliases diverge in their children'
    else:
        result.pop('rows' if alias == 'items' else 'items')
        expected = {alias: expected[alias]}
    current_detail(project(h, actor, result), result, {session}, (missing,))
    move_inputs(h)
    stale = project(h, actor, result)
    assert stale['workspace_reread_required'] is True and set(expected) == set(stale) & {'items', 'rows'}, set(stale)
    assert set(stale) <= set(STALE_BULK) and not set(DETAIL) & stale.keys(), set(stale)
    for rows, targets in expected.items():
        assert [row.get('target_id') for row in stale[rows]] == targets, rows
        assert_stale_rows(stale[rows], result[rows], targets, rows)
    if alias == 'divergent':  # each alias on its own: the person-targeted `rows` keep nothing of their children
        assert stale['items'][1]['target_id'] == session and stale['items'][1].get('results', []) == []
        for value in (*only_rows, session):
            assert value not in json.dumps(stale['rows']), ('Nothing of one alias leaks into the other', value)
        for value in only_rows:
            assert value not in json.dumps(stale['items']), value
    assert_private_free(h, json.dumps(stale), (missing,))


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('sibling', ['current', 'none'])
def test_a_detail_child_beside_a_sibling_on_a_current_rota_or_on_none_is_proved_by_the_rotas_named(h, sibling):
    """A child with a plan on a readable rota beside a sibling child without detail, either on a second readable rota
    or on none (a person record): the rotas named are exactly those proved; current (helper level), the proved detail
    and valid targets only (`current_detail`); stale, the sibling keeps only its own Undo identity (or nothing), never
    its record, name or before value."""
    rename(h)
    actor, people = synthetic_coordinator(h), h.seed['people']
    w, _ = rota_with_session(h, 'Synthetic detail rota', people[0])
    w2, _ = rota_with_session(h, 'Synthetic sibling rota', people[1])
    w, w2 = ({**rota, 'revision': revision(h, rota['id'])} for rota in (w, w2))
    if sibling == 'current':
        child = {'workspace': {'id': w2['id'], 'revision': w2['revision'],
                               'content_revision': w2.get('content_revision'),
                               'undo_change_id': str(uuid4()), 'can_undo': True},
                 'shifts': [], 'removed_shift_ids': [], 'delta': None}
        other, stamp, named = (w2['id'], [child]), stamp_for(h, actor, w, w2), sorted([w['id'], w2['id']])
    else:
        child = {'record': {'id': people[2], 'display_name': SENTINELS[2]}, 'before': {'display_name': SENTINELS[2]}}
        other, stamp, named = (people[2], [child]), stamp_for(h, actor, w), [w['id']]
    result = bulk_reply([(people[1], [resolved_child(w, people[1], SENTINELS[1])]), other], stamp)
    assert planning.seat_workspaces(result) == named
    current_detail(project(h, actor, result), result, {w2['id']} if sibling == 'current' else set())
    move_inputs(h)
    stale = project(h, actor, result)
    assert_stale_bulk(stale, result, (), h, [None, w2['id'] if sibling == 'current' else None])
    for rows in ('items', 'rows'):  # the detail child's row is unproved (a person): exactly its index and outcome
        assert set(stale[rows][0]) == UNPROVED_ROW, rows
        if sibling == 'current':  # the proved rota row keeps its child's Undo identity only
            (second,) = stale[rows][1]['results']
            assert second['workspace']['id'] == w2['id'] and set(second) == {'workspace', *REREAD}, rows
        else:
            assert set(stale[rows][1]) == UNPROVED_ROW, rows


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_an_unproved_row_in_a_stale_bulk_reread_keeps_only_its_index_and_outcome(h):
    """A person row and a missing record beside a proved session: stale, each unproved row keeps exactly its index and
    outcome, in each alias on its own: no target, children, Undo flag, count or derivative."""
    rename(h)
    actor, people = synthetic_coordinator(h), h.seed['people']
    w, session = rota_with_session(h, 'Synthetic unproved rows rota', people[0])
    w = {**w, 'revision': revision(h, w['id'])}
    result = bulk_reply([(people[1], [resolved_child(w, people[1], SENTINELS[1])]), (session, []), (str(uuid4()), [])],
                        stamp_for(h, actor, w))
    move_inputs(h)
    stale = project(h, actor, result)
    for rows in ('items', 'rows'):
        assert [row.get('target_id') for row in stale[rows]] == [None, session, None], rows
        for row in (stale[rows][0], stale[rows][2]):
            assert set(row) == UNPROVED_ROW, (rows, set(row))


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_a_current_bulk_reply_offers_its_whole_undo_or_none(h):
    """Current: a department catalogue row the reader may read, named by the reply's own Undo, is proved like a
    session, so the reply keeps it and the complete Undo. Beside a row that cannot be proved, the reply reduces that
    row and offers no Undo at all: a bulk Undo is accepted only whole, so a part of one is never offered."""
    rename(h)
    actor, people = synthetic_coordinator(h), h.seed['people']
    w, session = rota_with_session(h, 'Synthetic catalogue undo rota', people[0])
    w = {**w, 'revision': revision(h, w['id'])}
    location = h.seed['locations'][0]
    for missing in (False, True):
        rows = [(location, []), (session, [resolved_child(w, people[1], SENTINELS[1])])]
        result = bulk_reply([*rows, *([(str(uuid4()), [])] if missing else [])], stamp_for(h, actor, w))
        result['undo']['payload']['items'][0].update(item_kind='catalogue.update', payload={'catalogue': 'locations'})
        if missing:  # its inverse names another record than its row, as a create's does
            result['undo']['payload']['items'][2]['target_id'] = str(uuid4())
        current = project(h, actor, result)
        for alias in ('items', 'rows'):
            assert [row.get('target_id') for row in current[alias]] == [location, session, *([None] if missing else [])]
        assert current['undo'] == (None if missing else result['undo']), missing


def catalogue_proof(h, actor, catalogue, *ids):
    """What a reply whose Undo names each of `ids` in `catalogue` proves for `actor`."""
    undo = {'payload': {'items': ['not an item', *({'item_kind': 'catalogue.update', 'target_id': ident,
                                                     'payload': {'catalogue': catalogue}} for ident in ids)]}}
    with transaction(h.app.state.engine) as db:
        return planning._proved_catalogue_targets(db, actor, undo, set(ids))


def catalogue_reader(h, role, identity='approver', department=None):
    return Actor(identity_id=h.seed['identities'][identity], department_id=department or h.seed['department_id'],
                 organisation_id=h.seed['organisation_id'], display_name='Synthetic reader', roles=frozenset({role}),
                 person_id=None, session_id='synthetic')


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_a_catalogue_row_is_proved_only_where_its_own_list_shows_it(h):
    """A catalogue row is proved exactly as its catalogue list shows it to this reader now: announcements and events to
    their managers only (not to other catalogue readers), never another author's test record to a non-test reader
    while only test people may receive it, a programme lead only their own programmes, and nothing in another
    department. Each refusal sits beside a reader or record it does prove."""
    from apps.api.services.test_classification import write_classification
    from tests.governance_support import second_department
    from tests.test_events import event
    content = h.configure('department_content', {
        'kind': 'announcement', 'name': 'Synthetic proved notice', 'description': 'Synthetic body',
        'importance': 'normal', 'starts_on': '2020-01-01', 'active': True, 'audience': {'everyone': True},
        'notify': False})['record']['id']
    meeting = event(h)['id']
    for role in ('admin', 'coordinator', 'approver', 'auditor', 'programme_lead'):
        expected = {'department_content': {content}, 'events': {meeting}} if role in {'admin', 'coordinator'} else {}
        found = {kind: proved for kind, ident in (('department_content', content), ('events', meeting))
                 if (proved := catalogue_proof(h, catalogue_reader(h, role), kind, ident))}
        assert found == expected, role

    manager = catalogue_reader(h, 'coordinator')  # a non-test identity: its classification is cleared below
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.TestClassification).where(
            m.TestClassification.identity_id.in_(list(h.seed['identities'].values()))))
        for author in ('admin', 'coordinator'):  # the announcement's and the event's authors
            write_classification(db, db.get(m.Identity, h.seed['identities'][author]), True)
    settings, engine = h.settings, h.app.state.engine
    try:
        for only_test_people in (False, True):
            object.__setattr__(settings, 'publish_test_people_only', only_test_people)
            engine.update_execution_options(rota_write_settings=settings)
            for kind, ident in (('department_content', content), ('events', meeting)):
                shown = set() if only_test_people else {ident}
                assert catalogue_proof(h, manager, kind, ident) == shown, (kind, only_test_people)
    finally:
        object.__setattr__(settings, 'publish_test_people_only', False)
        engine.update_execution_options(rota_write_settings=settings)

    led, other = (h.configure('programmes', {'name': name, 'starts_on': '2020-01-01'})['record']['id']
                  for name in ('Synthetic led programme', 'Synthetic other programme'))
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Programme, led).owner_identity_id = h.seed['identities']['staff']
    lead = catalogue_reader(h, 'programme_lead', identity='staff')
    assert catalogue_proof(h, lead, 'programmes', led, other) == {led}
    assert catalogue_proof(h, catalogue_reader(h, 'coordinator'), 'programmes', led, other) == {led, other}

    location = h.seed['locations'][0]
    elsewhere = catalogue_reader(h, 'coordinator', department=second_department(h))
    assert catalogue_proof(h, elsewhere, 'locations', location) == set()
    assert catalogue_proof(h, catalogue_reader(h, 'coordinator'), 'locations', location) == {location}


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_projection_reads_are_bounded_across_rows_and_rotas(h):
    """One row on one rota, or six rows (people, sessions, rotas and a missing record) over two rotas: current and
    stale, the projection runs the same SELECTs, one of them on the rotas."""
    rename(h)
    actor, people = synthetic_coordinator(h), h.seed['people']
    w, session = rota_with_session(h, 'Synthetic bounded rota', people[0])
    w2, session2 = rota_with_session(h, 'Synthetic second bounded rota', people[1])
    w, w2 = ({**rota, 'revision': revision(h, rota['id'])} for rota in (w, w2))
    small = bulk_reply([(people[1], [resolved_child(w, people[1], SENTINELS[1])])], stamp_for(h, actor, w))
    large = bulk_reply([(people[1], [resolved_child(w, people[1], SENTINELS[1])]),
                        (session, [resolved_child(w, people[2], SENTINELS[2])]), (w['id'], []),
                        (session2, [resolved_child(w2, people[0], SENTINELS[0])]), (w2['id'], []),
                        (str(uuid4()), [])], stamp_for(h, actor, w, w2))
    for phase in ('current', 'stale'):
        if phase == 'stale':
            move_inputs(h)
        measured = []
        for result in (small, large):
            with transaction(h.app.state.engine) as db:
                with selects(h) as counts:
                    planning.seat_projections(db, actor, deepcopy(result))
            measured.append(dict(counts))
        assert measured[0] == measured[1], (phase, measured)
        assert measured[1].get(m.Workspace.__tablename__) == 1, (phase, measured)


def grant_planner(h, *roles, person=None):
    """The coordinator's own login gains `roles` in this department and, with `person`, becomes that person's login."""
    coordinator = h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:
        held = db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == coordinator,
                                                      m.RoleBinding.department_id == h.seed['department_id'],
                                                      m.RoleBinding.revoked.is_(False))).first()
        for role in roles:
            db.add(m.RoleBinding(identity_id=coordinator, department_id=held.department_id, role=role,
                                 starts_on=held.starts_on))
        if person is not None:
            db.get(m.Identity, coordinator).person_id = person


def record_counts(h):
    with transaction(h.app.state.engine) as db:
        return {table.__tablename__: frozenset(db.scalars(select(table.id)))
                for table in (m.BulkStaged, m.Outbox, m.CommandReceipt, m.ChangeSet)}


def retained_second_draft(h, mix):
    """The sentinels, the leave rota (two leave issues) and a separate second draft with one leave issue of its own,
    and one partial bulk change chosen explicitly (`only`): the first rota's first issue applied (a child with detail)
    and the second draft's issue kept staged, bound to that draft. With `people_and_review` the same batch also
    applies a real title edit to a person (a sibling child without detail) and sends the coordinator's own service
    eligibility for approval: the coordinator, given the credentialer role and their own person, is genuinely offered
    `send_for_approval` (as in `test_bulk_staged`), after the same choice forged without that role is refused with
    409 and no record (as in `test_bulk_review_permissions`). With `no_detail` the batch applies only a real title
    edit to a person (no executed child carries detail) and keeps both issue rows staged, one bound to each draft.
    Returns the rotas, the issue rows' ids, the chosen keys (first rota, second draft), the first rota's unselected
    key, the command, and the private values (the second draft's id among them)."""
    rename(h)
    people = h.seed['people']
    limits(h, 4)
    service = (h.configure('services', {'name': 'Synthetic reviewed service', 'starts_on': '2020-01-01'})['record']
               if mix == 'people_and_review' else None)
    first = _build_leave_rota(h)
    second = fast_shift(h, fast_workspace(h, 'Synthetic retained second draft'), people=[people[0]])['workspace']
    second = h.lifecycle(h.detail(second)['workspace'], 'validate')['workspace']
    first, second = ({**rota, 'revision': revision(h, rota['id'])} for rota in (first, second))
    first_keys = [issue_key(f) for f in issues(h, first, 'UNAVAILABLE')]
    second_keys = [issue_key(f) for f in issues(h, second, 'UNAVAILABLE')]
    assert len(first_keys) == 2 and len(second_keys) == 1, (first_keys, second_keys)
    keys = (first_keys[0], second_keys[0])
    row_ids = [str(uuid5(NAMESPACE_URL, first['id'] + keys[0])), str(uuid5(NAMESPACE_URL, second['id'] + keys[1]))]
    resolve = [{'item_kind': 'issues.resolve', 'payload': {'action': 'remove'}}]
    items = [{'target_id': row_ids[0], 'expected_revision': first['revision'], 'changes': resolve},
             {'target_id': row_ids[1], 'expected_revision': second['revision'], 'changes': resolve}]
    body = {'items': items, 'reason': BULK_REASON, 'only': [0]}
    if mix == 'people_and_review':
        eligibility = {'person_id': people[2], 'service_id': service['id'], 'starts_on': '2026-10-01'}
        forged = {'item_kind': 'eligibility.create', 'reason': BULK_REASON, 'items': [{'payload': eligibility}],
                  'resolutions': {'0': 'send_for_approval'}}
        offered = bulk_preview(h, 'coordinator', {key: value for key, value in forged.items() if key != 'resolutions'})
        issue = offered['items'][0]['issues'][0]
        assert issue['code'] == 'FORBIDDEN' and [choice['id'] for choice in issue['resolutions']] == ['skip'], issue
        records = record_counts(h)
        response = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())},
                                                json={'kind': 'bulk.apply', 'payload': forged})
        assert response.status_code == 409, response.text
        assert response.json()['error']['code'] == 'BULK_RESOLUTION_STALE'
        assert record_counts(h) == records, 'A forged choice records nothing'
        grant_planner(h, 'credentialer', person=people[2])
        person = next(row for row in h.get('coordinator', '/api/catalogues')['people'] if row['id'] == people[1])
        items += [{'item_kind': 'catalogue.update', 'target_id': people[1], 'expected_revision': person['revision'],
                   'payload': {'catalogue': 'people'}, 'changes': [{'field': 'title', 'value': RETAINED_TITLE}]},
                  {'item_kind': 'eligibility.create', 'payload': eligibility}]
        body['only'] = [0, 2, 3]
        checked = bulk_preview(h, 'coordinator', body)
        # A preview limited by `only` returns one row per chosen index (`bulk._preview_rows`, `_preview_diagnostics`),
        # not one per item: exactly indexes 0, 2 and 3, each once, in each alias; the review row is found by its index.
        for alias in ('items', 'rows'):
            assert sorted(row['index'] for row in checked[alias]) == [0, 2, 3], (alias, checked[alias])
        (offered_row,) = [row for row in checked['items'] if row['index'] == 3]
        issue = offered_row['issues'][0]
        assert issue['code'] == 'SELF_APPROVAL' and issue['handoff']['role'] == 'credentialer', issue
        assert 'send_for_approval' in {choice['id'] for choice in issue['resolutions']}, 'Genuinely offered'
        body['resolutions'] = {'3': 'send_for_approval'}
    elif mix == 'no_detail':
        person = next(row for row in h.get('coordinator', '/api/catalogues')['people'] if row['id'] == people[1])
        items.append({'item_kind': 'catalogue.update', 'target_id': people[1], 'expected_revision': person['revision'],
                      'payload': {'catalogue': 'people'},
                      'changes': [{'field': 'title', 'value': RETAINED_TITLE}]})
        body['only'] = [2]
    private = (*row_ids, *keys, second['id'], RETAINED_TITLE, 'UNAVAILABLE', SOURCE)
    return first, second, row_ids, keys, first_keys[1], {'kind': 'bulk.apply', 'payload': body}, private


def draft_state(h, workspace_id):
    """A draft's row, sessions, seats and revisions as stored, apart from the evidence tables."""
    found = durable(h, workspace_id, ())
    return {name: found[name] for name in ('workspace', 'shifts', 'assignments')}, found['state'][:4]


def people_writes(h, person):
    """A person's title as persisted, and every service eligibility's identity."""
    with transaction(h.app.state.engine) as db:
        return db.get(m.Person, person).title, frozenset(db.scalars(select(m.Eligibility.id)))


def outside_stage_payload(body):
    """A reply's whole serialization but its stage's own payload, the one place a bound draft may be named."""
    staged = body.get('staged')
    return json.dumps({**body, **({'staged': {k: v for k, v in staged.items() if k != 'payload'}}
                                  if isinstance(staged, dict) else {})}, sort_keys=True, default=str)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('mix', ['issues_only', 'people_and_review'])
@pytest.mark.parametrize('drift', ['input_only', 'availability_only', 'second_draft', 'second_withdrawn',
                                   'restore_refused', 'projection_failure', 'first_draft'])
def test_a_partial_bulk_apply_retaining_a_second_draft_keeps_each_stage_and_review_to_its_own_proof(
        h, mix, drift, monkeypatch, request):
    """An actual partial `bulk.apply` (`retained_second_draft`) and its same-key replay and receipt read. Fresh and
    current: each list names exactly each row's own target and outcome (applied, staged, applied, waiting), the
    applied issue's child keeps its plan and issues, the people sibling carries no detail, the stage restores its
    second-draft payload and the review its payload, each read deciding yes from the persisted payloads and handing
    the restored ones, the stored stamp inside, to the projection; the fresh reply names the second draft only inside
    the stage's own payload. The receipt's stamp names both server-proved drafts (the edited rota and the stage's
    bound second draft) at their exact post-write revisions and both input revisions, in its one shape, with no stage
    or review payload (the unbound review included). Then one drift on its own: inputs only, availability only, the
    first draft's revision only or the second draft's revision only (currency deferred to before exposure: the reply
    is a reread with every unproved row exactly its index and outcome and no stage, review, draft id, row or key;
    the restores of anything whose own binding did not move still decide yes, and the moved second draft's stage is
    not required to refuse before that, its restored payload agreeing with whatever it decided); the second draft's
    access (denied before restoration: the stage alone decides no and keeps no payload) or a refused restore (every
    payload empty): either way the second draft's row is unproved, exactly its index and outcome in each alias with
    no child or record, nothing anywhere names the second draft, its issue, its row or its binding, and every other
    row is exactly as the current read showed it; or a failed projection (exactly the acknowledgement). Then the
    first rota withdrawn: exactly the acknowledgement; and without the role: refused. The people row's title is
    persisted and no eligibility is written (its review only waits). No read writes, signals or changes either draft,
    the persisted stage or review, or the receipt."""
    first, second, row_ids, keys, sibling, command, private = retained_second_draft(h, mix)
    people, review = mix == 'people_and_review', None
    client, key = h.client('coordinator'), str(uuid4())
    watch = Watch(h, monkeypatch, request)
    before, second_before = durable(h, first['id']), draft_state(h, second['id'])
    title, eligible = people_writes(h, h.seed['people'][1])
    assert title != RETAINED_TITLE, title
    with watch.command(key, m.CommandReceipt.__tablename__, m.ChangeSet.__tablename__, m.AuditEvent.__tablename__,
                       m.BulkStaged.__tablename__):
        response = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
    assert response.status_code == 200, response.text
    assert 'seat_currency' not in response.text
    fresh = response.json()
    assert 'workspace_reread_required' not in fresh
    targets = [*row_ids, *([h.seed['people'][1], None] if people else [])]
    outcomes = ['changed', 'staged', *(['changed', 'waiting'] if people else [])]
    for rows in ('items', 'rows'):
        assert [row.get('target_id') for row in fresh[rows]] == targets, rows
        assert [row['result'] for row in fresh[rows]] == outcomes, rows
        (child,) = fresh[rows][0]['results']
        assert child['workspace']['id'] == first['id'] and 'plan' in child and 'issues' in child, rows
        assert not fresh[rows][1].get('results'), rows
        if people:
            (plain,) = fresh[rows][2]['results']
            assert 'plan' not in plain and not isinstance(plain.get('workspace'), dict), ('No detail', rows)
            assert not fresh[rows][3].get('results'), rows
    committed(h, before, durable(h, first['id']), key, command['kind'], first['id'],
              fresh['items'][0]['results'][0]['workspace'])
    assert draft_state(h, second['id']) == second_before, 'The batch leaves the retained second draft as it was'
    assert keys[0] not in durable(h, first['id'])['state'][3] and sibling in durable(h, first['id'])['state'][3]
    assert people_writes(h, h.seed['people'][1]) == (RETAINED_TITLE if people else title, eligible), (
        'The people row\'s title as persisted, and no eligibility written')
    staged_id = fresh['staged']['id']
    persisted = stage_payload(h, staged_id)
    assert [item['target_id'] for item in persisted['items']] == [row_ids[1]]
    (binding,) = bindings(persisted)
    assert (binding.get('workspace_id'), binding.get('revision'), binding.get('issue_key')) == (
        second['id'], second['revision'], keys[1])
    restorable, payloads = [persisted], [fresh['staged']['payload']]
    if people:
        (review,) = fresh['reviews']
        assert (review['status'], review['review_role']) == ('waiting', 'credentialer'), review
        reviewed = stage_payload(h, review['id'])
        assert not bindings(reviewed) and [item['payload']['person_id'] for item in reviewed['items']] == [
            h.seed['people'][2]]
        restorable.append(reviewed)
        payloads.append(review['payload'])
    else:
        assert not fresh.get('reviews'), fresh.get('reviews')
    assert all(payloads), 'The owner got every payload with the fresh reply'
    assert second['id'] not in outside_stage_payload(fresh), 'Only in its own stage payload'
    kept = kept_stamp(h, key, {first['id']: revision(h, first['id']), second['id']: revision(h, second['id'])},
                      currency(h), restorable)
    assert revision(h, second['id']) == second['revision'], 'The second draft is stamped as the batch left it'
    assert [row['id'] for row in [kept['staged'], *kept.get('reviews', [])]] == [
        row['id'] for row in [fresh['staged'], *fresh.get('reviews', [])]]

    def unchanged():
        assert [stage_payload(h, row['id']) for row in [fresh['staged'], *fresh.get('reviews', [])]] == restorable
        assert stored(h, key) == kept, 'The stored receipt is unchanged'

    def shown(body):
        return [row['payload'] for row in [body['staged'], *body.get('reviews', [])]]

    seen, current_reads = observe(monkeypatch), []
    for status, body, text in replies(h, watch, client, key, command, first['id'], seen=seen):
        assert status == 200, text
        assert 'workspace_reread_required' not in body and shown(body) == payloads
        for rows in ('items', 'rows'):
            assert [row.get('target_id') for row in body[rows]] == targets, rows
            assert [row['result'] for row in body[rows]] == outcomes, rows
            (reply,) = body[rows][0]['results']
            expected = fresh[rows][0]['results'][0]
            assert (reply['plan'], reply['issues']) == (expected['plan'], expected['issues']), rows
        unchanged()
        current_reads.append(body)  # the replay's, then the receipt read's: each later read's own baseline
    assert_reads_restored(seen, restorable, True, payloads, kept['seat_currency'])

    if drift == 'input_only':
        move_inputs(h)
    elif drift == 'availability_only':
        move_availability(h)
    elif drift in ('first_draft', 'second_draft'):  # one draft's revision on its own, the other's and inputs as kept
        moved, other = (first, second) if drift == 'first_draft' else (second, first)
        inputs, other_revision = currency(h), revision(h, other['id'])
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, moved['id']).revision += 1
        assert (currency(h), revision(h, other['id'])) == (inputs, other_revision), 'Only one draft moved'
    elif drift == 'second_withdrawn':
        withdraw_rota(h, second['id'])
    elif drift == 'restore_refused':
        seen = observe(monkeypatch, decide=lambda db, actor, payload: False)
    else:
        def failing(db, actor, result):
            seen['restored'].append(deepcopy(result))
            raise RuntimeError('Synthetic projection failure')
        monkeypatch.setattr(planning, 'seat_projections', failing)
    second_settled = draft_state(h, second['id'])
    seen['reads'].clear()
    for position, (status, body, text) in enumerate(replies(h, watch, client, key, command, first['id'], seen=seen)):
        assert status == 200, text
        if drift in ('input_only', 'availability_only', 'first_draft', 'second_draft'):
            assert body['counts'] == fresh['counts'] and body['batch_id'] == fresh['batch_id']
            assert not {'staged', 'reviews'} & body.keys(), set(body)
            assert_stale_bulk(body, fresh, private, h, [None] * len(targets))
            assert_merged_undo(body, fresh)
        elif drift == 'projection_failure':
            workspace = fresh.get('workspace') or {}
            assert body == {'workspace': {k: workspace[k] for k in ACKNOWLEDGED if k in workspace}, **REREAD}
            assert_private_free(h, text, private)
        else:  # the first rota's detail stays current; only the stage (or every restore) is refused
            assert 'workspace_reread_required' not in body
            assert body['staged']['id'] == staged_id and body['staged']['payload'] == {}, body['staged']
            assert [row['id'] for row in body.get('reviews', [])] == [row['id'] for row in fresh.get('reviews', [])]
            assert shown(body) == ([{}, {}] if drift == 'restore_refused' and people else
                                   [{}] if drift == 'restore_refused' else [{}, *payloads[1:]])
            baseline = current_reads[position]
            for rows in ('items', 'rows'):
                assert [row['result'] for row in body[rows]] == outcomes, rows
                (reply,) = body[rows][0]['results']
                expected = fresh[rows][0]['results'][0]
                assert (reply['plan'], reply['issues']) == (expected['plan'], expected['issues']), rows
                assert reply['workspace'] == expected['workspace'], rows
                # Each alias on its own: the second draft's row, unproved once its stage is refused (by access or by
                # the restore itself), is exactly its index and outcome (no target, child, record or count); every
                # other row is exactly as this read showed it while current, nothing injected or dropped.
                assert len(body[rows]) == len(baseline[rows]), rows
                for index, row in enumerate(body[rows]):
                    if index == 1:
                        assert row == {'index': fresh[rows][1]['index'], 'result': fresh[rows][1]['result']}, (
                            rows, row)
                    else:
                        assert row == baseline[rows][index], (rows, index)
            # Nothing of the second draft's stage anywhere in the whole serialization: its draft, issue, row or
            # binding.
            for value in (second['id'], keys[1], row_ids[1], SOURCE,
                          *(binding[field] for field in ('workspace_id', 'issue_key'))):
                assert value not in text, value
        assert draft_state(h, second['id']) == second_settled, 'The read leaves the second draft as it was'
        unchanged()
    # Every restored payload handed on agrees with that read's own decision: a yes its payload, a no empty.
    if drift in ('input_only', 'availability_only', 'first_draft', 'projection_failure'):
        assert_reads_restored(seen, restorable, True, payloads, kept['seat_currency'])
    elif drift == 'second_draft':  # deferred currency: the moved draft's stage need not refuse before exposure
        assert_reads_restored(seen, restorable, [None, *([True] if people else [])], payloads, kept['seat_currency'])
    elif drift == 'restore_refused':
        assert_reads_restored(seen, restorable, False, payloads, kept['seat_currency'])
    else:  # access lost: denied before restoration, the stage alone
        assert_reads_restored(seen, restorable, [False, *([True] if people else [])], payloads, kept['seat_currency'])

    workspace = fresh.get('workspace') or {}
    acknowledgement = {'workspace': {k: workspace[k] for k in ACKNOWLEDGED if k in workspace}, **REREAD}
    withdraw_rota(h, first['id'])
    for status, body, text in replies(h, watch, client, key, command, first['id']):
        assert status == 200, text
        assert body == acknowledgement
        assert_private_free(h, text, private)
        unchanged()

    revoke_planning(h)
    refused(h, watch, client, key, command, first['id'], private)
    unchanged()


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('drift', ['input_only', 'availability_only', 'first_draft', 'second_draft'])
def test_a_partial_bulk_apply_with_no_executed_detail_keeps_its_stage_to_both_drafts_proof(
        h, drift, monkeypatch, request):
    """An actual partial `bulk.apply` whose only executed row carries no detail (`retained_second_draft`,
    `no_detail`: a person's title edited, the first rota's and the second draft's issues both kept staged, each bound
    by the server to its own draft). Its receipt is stamped as a detailed one is: both server-proved drafts at their
    exact post-write revisions and both input revisions, in its one shape, with no payload copy. Current, each read
    restores the stage from the persisted payload and hands it, the stored stamp inside, to the projection, and keeps
    each row's target and outcome. Then one drift on its own (either input, the first draft only or the second only):
    each read is a reread before any exposure, every row exactly its index and outcome, with no stage, binding, draft
    id, row, key, person or sentinel; a stage whose own draft did not move still restores, one whose draft moved
    need not refuse first, its restored payload agreeing with whatever it decided. The fresh reply and each current
    replay and receipt read name each draft inside their stage's own payload and nowhere else; each stale read's whole
    serialization names neither draft nor the retained title. The person's title is persisted and no eligibility is
    written. The persisted stage, both drafts and the receipt never change."""
    first, second, row_ids, keys, _, command, private = retained_second_draft(h, 'no_detail')
    client, key = h.client('coordinator'), str(uuid4())
    watch = Watch(h, monkeypatch, request)
    drafts = {rota['id']: draft_state(h, rota['id']) for rota in (first, second)}
    title, eligible = people_writes(h, h.seed['people'][1])
    assert title != RETAINED_TITLE, title
    with watch.command(key, m.CommandReceipt.__tablename__, m.BulkStaged.__tablename__):
        response = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
    assert response.status_code == 200, response.text
    assert 'seat_currency' not in response.text
    fresh = response.json()
    assert 'workspace_reread_required' not in fresh
    targets, outcomes = [*row_ids, h.seed['people'][1]], ['staged', 'staged', 'changed']
    for rows in ('items', 'rows'):
        assert [row.get('target_id') for row in fresh[rows]] == targets, rows
        assert [row['result'] for row in fresh[rows]] == outcomes, rows
        assert not fresh[rows][0].get('results') and not fresh[rows][1].get('results'), rows
        (plain,) = fresh[rows][2]['results']
        assert 'plan' not in plain and not isinstance(plain.get('workspace'), dict), ('No executed detail', rows)
    assert {rota: draft_state(h, rota) for rota in drafts} == drafts, 'The batch leaves both drafts as they were'
    assert people_writes(h, h.seed['people'][1]) == (RETAINED_TITLE, eligible), (
        'The person\'s title as persisted, and no eligibility written')
    staged_id = fresh['staged']['id']
    persisted = stage_payload(h, staged_id)
    assert [item['target_id'] for item in persisted['items']] == row_ids
    assert [(marker.get('workspace_id'), marker.get('revision'), marker.get('issue_key'))
            for marker in bindings(persisted)] == [(first['id'], first['revision'], keys[0]),
                                                   (second['id'], second['revision'], keys[1])], 'Bound by the server'
    assert fresh['staged']['payload'] and not fresh.get('reviews'), fresh.get('reviews')
    for draft in (first['id'], second['id']):  # no executed detail: each draft only in its own stage payload
        assert draft in json.dumps(fresh['staged']['payload']), ('Positive control: the stage names it', draft)
        assert draft not in outside_stage_payload(fresh), ('Only in its own stage payload', draft)
    assert RETAINED_TITLE in response.text, 'Positive control: the current reply carries the people row\'s title'
    kept = kept_stamp(h, key, {first['id']: revision(h, first['id']), second['id']: revision(h, second['id'])},
                      currency(h), [persisted])

    def unchanged(settled):
        assert stage_payload(h, staged_id) == persisted, 'The persisted stage survives the read'
        assert stored(h, key) == kept, 'The stored receipt is unchanged'
        assert {rota: draft_state(h, rota) for rota in drafts} == settled, 'The read leaves both drafts as they were'

    seen = observe(monkeypatch)
    for status, body, text in replies(h, watch, client, key, command, first['id'], seen=seen):
        assert status == 200, text
        assert 'workspace_reread_required' not in body
        assert body['staged']['id'] == staged_id and body['staged']['payload'] == fresh['staged']['payload']
        for rows in ('items', 'rows'):
            assert [row.get('target_id') for row in body[rows]] == targets, rows
            assert [row['result'] for row in body[rows]] == outcomes, rows
        for draft in (first['id'], second['id']):  # as fresh: each draft only in its own stage payload
            assert draft in json.dumps(body['staged']['payload']), ('Positive control: the stage names it', draft)
            assert draft not in outside_stage_payload(body), ('Only in its own stage payload', draft)
        unchanged(drafts)
    assert_reads_restored(seen, [persisted], True, [fresh['staged']['payload']], kept['seat_currency'])

    if drift == 'input_only':
        move_inputs(h)
    elif drift == 'availability_only':
        move_availability(h)
    else:
        moved, other = (first, second) if drift == 'first_draft' else (second, first)
        inputs, other_revision = currency(h), revision(h, other['id'])
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, moved['id']).revision += 1
        assert (currency(h), revision(h, other['id'])) == (inputs, other_revision), 'Only one draft moved'
    settled = {rota: draft_state(h, rota) for rota in drafts}
    seen['reads'].clear()
    for status, body, text in replies(h, watch, client, key, command, first['id'], seen=seen):
        assert status == 200, text
        assert body['counts'] == fresh['counts'] and body['batch_id'] == fresh['batch_id']
        assert not {'staged', 'reviews'} & body.keys(), set(body)
        assert_stale_bulk(body, fresh, private, h, [None] * len(targets))
        assert_merged_undo(body, fresh)
        # The entire serialization names neither draft (no executed detail merged any rota) nor the retained title.
        for value in (first['id'], second['id'], RETAINED_TITLE):
            assert value not in text, value
        unchanged(settled)
    # A moved draft's stage may decide either way before the reread, but what it hands on agrees with its decision.
    assert_reads_restored(seen, [persisted], True if drift in ('input_only', 'availability_only') else None,
                          [fresh['staged']['payload']], kept['seat_currency'])


def stamping(h, monkeypatch, request):
    """Each stamp's window, at the boundaries the bus and the projection already cross: from naming the rotas
    (`planning.seat_workspaces`) to the stamp itself (`planning.seat_currency`), the SELECTs per table emitted in
    between and exactly which rotas it stamped (every id as stamped, sorted). The writer's rotas may already sit in its
    identity map (no SELECT), so the window counts what reaches the database, and `rotas` proves which rotas the stamp
    covered. Each stage or review restore check (`planning.staged_drafts_current`, looked up at call time) is a window
    of its own, in call order: the drafts its payload is bound to, its SELECT statements and their tables, and its
    decision. A naming while a window is still open (which would reset its counts) and a stamp no naming opened are
    each recorded in `faults`, never silently dropped; `state['open']` stays set while a naming has no stamp yet.
    Each window keeps both the ids the naming returned (`named`, exactly as returned) and the ids it stamped
    (`rotas`). Every SELECT reading the staged table is kept in `loads` as the text values it was bound to, so a load
    of a kept stage or review row is proved by its own id, independently of any count."""
    windows, checks, faults, loads, state = [], [], [], [], {'open': None, 'check': None}
    names, stamp, restore = planning.seat_workspaces, planning.seat_currency, planning.staged_drafts_current

    def named(result):
        if state['open'] is not None:
            faults.append(('A naming reset an open stamp window', dict(state['open'])))
        opened = state['open'] = {'selects': {}, 'named': None}
        value = names(result)
        opened['named'] = None if value is None else list(value)
        return value

    def stamped(db, actor, workspaces):
        opened = state['open']
        value = stamp(db, actor, workspaces)
        if opened is None:
            faults.append(('A stamp no naming opened', sorted(workspace.id for workspace in workspaces)))
        else:
            # Every id as stamped, duplicates kept, so an exact comparison also proves each draft is stamped once.
            windows.append({'selects': opened['selects'], 'named': opened['named'],
                            'rotas': sorted(workspace.id for workspace in workspaces)})
        state['open'] = None
        return value

    def checked(db, actor, payload):
        state['check'] = {'statements': 0, 'selects': {}}
        decided = restore(db, actor, payload)
        drafts = sorted({marker.get('workspace_id') for marker in bindings(payload) if isinstance(marker, dict)} - {None})
        checks.append({**state['check'], 'drafts': drafts, 'decided': decided})
        state['check'] = None
        return decided

    def count(conn, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith(('SELECT', 'WITH')):
            return
        tables = set(SELECTED.findall(statement))
        if m.BulkStaged.__tablename__ in tables:
            values = (parameters.values() if isinstance(parameters, dict) else
                      parameters if isinstance(parameters, (list, tuple)) else ())
            loads.append(frozenset(value for value in values if isinstance(value, str)))
        if state['check'] is not None:
            state['check']['statements'] += 1
            for table in tables:
                state['check']['selects'][table] = state['check']['selects'].get(table, 0) + 1
        if state['open'] is not None:
            for table in tables:
                state['open']['selects'][table] = state['open']['selects'].get(table, 0) + 1
    monkeypatch.setattr(planning, 'seat_workspaces', named)
    monkeypatch.setattr(planning, 'seat_currency', stamped)
    monkeypatch.setattr(planning, 'staged_drafts_current', checked)
    event.listen(h.app.state.engine, 'before_cursor_execute', count)
    request.addfinalizer(lambda: event.remove(h.app.state.engine, 'before_cursor_execute', count))
    return windows, checks, faults, loads, state


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_writer_stamping_replay_and_receipt_reads_stay_bounded_across_rows_stages_reviews_and_drafts(
        h, monkeypatch, request):
    """Two actual bulk changes by one coordinator: a large one (`retained_second_draft`, four rows over two drafts,
    a stage bound to the second draft and an unbound review) and then a small one (the first rota's other issue and a
    person's title: two rows, one draft, no stage or review; its people row makes the batched people redaction run
    for both changes alike). Every stamp window is inspected by the exact drafts its naming returned and the exact
    distinct drafts it stamped: on the command, the writer's and then the fresh reply's projection; on each replay and
    on the receipt read, exactly one; each naming and stamping both drafts for the large change and the first alone
    for the small one, and each receipt keeps exactly that stamp. No naming ever resets an open window, no stamp goes
    unmatched, and no naming is left without its stamp. The writer runs the same SELECTs for two drafts as for one,
    reading the rotas and the organisation at most once each (none when its identity map already holds them); the
    fresh projection's and each read's stamp windows are
    the same for both changes, each reading the rotas in exactly one SELECT. Each read checks each kept stage or
    review row exactly once, in order, each deciding yes: the bound stage in exactly one SELECT, reading the rotas
    once, the unbound review in none; the small change keeps none and checks none. Growth is only what the kept rows
    explain: beyond the small change, a read of the large one runs on each table at most its checks' own SELECTs plus,
    on the staged table, the loads proved one by one (each kept row's own id bound exactly once,
    `bulk_staged.receipt_reply`; the small change loads none of them); no fixed extra on any table.
    ponytail: two cardinalities only (no kept row, then one stage and one review); a third point needs a second
    retained batch, which `retained_second_draft` cannot build twice in one test (its forged-choice precondition).
    Upgrade path: let it take a stage and review width and measure 0, 1 and 2+ kept rows against one bound."""
    first, second, _, _, sibling, large, _ = retained_second_draft(h, 'people_and_review')
    client = h.client('coordinator')
    windows, checks, faults, loads, state = stamping(h, monkeypatch, request)
    drafts = {'large': sorted([first['id'], second['id']]), 'small': [first['id']]}
    measured, kept_rows, kept_ids = {}, {}, {}
    for name in ('large', 'small'):
        if name == 'small':
            current = revision(h, first['id'])
            person = next(row for row in h.get('coordinator', '/api/catalogues')['people']
                          if row['id'] == h.seed['people'][1])
            command = {'kind': 'bulk.apply', 'payload': {'reason': BULK_REASON, 'items': [
                {'target_id': str(uuid5(NAMESPACE_URL, first['id'] + sibling)), 'expected_revision': current,
                 'changes': [{'item_kind': 'issues.resolve', 'payload': {'action': 'remove'}}]},
                {'item_kind': 'catalogue.update', 'target_id': person['id'], 'expected_revision': person['revision'],
                 'payload': {'catalogue': 'people'},
                 'changes': [{'field': 'title', 'value': 'Synthetic small title'}]}]}}
        else:
            command = large
        key = str(uuid4())
        windows.clear()
        response = client.post('/api/commands', headers={'idempotency-key': key}, json=command)
        assert response.status_code == 200, response.text
        assert not faults and state['open'] is None, (name, faults, state)
        # Every window on the command, not only the first: the writer's stamp, then the fresh reply's projection,
        # each naming exactly the drafts it then stamped.
        assert [window['named'] for window in windows] == [drafts[name], drafts[name]], (name, windows)
        assert [window['rotas'] for window in windows] == [drafts[name], drafts[name]], (name, windows)
        writer, fresh = windows
        body = response.json()
        kept_ids[name] = [row['id'] for row in [body.get('staged'), *(body.get('reviews') or [])]
                          if isinstance(row, dict)]
        kept_rows[name] = len(kept_ids[name])
        kept_stamp(h, key, {rota: revision(h, rota) for rota in drafts[name]}, currency(h))
        reads = {}
        for read in ('replay', 'receipt'):
            windows.clear()
            checks.clear()
            loads.clear()
            with selects(h) as counts:
                reply = (client.post('/api/commands', headers={'idempotency-key': key}, json=command)
                         if read == 'replay' else client.get(f'/api/commands/{key}'))
            assert reply.status_code == 200, reply.text
            assert not faults and state['open'] is None, (name, read, faults, state)
            assert [window['named'] for window in windows] == [drafts[name]], (name, read, windows)
            assert [window['rotas'] for window in windows] == [drafts[name]], (name, read, windows)
            assert len(checks) == kept_rows[name], (name, read, 'Each kept row checked once', checks)
            # Each kept row loaded exactly once, proved by its own id among the staged table's bound values; the
            # small change keeps none and loads none of the large change's rows.
            per_row = [sum(row_id in values for values in loads) for row_id in kept_ids[name]]
            assert per_row == [1] * kept_rows[name], (name, read, loads)
            if name == 'small':
                assert not [values for values in loads if values & set(kept_ids['large'])], (read, loads)
            staged_loads = sum(1 for values in loads if values & set(kept_ids[name]))
            if name == 'large':  # the bound stage, then the unbound review, each on its own, each a yes
                assert [check['drafts'] for check in checks] == [[second['id']], []], (read, checks)
                assert [check['statements'] for check in checks] == [1, 0], (read, checks)
                assert [check['decided'] for check in checks] == [True, True], (read, checks)
                assert checks[0]['selects'].get(m.Workspace.__tablename__) == 1, (read, checks)
            reads[read] = {'all': dict(counts), 'stamp': windows[0]['selects'],
                           'checks': [dict(check['selects']) for check in checks], 'loads': staged_loads}
        measured[name] = {'writer': writer['selects'], 'fresh': fresh['selects'], **reads}
    assert (kept_rows['large'], kept_rows['small']) == (2, 0), kept_rows
    assert measured['large']['writer'] == measured['small']['writer'], measured
    for table in (m.Workspace.__tablename__, m.Organisation.__tablename__):
        assert measured['large']['writer'].get(table, 0) <= 1, (table, measured)
    assert measured['large']['fresh'] == measured['small']['fresh'], measured
    assert measured['large']['fresh'].get(m.Workspace.__tablename__) == 1, measured
    for read in ('replay', 'receipt'):
        large_read, small_read = measured['large'][read], measured['small'][read]
        assert large_read['stamp'] == small_read['stamp'], (read, measured)
        assert large_read['stamp'].get(m.Workspace.__tablename__) == 1, (read, measured)
        # The staged-table growth allowed is exactly the loads proved by kept-row id above (two here, none small).
        assert (large_read['loads'], small_read['loads']) == (kept_rows['large'], 0), (read, measured)
        for table in set(large_read['all']) | set(small_read['all']):
            checked = sum(check.get(table, 0) for check in large_read['checks'])
            loaded = large_read['loads'] - small_read['loads'] if table == m.BulkStaged.__tablename__ else 0
            assert large_read['all'].get(table, 0) <= small_read['all'].get(table, 0) + checked + loaded, (
                read, table, measured)

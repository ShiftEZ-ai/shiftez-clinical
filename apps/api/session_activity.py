"""Durable foreground activity, independent of session and application writers."""
from contextlib import closing
from sqlite3 import Error as SQLiteError, SQLITE_BUSY, SQLITE_LOCKED

from sqlalchemy import MetaData, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateTable

from .db import DatabaseWriteTimeout, sqlite_no_busy_wait
from .models import DefinitionHistory, Session, SessionActivity


# SQLite's BEGIN IMMEDIATE locks every attached writable database. Attach only on demand,
# and detach before that statement so application writers never reserve the activity writer.
local = SessionActivity.to_metadata(MetaData(), schema='activity_store')
POLICY_HISTORY = 'department_sessions'
POLICY_LOCK_NAMESPACE = 1891276801
ADMISSION_LOCK_NAMESPACE = 1891276802


def _storage_failure(error):
    safe = SQLiteError('Session activity storage failure')
    safe.sqlite_errorcode = getattr(error, 'sqlite_errorcode', 0)
    return OperationalError(None, None, safe)


def _attach(raw):
    try:
        with closing(raw.execute('PRAGMA database_list')) as cursor:
            database = cursor.fetchone()[2]
        if not database:
            return False
        with closing(raw.execute('ATTACH DATABASE ? AS activity_store', (database + '.activity.sqlite',))):
            return True
    except SQLiteError as error:
        raise _storage_failure(error) from None


def initialize_sqlite(raw, dialect):
    if not _attach(raw):
        return
    try:
        try:
            with closing(raw.execute('PRAGMA activity_store.journal_mode')) as cursor:
                wal = cursor.fetchone()[0] == 'wal'
            if not wal:
                with closing(raw.execute('PRAGMA activity_store.journal_mode=WAL')) as cursor:
                    if cursor.fetchone()[0] != 'wal':
                        raise SQLiteError('WAL mode is required')
            with closing(raw.execute("SELECT 1 FROM activity_store.sqlite_master WHERE name = 'session_activity'")) as cursor:
                initialized = cursor.fetchone() is not None
            if not initialized:
                with closing(raw.execute(str(CreateTable(local, if_not_exists=True).compile(dialect=dialect)))):
                    pass
        finally:
            with closing(raw.execute('DETACH DATABASE activity_store')):
                pass
    except SQLiteError as error:
        raise _storage_failure(error) from None


def detach_before_write(connection):
    if connection.info.get('session_activity_attached'):
        try:
            connection.connection.driver_connection.execute('DETACH DATABASE activity_store').close()
        except SQLiteError as error:
            raise _storage_failure(error) from None
        connection.info.pop('session_activity_attached')


def table(connection):
    if connection.dialect.name != 'sqlite':
        return SessionActivity
    if connection.info.get('session_activity_attached'):
        return local
    if not _attach(connection.connection.driver_connection):
        return SessionActivity  # A private in-memory database has no peer processes.
    connection.info['session_activity_attached'] = True
    return local


def load(connection, session_id):
    records = table(connection)
    return connection.execute(select(records).where(records.c.session_id == session_id)).first()


def policy_history(department_id):
    return (DefinitionHistory.department_id == department_id, DefinitionHistory.kind == POLICY_HISTORY,
            DefinitionHistory.object_id == department_id)


def current_policy(db, department_id, through_revision=None):
    query = select(func.max(DefinitionHistory.object_revision)).where(*policy_history(department_id))
    if through_revision is not None:
        query = query.where(DefinitionHistory.object_revision <= through_revision)
    return db.scalar(query) or 0


def lock_policy(connection, department_id, *, changing=False):
    if connection.dialect.name == 'postgresql':
        lock = func.pg_advisory_xact_lock if changing else func.pg_advisory_xact_lock_shared
        connection.execute(select(lock(POLICY_LOCK_NAMESPACE, func.hashtext(department_id)))).close()
    else:
        # Reserve the companion's writer without changing a row, until the primary policy commits.
        records = table(connection)
        connection.execute(update(records).where(records.c.session_id.is_(None))
                           .values(policy_revision=records.c.policy_revision)).close()


def lock_admission(connection, department_id, session_id):
    if table(connection) is local and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('PRAGMA activity_store.synchronous=FULL').close()
    lock_policy(connection, department_id)
    if connection.dialect.name == 'postgresql':
        lock = func.pg_advisory_xact_lock(ADMISSION_LOCK_NAMESPACE, func.hashtext(session_id))
        connection.execute(select(lock)).close()


def lock_idle_check(connection, department_id, session_id):
    """Order an idle check with admission and policy changes without recording activity."""
    if connection.dialect.name == 'postgresql':
        policy = func.pg_try_advisory_xact_lock_shared(POLICY_LOCK_NAMESPACE, func.hashtext(department_id))
        admission = func.pg_try_advisory_xact_lock(ADMISSION_LOCK_NAMESPACE, func.hashtext(session_id))
        if not connection.scalar(select(policy)) or not connection.scalar(select(admission)):
            raise DatabaseWriteTimeout()
    else:
        try:
            with sqlite_no_busy_wait(connection):
                lock_policy(connection, department_id)
        except OperationalError as error:
            code = (getattr(error.orig, 'sqlite_errorcode', 0) or 0) & 0xff
            if code in {SQLITE_BUSY, SQLITE_LOCKED}:
                raise DatabaseWriteTimeout() from None
            raise


def publish(connection, session_id, policy_revision, last_active_at, expires_at):
    records = table(connection)
    insert = sqlite_insert if connection.dialect.name == 'sqlite' else postgres_insert
    statement = insert(records).values(session_id=session_id, policy_revision=policy_revision,
                                      last_active_at=last_active_at, expires_at=expires_at)
    connection.execute(statement.on_conflict_do_update(index_elements=[records.c.session_id], set_={
        'policy_revision': statement.excluded.policy_revision,
        'last_active_at': statement.excluded.last_active_at,
        'expires_at': statement.excluded.expires_at,
    }, where=or_(records.c.policy_revision < policy_revision,
                 (records.c.policy_revision == policy_revision) & (records.c.last_active_at < last_active_at))))


def prune_orphans(db, batch):
    records = table(db.connection())
    orphans = select(records.c.session_id).where(~select(Session.id).where(Session.id == records.c.session_id).exists())
    return db.execute(delete(records).where(records.c.session_id.in_(orphans.order_by(records.c.session_id).limit(batch)))).rowcount

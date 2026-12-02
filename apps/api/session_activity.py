"""Durable foreground activity, independent of session and application writers."""
from contextlib import closing
from sqlite3 import Error as SQLiteError

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.schema import CreateTable

from .db import DatabaseWriteTimeout
from .models import DefinitionHistory, Session


activity = Table('session_activity', MetaData(),
    Column('session_id', String(36), primary_key=True),
    Column('policy_revision', Integer, nullable=False),
    Column('last_active_at', DateTime(timezone=True), nullable=False),
    Column('expires_at', DateTime(timezone=True)))

# SQLite's BEGIN IMMEDIATE locks every attached writable database. Attach only on demand,
# and detach before that statement so application writers never reserve the activity writer.
local = activity.to_metadata(MetaData(), schema='activity_store')
POLICY_HISTORY = 'department_sessions'
POLICY_LOCK_NAMESPACE = 1891276801


def _attach(raw):
    try:
        with closing(raw.execute('PRAGMA database_list')) as cursor:
            database = cursor.fetchone()[2]
        if not database:
            return False
        with closing(raw.execute('ATTACH DATABASE ? AS activity_store', (database + '.activity.sqlite',))):
            return True
    except SQLiteError:
        raise DatabaseWriteTimeout() from None


def initialize_sqlite(raw, dialect):
    if not _attach(raw):
        return
    try:
        with closing(raw.execute('PRAGMA activity_store.journal_mode')) as cursor:
            wal = cursor.fetchone()[0] == 'wal'
        if not wal:
            with closing(raw.execute('PRAGMA activity_store.journal_mode=WAL')) as cursor:
                if cursor.fetchone()[0] != 'wal':
                    raise DatabaseWriteTimeout()
        with closing(raw.execute("SELECT 1 FROM activity_store.sqlite_master WHERE name = 'session_activity'")) as cursor:
            initialized = cursor.fetchone() is not None
        if not initialized:
            with closing(raw.execute(str(CreateTable(local, if_not_exists=True).compile(dialect=dialect)))):
                pass
    except SQLiteError:
        raise DatabaseWriteTimeout() from None
    finally:
        with closing(raw.execute('DETACH DATABASE activity_store')):
            pass


def detach_before_write(connection):
    if connection.info.get('session_activity_attached'):
        with closing(connection.connection.driver_connection.execute('DETACH DATABASE activity_store')):
            pass
        connection.info.pop('session_activity_attached')


def table(connection):
    if connection.dialect.name != 'sqlite':
        return activity
    if connection.info.get('session_activity_attached'):
        return local
    if not _attach(connection.connection.driver_connection):
        return activity  # A private in-memory database has no peer processes.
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
        key = func.hashtextextended(department_id, POLICY_LOCK_NAMESPACE)
        lock = func.pg_advisory_xact_lock if changing else func.pg_advisory_xact_lock_shared
        connection.execute(select(lock(key))).close()
    else:
        # Reserve the companion's writer without changing a row, until the primary policy commits.
        records = table(connection)
        connection.execute(update(records).where(records.c.session_id.is_(None))
                           .values(policy_revision=records.c.policy_revision)).close()


def publish(connection, session_id, policy_revision, last_active_at, expires_at, *, department_id):
    records = table(connection)
    is_sqlite = connection.dialect.name == 'sqlite'
    if records is local and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('PRAGMA activity_store.synchronous=FULL').close()
    lock_policy(connection, department_id)
    if current_policy(connection, department_id) != policy_revision:
        return False
    insert = sqlite_insert if is_sqlite else postgres_insert
    statement = insert(records).values(session_id=session_id, policy_revision=policy_revision,
                                      last_active_at=last_active_at, expires_at=expires_at)
    connection.execute(statement.on_conflict_do_update(index_elements=[records.c.session_id], set_={
        'policy_revision': statement.excluded.policy_revision,
        'last_active_at': statement.excluded.last_active_at,
        'expires_at': statement.excluded.expires_at,
    }, where=or_(records.c.policy_revision < policy_revision,
                 (records.c.policy_revision == policy_revision) & (records.c.last_active_at < last_active_at))))
    return True


def prune_orphans(db, batch):
    records = table(db.connection())
    orphans = select(records.c.session_id).where(~select(Session.id).where(Session.id == records.c.session_id).exists())
    return db.execute(delete(records).where(records.c.session_id.in_(orphans.order_by(records.c.session_id).limit(batch)))).rowcount

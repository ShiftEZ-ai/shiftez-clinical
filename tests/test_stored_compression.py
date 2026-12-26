"""Large stored values use the faster compression where the server has it, and are read whichever way they were stored."""
import pytest
from sqlalchemy import create_engine, make_url, text

from apps.api.db import make_engine, transaction

pytestmark = pytest.mark.postgres

# As repetitive as a rota's stored check, and large enough to be compressed.
VALUE = '{"rows": [' + ', '.join(f'{{"id": "synthetic-{n}", "state": "open", "places": 2}}' for n in range(400)) + ']}'
METHOD = text("SELECT current_setting('default_toast_compression', true)")
OWN_CHOICE = 'default_toast_compression=pglz'
STORED = text('SELECT id, value::text, pg_column_compression(value) FROM stored_values ORDER BY id')


@pytest.fixture
def engines(postgres_worker_url):
    made = []

    def make(option=None):
        url = make_url(postgres_worker_url)
        if option:
            url = url.update_query_dict({'options': f'-c {option}'}, append=True)
        made.append(make_engine(url.render_as_string(hide_password=False)))
        return made[-1]

    yield make
    for engine in made:
        engine.dispose()


def usual(engine):
    """lz4 where this server was built with it, and otherwise what the server uses by itself."""
    with engine.connect() as db:
        listed, own = db.execute(text(
            "SELECT enumvals, boot_val FROM pg_settings WHERE name = 'default_toast_compression'")).one()
    return 'lz4' if 'lz4' in listed else own


def test_every_connection_uses_the_faster_method_if_the_server_has_it(engines):
    engine = engines()
    expected = usual(engine)
    with engine.connect() as first, engine.connect() as second:
        assert [db.scalar(METHOD) for db in (first, second)] == [expected] * 2
        first.rollback()
        assert first.scalar(METHOD) == expected  # it belongs to the connection, not to one transaction


def test_the_method_belongs_to_our_connection_alone(engines, postgres_worker_url):
    """Nothing is stored for the server, the database or a role, and a connection beside ours keeps the server's own."""
    engine = engines()
    plain = create_engine(postgres_worker_url)
    try:
        with plain.connect() as before:
            own = before.scalar(METHOD)
            with engine.connect() as ours, plain.connect() as after:
                assert ours.scalar(METHOD) == usual(engine)
                assert ours.scalar(text('SELECT current_user')) == after.scalar(text('SELECT current_user'))
                assert before.scalar(METHOD) == after.scalar(METHOD) == own
                kept = ("SELECT count(*) FROM pg_db_role_setting WHERE setconfig::text LIKE '%default_toast_compression%' AND "
                        "setdatabase IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))")
                assert ours.scalar(text(kept)) == 0
                assert ours.scalar(text("SELECT source FROM pg_settings WHERE name = 'default_toast_compression'")) in ('session', 'default')
        engine.dispose()
        with plain.connect() as later:
            assert later.scalar(METHOD) == own
    finally:
        plain.dispose()


def test_a_method_chosen_for_the_connection_stays(engines):
    with engines(OWN_CHOICE).connect() as db:
        assert db.scalar(METHOD) == 'pglz'
        assert db.scalar(text("SELECT current_setting('lock_timeout')")) != '0'


@pytest.mark.parametrize('owner', ['DATABASE {database}', 'ROLE {role} IN DATABASE {database}'], ids=['database', 'role'])
def test_a_method_an_operator_chose_for_the_database_or_a_role_stays(engines, postgres_worker_url, owner):
    # Only in this worker's own database: no other test connects to it meanwhile.
    plain = create_engine(postgres_worker_url, isolation_level='AUTOCOMMIT')
    try:
        with plain.connect() as db:
            quote = plain.dialect.identifier_preparer.quote_identifier
            target = owner.format(database=quote(db.scalar(text('SELECT current_database()'))), role=quote(db.scalar(text('SELECT current_user'))))
            db.execute(text(f"ALTER {target} SET default_toast_compression = 'pglz'"))
            try:
                with engines().connect() as ours:
                    assert ours.scalar(METHOD) == 'pglz'
                    assert ours.scalar(text("SELECT source FROM pg_settings WHERE name = 'default_toast_compression'")).startswith('database')
            finally:
                db.execute(text(f'ALTER {target} RESET default_toast_compression'))
        engine = engines()
        with engine.connect() as ours:
            assert ours.scalar(METHOD) == usual(engine)
    finally:
        plain.dispose()


def test_a_server_that_does_not_offer_lz4_is_left_alone(engines, postgres_worker_url):
    """The same server, whose list of settings names no lz4: our view of that name is found before the server's own."""
    plain = create_engine(postgres_worker_url)
    try:
        with plain.begin() as db:
            db.execute(text('CREATE SCHEMA without_lz4'))
            db.execute(text("CREATE VIEW without_lz4.pg_settings AS SELECT name, setting, source, "
                            "array_remove(enumvals, 'lz4') AS enumvals FROM pg_catalog.pg_settings"))
            own = db.scalar(METHOD)
        with engines('search_path=without_lz4,pg_catalog').connect() as ours:
            assert 'lz4' not in ours.scalar(text("SELECT enumvals FROM pg_settings WHERE name = 'default_toast_compression'"))
            assert ours.scalar(METHOD) == own
            # The settings beside it are in force, so the connection was set up to its end.
            assert ours.scalar(text("SELECT current_setting('lock_timeout')")) != '0'
    finally:
        with plain.begin() as db:
            db.execute(text('DROP SCHEMA IF EXISTS without_lz4 CASCADE'))
        plain.dispose()


def test_values_stored_either_way_are_read_and_written_side_by_side(engines):
    now, before = engines(), engines(OWN_CHOICE)
    expected = usual(now)
    write = text('INSERT INTO stored_values VALUES (:id, CAST(:value AS json))')
    try:
        with transaction(before, write=True) as db:
            db.execute(text('CREATE TABLE stored_values (id int PRIMARY KEY, value json)'))
            db.execute(write, [{'id': 1, 'value': VALUE}, {'id': 2, 'value': VALUE}])
        with transaction(now, write=True) as db:
            db.execute(write, {'id': 3, 'value': VALUE})
            db.execute(text('UPDATE stored_values SET value = CAST(:value AS json) WHERE id = 2'), {'value': VALUE})
        # An older version still sets nothing: it reads what this one wrote, and may write it again.
        for engine in (now, before):
            with engine.connect() as db:
                assert db.execute(STORED).all() == [(1, VALUE, 'pglz'), (2, VALUE, expected), (3, VALUE, expected)]
        with transaction(before, write=True) as db:
            db.execute(text('UPDATE stored_values SET value = CAST(:value AS json) WHERE id = 3'), {'value': VALUE})
        with now.connect() as db:
            assert db.execute(STORED).all()[2] == (3, VALUE, 'pglz')
    finally:
        with transaction(now, write=True) as db:
            db.execute(text('DROP TABLE IF EXISTS stored_values'))

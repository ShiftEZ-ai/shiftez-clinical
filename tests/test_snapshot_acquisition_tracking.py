"""The acquired table set must be fenced by the current writer stamp."""
from contextlib import contextmanager
import re
from sqlalchemy import event, select, Table, text
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.sql.selectable import TableClause
from apps.api import models as m, snapshots
from apps.api.db import snapshot_input_listener_classes, transaction
from tests.test_fix_list_performance import backend


@contextmanager
def acquired_tables(engine):
    tables = set()

    def read(_connection, _cursor, statement, _parameters, context, _many):
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            nodes = tuple(visitors.iterate(context.compiled.statement)) if context.compiled is not None else ()
            tables.update(node.name for node in nodes if isinstance(node, TableClause))
            if not nodes or any(isinstance(node, TextClause) for node in nodes):
                tables.update(re.findall(r'\b(?:FROM|JOIN)\s+["`]?([a-z_][a-z_0-9]*)', statement, re.I))

    event.listen(engine, "before_cursor_execute", read)
    try:
        yield tables
    finally:
        event.remove(engine, "before_cursor_execute", read)


def untracked_acquisitions(tables, listeners):
    tracked = {cls.__table__.name for cls in listeners}
    # Insertion ordinals are immutable trigger output for these revision-tracked source rows.
    tracked.update(node.name for cls in listeners if issubclass(cls, m.InsertionOrdered)
                   for node in visitors.iterate(cls.seq.__clause_element__()) if isinstance(node, Table))
    owned = {m.Workspace.__table__}
    while linked := {table for table in m.Base.metadata.tables.values() if table not in owned
                    and any(key.column.table in owned for key in table.foreign_keys)}:
        owned.update(linked)
    workspace_tables = {table.name for table in owned}
    return tables - tracked - workspace_tables


def test_every_acquired_table_is_revision_tracked_or_workspace_owned(backend, request):
    h = backend
    workspace = h.shift(h.workspace())["workspace"]
    engine = h.app.state.engine
    with transaction(engine) as db:
        row = db.get(m.Workspace, workspace["id"])
        with acquired_tables(engine) as tables:
            snapshots._domain_snapshot(db, row)
            snapshots._domain_snapshot(db, row, current_scheduling=True, mandatory_rules=True)
        stamp = snapshots.currency_hint(db, row)
        org = db.get(m.Organisation, h.seed["organisation_id"])
        assert (stamp["input_revision"], stamp["availability_revision"], stamp["content_revision"]) == (
            org.input_revision, org.availability_revision, row.content_revision)
    listeners = snapshot_input_listener_classes()
    assert {spec.model for spec in snapshots.snapshot_input_specs()} == set(listeners)
    assert set(listeners.values()) == {"general", "availability"}
    assert tables, "No acquisition SQL was captured"
    assert {m.Policy.__tablename__, m.RuleSourceBinding.__tablename__,
            m.CatalogueConversion.__tablename__, m.RecordInsertion.__tablename__} <= tables
    request.node.user_properties.append(("acquired_tables", ",".join(sorted(tables))))
    untracked = untracked_acquisitions(tables, listeners)
    assert not untracked, sorted(untracked)


def test_acquisition_observer_reports_physical_tables_and_untracked_reads(backend):
    engine = backend.app.state.engine
    policy_rows = select(m.Policy.id, m.Policy.seq.label("ordinal")).cte("observed_policy_rows")
    with transaction(engine) as db:
        with acquired_tables(engine) as compiled:
            db.execute(select(policy_rows.c.id).order_by(policy_rows.c.ordinal)).all()
        with acquired_tables(engine) as raw:
            db.execute(text(f'SELECT binding.id FROM "{m.RuleSourceBinding.__tablename__}" AS binding '
                            f'JOIN "{m.CatalogueConversion.__tablename__}" AS conversion '
                            'ON conversion.id = binding.migration_proposal_id')).all()
        with acquired_tables(engine) as untracked:
            db.connection().exec_driver_sql(f'SELECT id FROM "{m.AuditEvent.__tablename__}" LIMIT 1').all()

    assert compiled == {m.Policy.__tablename__, m.RecordInsertion.__tablename__}
    assert raw == {m.RuleSourceBinding.__tablename__, m.CatalogueConversion.__tablename__}
    assert untracked_acquisitions(compiled | raw | untracked, snapshot_input_listener_classes()) == {
        m.AuditEvent.__tablename__,
    }


def test_planning_group_version_write_moves_input_revision(backend):
    from tests.test_planning_groups_drafts import group, settings
    h = backend
    settings(h)
    workspace = h.workspace()
    with transaction(h.app.state.engine) as db:
        before = snapshots.currency_hint(db, db.get(m.Workspace, workspace["id"]))
    group(h)
    with transaction(h.app.state.engine) as db:
        after = snapshots.currency_hint(db, db.get(m.Workspace, workspace["id"]))
    assert after["input_revision"] == before["input_revision"] + 1
    assert after["availability_revision"] == before["availability_revision"]

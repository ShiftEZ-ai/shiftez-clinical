"""The ownership gate detects undeclared storage and invalid parent chains."""

from contextlib import closing
import sqlite3

import pytest
from sqlalchemy import Column, ForeignKey, Integer, MetaData, Table

from packages.contracts.tenancy import ORGANISATION, PLATFORM, TABLE_OWNERS
from scripts.ci_data_ownership import source_findings, table_findings


@pytest.mark.parametrize("operation", [
    "op.create_table('shift_notes', sa.Column('id', sa.Integer(), primary_key=True))",
    "op.execute('CREATE TABLE shift_notes (id INTEGER PRIMARY KEY)')",
])
def test_a_new_migration_table_needs_an_owner(tmp_path, operation):
    (tmp_path / "revision.py").write_text(f"def upgrade():\n    {operation}\n", encoding="utf-8")
    owners = {"alembic_version": PLATFORM}
    assert table_findings(tmp_path, MetaData(), owners) == [
        "table shift_notes (revision.py): declare an owner in TABLE_OWNERS",
    ]
    assert table_findings(tmp_path, MetaData(), {**owners, "shift_notes": PLATFORM}) == []


def test_ownership_follows_required_foreign_keys_to_the_organisation(tmp_path):
    metadata = MetaData()
    Table("organisations", metadata, Column("id", Integer, primary_key=True))
    Table("notes", metadata, Column("organisation_id", ForeignKey("organisations.id"), nullable=False))
    owners = {"alembic_version": PLATFORM, "organisations": ORGANISATION}
    assert table_findings(tmp_path, metadata, {**owners, "notes": "organisations"}) == []
    assert table_findings(tmp_path, metadata, {**owners, "notes": "notes"}) == [
        "table notes: owner 'notes' must lead to an organisation without a cycle",
    ]
    assert table_findings(tmp_path, metadata, {**owners, "notes": PLATFORM}) == [
        "table notes: platform-owned table has organisation scope",
    ]


def test_migrated_tables_are_in_the_inventory(database_template):
    path, _ = database_template
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
                  if not name.startswith("sqlite_")}
    assert tables <= TABLE_OWNERS.keys()


def test_new_backend_cache_and_file_writer_need_owners(tmp_path):
    (tmp_path / "apps").mkdir()
    (tmp_path / "apps" / "store.py").write_text(
        "NOTES = {}\n\ndef save(path):\n    path.write_text('synthetic')\n", encoding="utf-8",
    )
    assert source_findings(tmp_path, {}, {}, {}) == [
        "cache apps.store.NOTES: declare an owner",
        "file writer apps.store.save: declare an owner",
    ]
    assert source_findings(tmp_path, {"notes": ORGANISATION}, {"apps.store.NOTES": "notes"},
                           {"apps.store.save": PLATFORM}) == []

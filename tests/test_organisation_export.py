"""Organisation logical export and restore isolation proof."""

from copy import deepcopy
import pytest
from sqlalchemy import Column, ForeignKey, Integer, MetaData, String, Table, create_engine, func, select, text

from apps.api.services.organisation_export import (_digest, export_organisation_bundle, restore_organisation)
from packages.contracts import tenancy


def _schema():
    metadata = MetaData()
    Table("organisations", metadata, Column("id", String, primary_key=True), Column("name", String))
    Table("departments", metadata, Column("id", String, primary_key=True),
          Column("organisation_id", ForeignKey("organisations.id"), nullable=False), Column("name", String))
    Table("people", metadata, Column("id", String, primary_key=True),
          Column("organisation_id", ForeignKey("organisations.id"), nullable=False), Column("name", String))
    Table("shifts", metadata, Column("id", String, primary_key=True),
          Column("department_id", ForeignKey("departments.id"), nullable=False), Column("label", String))
    Table("memberships", metadata, Column("id", String, primary_key=True),
          Column("department_id", ForeignKey("departments.id"), nullable=False),
          Column("person_id", ForeignKey("people.id"), nullable=False))
    Table("platform_state", metadata, Column("id", Integer, primary_key=True), Column("value", String))
    inventory = {
        "organisations": tenancy.Table(tenancy.Owner("organisation", scope="id")),
        "departments": tenancy.Table(tenancy.DIRECT),
        "people": tenancy.Table(tenancy.DIRECT),
        "shifts": tenancy.Table(tenancy.via("department_id", "departments")),
        "memberships": tenancy.Table(tenancy.via("department_id", "departments")),
        "platform_state": tenancy.Table(tenancy.platform("synthetic platform state")),
    }
    return metadata, inventory


def _reseal(bundle):
    for part in bundle["tables"].values():
        part["sha256"] = _digest(part["rows"])
    bundle["content_sha256"] = _digest({"organisation_id": bundle["organisation_id"],
                                        "tables": bundle["tables"], "files": bundle["files"]})


def test_export_is_organisation_scoped_and_restores_with_readback():
    metadata, inventory = _schema()
    source_engine = create_engine("sqlite://")
    metadata.create_all(source_engine)
    with source_engine.begin() as db:
        db.execute(metadata.tables["organisations"].insert(), [
            {"id": "org-a", "name": "Synthetic A"}, {"id": "org-b", "name": "Synthetic B"}])
        db.execute(metadata.tables["departments"].insert(), [
            {"id": "dept-a", "organisation_id": "org-a", "name": "A"},
            {"id": "dept-b", "organisation_id": "org-b", "name": "B"}])
        db.execute(metadata.tables["people"].insert(), [
            {"id": "person-a", "organisation_id": "org-a", "name": "Alice"},
            {"id": "person-b", "organisation_id": "org-b", "name": "Bob"}])
        db.execute(metadata.tables["shifts"].insert(), [
            {"id": "shift-a", "department_id": "dept-a", "label": "A duty"},
            {"id": "shift-b", "department_id": "dept-b", "label": "B duty"}])
        db.execute(metadata.tables["memberships"].insert(), [
            {"id": "membership-a", "department_id": "dept-a", "person_id": "person-a"},
            {"id": "membership-b", "department_id": "dept-b", "person_id": "person-b"}])
        db.execute(metadata.tables["platform_state"].insert(), {"id": 1, "value": "shared"})
        bundle = export_organisation_bundle(db, "org-a", metadata=metadata, inventory=inventory)

    assert set(bundle["tables"]) == {"organisations", "departments", "people", "shifts", "memberships"}
    assert all("org-b" not in repr(part) and "person-b" not in repr(part) for part in bundle["tables"].values())

    target_engine = create_engine("sqlite://")
    metadata.create_all(target_engine)
    with target_engine.begin() as db:
        forged = deepcopy(bundle)
        forged["tables"]["shifts"]["rows"][0]["department_id"] = "dept-b"
        _reseal(forged)
        with pytest.raises(ValueError, match="in-bundle organisation parent"):
            restore_organisation(db, forged, metadata=metadata, inventory=inventory)
        forged = deepcopy(bundle)
        forged["tables"]["memberships"]["rows"][0]["person_id"] = "person-b"
        _reseal(forged)
        with pytest.raises(ValueError, match="references an organisation row outside the bundle"):
            restore_organisation(db, forged, metadata=metadata, inventory=inventory)
        result = restore_organisation(db, bundle, metadata=metadata, inventory=inventory)
        assert result["readback_content_sha256"] == bundle["content_sha256"]
        for name in ("organisations", "departments", "people", "shifts", "memberships"):
            assert db.scalar(select(func.count()).select_from(metadata.tables[name])) == 1


def test_restore_does_not_touch_a_second_organisation():
    metadata, inventory = _schema()
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as db:
        db.execute(metadata.tables["organisations"].insert(), [
            {"id": "org-a", "name": "A"}, {"id": "org-b", "name": "B"}])
        db.execute(metadata.tables["departments"].insert(), {"id": "dept-b", "organisation_id": "org-b", "name": "B"})
        source = export_organisation_bundle(db, "org-b", metadata=metadata, inventory=inventory)
        # A different target id is allowed only when that slot is empty. Existing B remains unchanged.
        with pytest.raises(ValueError):
            restore_organisation(db, source, target_organisation_id="org-b", metadata=metadata, inventory=inventory)
        assert db.scalar(select(metadata.tables["organisations"].c.name).where(
            metadata.tables["organisations"].c.id == "org-b")) == "B"


def test_restore_waits_for_immutable_history_parents():
    metadata = MetaData()
    Table("organisations", metadata, Column("id", String, primary_key=True))
    Table("departments", metadata, Column("id", String, primary_key=True),
          Column("organisation_id", ForeignKey("organisations.id"), nullable=False))
    Table("planning_settings_versions", metadata, Column("id", String, primary_key=True),
          Column("department_id", ForeignKey("departments.id"), nullable=False),
          Column("previous_id", ForeignKey("planning_settings_versions.id")),
          Column("revision", Integer, nullable=False))
    inventory = {
        "organisations": tenancy.Table(tenancy.Owner("organisation", scope="id")),
        "departments": tenancy.Table(tenancy.DIRECT),
        "planning_settings_versions": tenancy.Table(tenancy.DEPARTMENT),
    }
    source_engine = create_engine("sqlite://")
    metadata.create_all(source_engine)
    with source_engine.begin() as db:
        db.execute(metadata.tables["organisations"].insert(), {"id": "org-a"})
        db.execute(metadata.tables["departments"].insert(), {"id": "dept-a", "organisation_id": "org-a"})
        db.execute(metadata.tables["planning_settings_versions"].insert(), [
            {"id": "z-parent", "department_id": "dept-a", "previous_id": None, "revision": 1},
            {"id": "a-child", "department_id": "dept-a", "previous_id": "z-parent", "revision": 2},
        ])
        bundle = export_organisation_bundle(db, "org-a", metadata=metadata, inventory=inventory)

    target_engine = create_engine("sqlite://")
    metadata.create_all(target_engine)
    with target_engine.begin() as db:
        db.execute(text("""
            CREATE TRIGGER planning_settings_no_update BEFORE UPDATE ON planning_settings_versions
            BEGIN SELECT RAISE(ABORT, 'immutable planning configuration'); END
        """))
        result = restore_organisation(db, bundle, metadata=metadata, inventory=inventory)
        assert result["readback_content_sha256"] == bundle["content_sha256"]
        assert db.scalar(select(func.count()).select_from(metadata.tables["planning_settings_versions"])) == 2


def test_restore_published_workspace_loads_draft_before_shifts():
    metadata = MetaData()
    Table("organisations", metadata, Column("id", String, primary_key=True))
    Table("departments", metadata, Column("id", String, primary_key=True),
          Column("organisation_id", ForeignKey("organisations.id"), nullable=False))
    Table("workspaces", metadata, Column("id", String, primary_key=True),
          Column("department_id", ForeignKey("departments.id"), nullable=False),
          Column("status", String, nullable=False))
    Table("shifts", metadata, Column("id", String, primary_key=True),
          Column("workspace_id", ForeignKey("workspaces.id"), nullable=False), Column("label", String))
    inventory = {
        "organisations": tenancy.Table(tenancy.Owner("organisation", scope="id")),
        "departments": tenancy.Table(tenancy.DIRECT),
        "workspaces": tenancy.Table(tenancy.DEPARTMENT),
        "shifts": tenancy.Table(tenancy.WORKSPACE),
    }
    source_engine = create_engine("sqlite://")
    metadata.create_all(source_engine)
    with source_engine.begin() as db:
        db.execute(metadata.tables["organisations"].insert(), {"id": "org-a"})
        db.execute(metadata.tables["departments"].insert(), {"id": "dept-a", "organisation_id": "org-a"})
        db.execute(metadata.tables["workspaces"].insert(),
                   {"id": "workspace-a", "department_id": "dept-a", "status": "published"})
        db.execute(metadata.tables["shifts"].insert(), {"id": "shift-a", "workspace_id": "workspace-a", "label": "A"})
        bundle = export_organisation_bundle(db, "org-a", metadata=metadata, inventory=inventory)

    target_engine = create_engine("sqlite://")
    metadata.create_all(target_engine)
    with target_engine.begin() as db:
        db.execute(text("""
            CREATE TRIGGER shifts_published_guard BEFORE INSERT ON shifts
            WHEN (SELECT status FROM workspaces WHERE id = NEW.workspace_id) IN ('published', 'superseded')
            BEGIN SELECT RAISE(ABORT, 'published duties are immutable'); END
        """))
        result = restore_organisation(db, bundle, metadata=metadata, inventory=inventory)
        assert result["readback_content_sha256"] == bundle["content_sha256"]
        assert db.scalar(select(metadata.tables["workspaces"].c.status)) == "published"


def test_restore_maps_database_names_to_sqlalchemy_column_keys():
    metadata = MetaData()
    Table("organisations", metadata, Column("id", String, primary_key=True))
    Table("departments", metadata, Column("id", String, primary_key=True),
          Column("organisation_id", ForeignKey("organisations.id"), nullable=False))
    Table("contact_types", metadata, Column("id", String, primary_key=True),
          Column("department_id", ForeignKey("departments.id"), nullable=False),
          Column("validation_format", String, key="format"))
    inventory = {
        "organisations": tenancy.Table(tenancy.Owner("organisation", scope="id")),
        "departments": tenancy.Table(tenancy.DIRECT),
        "contact_types": tenancy.Table(tenancy.DEPARTMENT),
    }
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as db:
        db.execute(metadata.tables["organisations"].insert(), {"id": "org-a"})
        db.execute(metadata.tables["departments"].insert(), {"id": "dept-a", "organisation_id": "org-a"})
        db.execute(metadata.tables["contact_types"].insert(), {
            "id": "contact-a", "department_id": "dept-a", "format": "phone"})
        bundle = export_organisation_bundle(db, "org-a", metadata=metadata, inventory=inventory)

    target = create_engine("sqlite://")
    metadata.create_all(target)
    with target.begin() as db:
        result = restore_organisation(db, bundle, metadata=metadata, inventory=inventory)
        assert result["readback_content_sha256"] == bundle["content_sha256"]
        assert db.scalar(select(metadata.tables["contact_types"].c.format)) == "phone"

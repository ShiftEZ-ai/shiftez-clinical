"""Live draft validity, independently proved through checks and refresh previews."""
from contextlib import closing
from copy import deepcopy
from datetime import date
import sqlite3
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.engine import make_url

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.snapshots import domain_snapshot, fingerprints, snapshot_inputs
from apps.api.workspace_baselines import latest, live_safety_inputs, verify
from packages.domain.validation import evaluate
from tests.conftest import Harness, postgres_database


BACKENDS = pytest.mark.parametrize("backend", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
SOURCES = pytest.mark.parametrize("source", ["locations", "location_types", "types", "services"])
FIELDS = pytest.mark.parametrize("field,closed", [("active", False), ("starts_on", date(2026, 10, 5)),
                                                ("ends_on", date(2026, 10, 4))])


def _backup_sqlite(source_path, destination_path):
    with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(destination_path)) as destination:
        source.backup(destination)


def _snapshot_cookies(client):
    return [(cookie.name, cookie.value, cookie.domain, cookie.path) for cookie in client.cookies.jar]


def _apply_cookies(client, saved_cookies):
    client.cookies.clear()
    csrf = None
    for name, value, domain, path in saved_cookies:
        client.cookies.set(name, value, domain=domain, path=path)
        if name == "rota_csrf":
            csrf = value
    if csrf is not None:
        client.headers["x-csrf-token"] = csrf


def _attach_preauthenticated_clients(harness, saved_cookies_by_role):
    for role, saved_cookies in saved_cookies_by_role.items():
        client = TestClient(harness.app, base_url=harness.settings.public_origin)
        client.headers["origin"] = harness.settings.public_origin
        _apply_cookies(client, saved_cookies)
        harness.clients[role] = client


def _fast_workspace(h, name="Independent acceptance fixture"):
    return h.command(
        "coordinator",
        "workspace.create",
        {"name": name, "starts_on": "2026-10-04", "ends_on": "2026-10-11", "base_publication_id": None},
        hydrate_validation=False,
    )["workspace"]


def _fast_shift(h, w, location=0):
    start = "2026-10-04T08:00:00+02:00"
    end = "2026-10-04T12:00:00+02:00"
    payload = {
        "workspace_id": w["id"],
        "assignment_type_id": h.seed["type"],
        "location_id": h.seed["locations"][location],
        "service_ids": [h.seed["services"][0]],
        "start": start,
        "end": end,
        "participants": [{"person_id": h.seed["people"][0], "start": start, "end": end}],
        "attributes": {},
        "override_reason": "Synthetic assignment for independent validation",
    }
    return h.command("coordinator", "shift.create", payload, revision=w["revision"], hydrate_validation=False)


def _seed_module_base(harness):
    parent, child = harness.seed["locations"]
    with transaction(harness.app.state.engine, write=True) as db:
        db.get(m.Location, child).parent_id = parent
        location_type = db.get(m.Location, parent).location_type_id
    # Commit coordinator and approver sessions into the template so cloned DBs skip /auth/login.
    saved_cookies = {role: _snapshot_cookies(harness.client(role)) for role in ("coordinator", "approver")}
    candidate_ws = _fast_shift(harness, _fast_workspace(harness, "Candidate fixture"), location=1)["workspace"]
    candidate = harness.snapshot(candidate_ws)
    base_draft = _fast_workspace(harness, "Base draft")
    return {
        "location_type": location_type,
        "cookies": saved_cookies,
        "candidate": candidate,
        "base_draft": base_draft,
    }


def _seed_module_warm(harness):
    return _fast_shift(harness, _fast_workspace(harness, "Warm validity check"), location=1)["workspace"]


def _bind_template_meta(harness, meta, *, warm_draft=None):
    harness._w2b_location_type = meta["location_type"]
    harness._w2b_candidate = meta["candidate"]
    harness._w2b_base_draft = meta["base_draft"]
    harness._w2b_warm_draft = warm_draft


@pytest.fixture(scope="module")
def _w2b_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    work_dir = tmp_path_factory.mktemp("w2b-sqlite")
    base_db = work_dir / "base.db"
    warm_db = work_dir / "warm.db"
    live_db = work_dir / "live.db"

    _backup_sqlite(template_path, base_db)
    builder = Harness("sqlite:///" + str(base_db), seed)
    try:
        meta = _seed_module_base(builder)
    finally:
        for client in builder.clients.values():
            client.close()
        builder.app.state.engine.dispose()

    _backup_sqlite(base_db, warm_db)
    warm_builder = Harness("sqlite:///" + str(warm_db), seed)
    try:
        _attach_preauthenticated_clients(warm_builder, meta["cookies"])
        warm_draft = _seed_module_warm(warm_builder)
    finally:
        for client in warm_builder.clients.values():
            client.close()
        warm_builder.app.state.engine.dispose()

    _backup_sqlite(base_db, live_db)
    harness = Harness("sqlite:///" + str(live_db), seed)
    _attach_preauthenticated_clients(harness, meta["cookies"])
    try:
        yield {
            "harness": harness,
            "seed": seed,
            "base_db": base_db,
            "warm_db": warm_db,
            "live_db": live_db,
            "meta": meta,
            "warm_draft": warm_draft,
        }
    finally:
        for client in harness.clients.values():
            client.close()
        harness.app.state.engine.dispose()


def _restore_sqlite_pool(pool, *, warm=False):
    harness = pool["harness"]
    saved_cookies = pool["meta"]["cookies"]
    for role in list(harness.clients):
        if role not in saved_cookies:
            harness.clients.pop(role).close()
    harness.app.state.engine.dispose()
    _backup_sqlite(pool["warm_db"] if warm else pool["base_db"], pool["live_db"])
    harness.seed = deepcopy(pool["seed"])
    for role, cookies in saved_cookies.items():
        if role in harness.clients:
            _apply_cookies(harness.clients[role], cookies)
        else:
            _attach_preauthenticated_clients(harness, {role: cookies})
    _bind_template_meta(harness, pool["meta"], warm_draft=deepcopy(pool["warm_draft"]) if warm else None)
    return harness


@pytest.fixture
def h(_w2b_sqlite_pool):
    return _restore_sqlite_pool(_w2b_sqlite_pool, warm=False)


@pytest.fixture
def h_warm(_w2b_sqlite_pool):
    return _restore_sqlite_pool(_w2b_sqlite_pool, warm=True)


@pytest.fixture(scope="module")
def _w2b_pg_templates(postgres_worker_url, postgres_template):
    template_url, seed = postgres_template
    base_parsed = make_url(template_url)
    base_name = "rota_template_" + uuid.uuid4().hex
    warm_name = "rota_template_" + uuid.uuid4().hex

    with postgres_database(postgres_worker_url, base_name, base_parsed.database) as base_raw_url:
        base_scoped_url = make_url(base_raw_url).update_query_dict(base_parsed.query).render_as_string(hide_password=False)
        builder = Harness(base_scoped_url, seed)
        try:
            meta = _seed_module_base(builder)
        finally:
            for client in builder.clients.values():
                client.close()
            builder.app.state.engine.dispose()

        with postgres_database(postgres_worker_url, warm_name, base_name) as warm_raw_url:
            warm_scoped_url = make_url(warm_raw_url).update_query_dict(base_parsed.query).render_as_string(hide_password=False)
            warm_builder = Harness(warm_scoped_url, seed)
            try:
                _attach_preauthenticated_clients(warm_builder, meta["cookies"])
                warm_draft = _seed_module_warm(warm_builder)
            finally:
                for client in warm_builder.clients.values():
                    client.close()
                warm_builder.app.state.engine.dispose()

            yield {
                "base_name": base_name,
                "warm_name": warm_name,
                "query": base_parsed.query,
                "seed": seed,
                "meta": meta,
                "warm_draft": warm_draft,
            }


def _clone_pg_harness(postgres_worker_url, templates, *, warm=False):
    template_name = templates["warm_name"] if warm else templates["base_name"]
    with postgres_database(postgres_worker_url, "rota_test_" + uuid.uuid4().hex, template_name) as raw_url:
        scoped_url = make_url(raw_url).update_query_dict(templates["query"]).render_as_string(hide_password=False)
        harness = Harness(scoped_url, templates["seed"])
        _attach_preauthenticated_clients(harness, templates["meta"]["cookies"])
        _bind_template_meta(
            harness,
            templates["meta"],
            warm_draft=deepcopy(templates["warm_draft"]) if warm else None,
        )
        try:
            yield harness
        finally:
            try:
                for client in harness.clients.values():
                    client.close()
            finally:
                harness.app.state.engine.dispose()


@pytest.fixture
def pg(postgres_worker_url, _w2b_pg_templates):
    yield from _clone_pg_harness(postgres_worker_url, _w2b_pg_templates, warm=False)


@pytest.fixture
def pg_warm(postgres_worker_url, _w2b_pg_templates):
    yield from _clone_pg_harness(postgres_worker_url, _w2b_pg_templates, warm=True)


def target(h, source):
    parent, child = h.seed["locations"]
    location_type = getattr(h, "_w2b_location_type", None)
    if location_type is None:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Location, child).parent_id = parent
            location_type = db.get(m.Location, parent).location_type_id
    return {"locations": (m.Location, parent, "LOCATION_INACTIVE"),
            "location_types": (m.LocationType, location_type, "LOCATION_TYPE_INACTIVE"),
            "types": (m.AssignmentType, h.seed["type"], "TYPE_INACTIVE"),
            "services": (m.Service, h.seed["services"][0], "SERVICE_INACTIVE")}[source]


def change(h, cls, ident, field, value):
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(cls, ident)
        setattr(row, field, value)
        row.revision += 1


def candidate_snapshot(h, draft, candidate, **kwargs):
    # No stored session can trigger the legacy referenced-row enrichment for this draft.
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, draft["id"]), **kwargs)
    data["shifts"] = deepcopy(candidate["shifts"])
    data["focus_ids"] = list(candidate["focus_ids"])
    for shift in data["shifts"]:
        shift["workspace_id"] = draft["id"]
    return data


@BACKENDS
@SOURCES
@FIELDS
@pytest.mark.parametrize("frozen_inactive", [False, True], ids=["retire", "reactivate"])
def test_live_validity_finding_for_an_unstored_candidate_in_both_directions(request, backend, source, field, closed, frozen_inactive):
    h = request.getfixturevalue(backend)
    cls, ident, code = target(h, source)
    candidate = h._w2b_candidate
    if frozen_inactive:
        with transaction(h.app.state.engine) as db:
            original = getattr(db.get(cls, ident), field)
        change(h, cls, ident, field, closed)
        draft = _fast_workspace(h, "Unstored candidate validity")
        change(h, cls, ident, field, original)
    else:
        draft = deepcopy(h._w2b_base_draft)
        change(h, cls, ident, field, closed)
    findings = evaluate(candidate_snapshot(h, draft, candidate))["findings"]
    assert (code in {row["code"] for row in findings}) is (not frozen_inactive)


@BACKENDS
@SOURCES
@FIELDS
def test_live_validity_does_not_require_a_refresh_decision(request, backend, source, field, closed):
    h = request.getfixturevalue(backend)
    cls, ident, _ = target(h, source)
    draft = deepcopy(h._w2b_base_draft)
    change(h, cls, ident, field, closed)
    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    assert "duties" not in {row["source"] for row in preview["changes"]}


@BACKENDS
@SOURCES
def test_a_missing_live_catalogue_row_is_unusable_for_a_candidate(request, backend, source):
    h = request.getfixturevalue(backend)
    _, ident, code = target(h, source)
    candidate = h._w2b_candidate
    draft = deepcopy(h._w2b_base_draft)
    with transaction(h.app.state.engine) as db:
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
    del current[source][ident]
    findings = evaluate(candidate_snapshot(h, draft, candidate, shared_inputs=current))["findings"]
    assert code in {row["code"] for row in findings}


@BACKENDS
@SOURCES
@FIELDS
@pytest.mark.parametrize("frozen_inactive", [False, True], ids=["retire", "reactivate"])
def test_live_validity_invalidates_a_warm_draft_check_in_both_directions(request, backend, source, field, closed, monkeypatch, frozen_inactive):
    h = request.getfixturevalue(backend if frozen_inactive else backend + "_warm")
    cls, ident, code = target(h, source)
    if frozen_inactive:
        with transaction(h.app.state.engine) as db:
            original = getattr(db.get(cls, ident), field)
        change(h, cls, ident, field, closed)
        draft = _fast_shift(h, _fast_workspace(h, "Warm validity check"), location=1)["workspace"]
    else:
        draft = deepcopy(h._w2b_warm_draft)
    assert h.detail(draft)["workspace"]["validation_current"]
    assert h.detail(draft)["workspace"]["validation_current"]
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        checked = workspace.validation["fingerprint"]
        before_revision = db.get(m.Organisation, h.seed["organisation_id"]).input_revision
        with monkeypatch.context() as warm:
            warm.setattr(snapshots, "domain_snapshot", lambda *a, **kw: pytest.fail("Warm check rebuilt its snapshot"))
            assert fingerprints(db, [workspace])[workspace.id] == checked
    change(h, cls, ident, field, original if frozen_inactive else closed)
    assert not h.detail(draft)["workspace"]["validation_current"]
    assert not h.detail(draft)["workspace"]["validation_current"]
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Organisation, h.seed["organisation_id"]).input_revision == before_revision + 1
        assert fingerprints(db, [db.get(m.Workspace, draft["id"])])[draft["id"]] != checked
    assert (code in {finding["code"] for finding in evaluate(h.snapshot(draft))["findings"]}) is (not frozen_inactive)


@BACKENDS
@pytest.mark.parametrize("field,value", [("timezone", "UTC"), ("week_start", 0)])
def test_live_time_change_refuses_publication_without_an_earlier_snapshot_assertion(request, backend, field, value):
    h = request.getfixturevalue(backend)
    draft = _fast_shift(h, _fast_workspace(h, "Live time publication"))["workspace"]
    draft = h.command("coordinator", "workspace.submit", {"reason": "Independent test review decision"},
                      draft["id"], draft["revision"], hydrate_validation=False)["workspace"]
    draft = h.command("approver", "workspace.approve", {"reason": "Independent test review decision"},
                      draft["id"], draft["revision"], hydrate_validation=False)["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        setattr(db.get(m.Organisation, h.seed["organisation_id"]), field, value)
    assert h.lifecycle(draft, "publish", status=409)["error"]["code"] == "STALE_INPUTS"


@BACKENDS
def test_empty_draft_people_are_live_in_the_domain_snapshot(request, backend):
    h = request.getfixturevalue(backend)
    draft = deepcopy(h._w2b_base_draft)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed["people"][0]).display_name = "Updated synthetic person"
    assert h.snapshot(draft)["people"][h.seed["people"][0]]["display_name"] == "Updated synthetic person"


@BACKENDS
def test_fallback_excludes_pager_for_a_person_added_after_capture(request, backend):
    h = request.getfixturevalue(backend)
    draft = deepcopy(h._w2b_base_draft)
    with transaction(h.app.state.engine, write=True) as db:
        person = m.Person(organisation_id=h.seed["organisation_id"], display_name="Synthetic new person", pager="Synthetic pager")
        db.add(person)
        db.flush()
        ident = person.id
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        data = live_safety_inputs(db, workspace, verify(latest(db, workspace.id)))
    assert "pager" not in data["people"][ident]


@BACKENDS
def test_prepared_and_fresh_people_have_the_same_complete_public_fields(request, backend):
    h = request.getfixturevalue(backend)
    draft = deepcopy(h._w2b_base_draft)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed["people"][0]).display_name = "Synthetic live identity"
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        frozen = verify(latest(db, workspace.id))
        before = deepcopy(frozen)
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
        prepared = live_safety_inputs(db, workspace, frozen, current=current)
        fresh = live_safety_inputs(db, workspace, frozen)
    assert prepared["people"] == fresh["people"] == current["people"]
    assert frozen == before


@BACKENDS
def test_live_safety_inputs_reject_another_organisation_at_matching_revisions(request, backend):
    h = request.getfixturevalue(backend)
    draft = h.workspace("Safety input organisation check")
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        own = db.get(m.Organisation, h.seed["organisation_id"])
        other = m.Organisation(name="Second synthetic organisation", timezone=own.timezone,
                               input_revision=own.input_revision, availability_revision=own.availability_revision)
        db.add(other)
        db.flush()
        other.input_revision = own.input_revision
        other.availability_revision = own.availability_revision
        db.flush()
        foreign = snapshot_inputs(db, other)
        assert foreign["organisation"]["input_revision"] == own.input_revision
        assert foreign["organisation"]["availability_revision"] == own.availability_revision
        frozen = verify(latest(db, workspace.id))

        with pytest.raises(ValueError, match="Snapshot inputs belong to another organisation"):
            live_safety_inputs(db, workspace, frozen, current=foreign)


def test_overlay_and_drift_share_the_effective_field_definition(h, monkeypatch):
    from apps.api import workspace_baselines as baselines
    assert baselines.LIVE_VALIDITY_FIELDS == tuple(m.Effective.__annotations__)
    draft = deepcopy(h._w2b_base_draft)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        frozen = verify(latest(db, workspace.id))
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
        ident = h.seed["locations"][0]
        frozen["locations"][ident]["future_validity"] = "before"
        current["locations"][ident]["future_validity"] = "after"
        monkeypatch.setattr(baselines, "LIVE_VALIDITY_FIELDS", (*baselines.LIVE_VALIDITY_FIELDS, "future_validity"))
        result = live_safety_inputs(db, workspace, frozen, current=current)
    assert result["locations"][ident]["future_validity"] == "after"
    assert baselines._drift_group_hash(frozen, "duties") == baselines._drift_group_hash(current, "duties")


@BACKENDS
@SOURCES
def test_validity_overlay_copies_rows_and_preserves_frozen_configuration(request, backend, source):
    h = request.getfixturevalue(backend)
    cls, ident, _ = target(h, source)
    draft = deepcopy(h._w2b_base_draft)
    change(h, cls, ident, "active", False)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        frozen = verify(latest(db, workspace.id))
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
        current[source][ident]["name"] = "Live name stays outside the captured configuration"
        before_frozen, before_current = deepcopy(frozen), deepcopy(current)
        result = live_safety_inputs(db, workspace, frozen, current=current)
    assert result[source][ident]["active"] is False
    assert result[source][ident]["name"] == frozen[source][ident]["name"]
    assert frozen == before_frozen and current == before_current

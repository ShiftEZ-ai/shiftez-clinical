from copy import deepcopy
from datetime import date
from statistics import median
from time import perf_counter

import pytest
from sqlalchemy import event, insert, select

from apps.api import models as m, snapshots, workspace_baselines
from apps.api.auth import Actor
from apps.api.catalogue_snapshot_sources import capture_catalogue_sources, capture_issued_sources, catalogue_source_reader
from apps.api.db import transaction
from apps.api.services import read_projections, rule_catalogue
from packages.domain.conditions import active_rules
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate
from tests.governance_support import identity, retire_rule
from tests.test_backend_scale import scale_department
from tests.test_rule_catalogue_v2_api import proposed


def _all_policy_rows(_db, department_ids, _binding_where):
    return m.Policy.department_id.in_(department_ids)


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_snapshot_policy_row_count_at_department_scale(database, scale_harness, monkeypatch, record_property):
    h = scale_harness(database)
    workspace, _, _, _ = scale_department(h, assigned=False)
    department_id = h.seed["department_id"]
    with transaction(h.app.state.engine, write=True) as db:
        sample = db.scalar(select(m.Policy).where(m.Policy.department_id == department_id))
        db.execute(insert(m.Policy), [
            dict(department_id=department_id, name=f"Retired rule {index}", kind=sample.kind,
                 definition=sample.definition, active=False, status="retired", owner=sample.owner,
                 source=sample.source, starts_on=date(2018, 1, 1), ends_on=date(2019, 1, 1),
                 created_by=sample.created_by, approved_by=sample.approved_by)
            for index in range(1300)
        ])

    hydrated = []
    records_many = snapshots.records_many

    def count_policies(*args, **kwargs):
        result = records_many(*args, **kwargs)
        if "policies" in result:
            hydrated.append(len(result["policies"]))
        return result

    def measure(label):
        timings = []
        hydrated.clear()
        for _ in range(3):
            start = perf_counter()
            data = h.snapshot(workspace)
            timings.append(perf_counter() - start)
        record_property(f"{label}_seconds_median", median(timings))
        record_property(f"{label}_policy_rows", max(hydrated))
        assert len(data["people"]) == 163 and len(data["focus_ids"]) == 768

    monkeypatch.setattr(snapshots, "records_many", count_policies)
    statements = []

    def capture(_connection, _cursor, statement, parameters, _context, _many):
        if "rule_source_bindings" in statement and "policies" in statement:
            statements.append((statement, parameters))

    engine = h.app.state.engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        measure("after")
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    bounded = max(hydrated)
    assert statements
    assert not any("RECURSIVE" in statement.upper() for statement, _ in statements)
    if database == "pg":
        # Default jit_above_cost is 100000: the policy acquisition must stay far below it.
        with engine.connect() as connection:
            for statement, parameters in statements:
                [[plan]] = connection.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + statement,
                                                      parameters).one()
                record_property("policy_acquisition_plan_cost", plan["Plan"]["Total Cost"])
                assert plan["Plan"]["Total Cost"] < 100_000, plan["Plan"]["Total Cost"]
                assert "JIT" not in plan, plan["JIT"]
    assert bounded <= 20
    monkeypatch.setattr(snapshots, "_snapshot_policy_where", _all_policy_rows)
    measure("before")
    assert max(hydrated) == bounded + 1300


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_published_rule_pin_and_read_parity(h, monkeypatch):
    rule = h.policy({"kind": "min_rest", "hours": 11})
    # Set up the second voter before recording the snapshot fingerprints.
    identity(h, "retirement_approver", ["approver"])
    expired = h.policy({"kind": "max_hours", "hours": 40, "window": "week"}, severity="advisory")
    h.command("approver", "policy.retire", {"reason": "Retire before issue"}, expired["id"], expired["revision"])
    draft = h.shift(h.workspace("Issued rule fixture"))["workspace"]
    draft = h.shift(draft, start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00")["workspace"]
    workspace = h.publish(draft)["workspace"]
    wid = workspace["id"]
    issued = h.snapshot(workspace)

    def outputs(data):
        check = evaluate(data)
        return check["findings"], schedule_score(data, check, data["generation_options"])

    paths = (
        "/api/rules/catalogue?version=2&include_hidden=true",
        "/api/rules/catalogue/workload_limit/detail?version=2",
        "/api/rules/catalogue/workload_limit/history?version=2&page=1&limit=50",
        f"/api/workspaces/{wid}/rules-explained",
    )

    def read():
        rule_catalogue._catalogue_cache.clear()
        replies = [h.get("coordinator", path) for path in paths]
        for reply in replies:
            reply.pop("elapsed_ms", None)
        return replies

    def tokens():
        with monkeypatch.context() as previous:
            previous.setattr(snapshots, "_snapshot_policy_where", _all_policy_rows)
            old = h.snapshot(workspace)["fingerprint"]
        return old, h.snapshot(workspace)["fingerprint"]

    monkeypatch.setattr(read_projections, "cached_department",
                        lambda db, actor, kind, stamp, build, **kwargs: build())
    before = tokens()
    h.workspace("Unrelated draft", start="2026-12-06", end="2026-12-13")
    assert tokens() == before
    retired = retire_rule(h, rule, "Retire the issued rule")["record"]
    assert retired["status"] == "retired"
    assert all(now != initial for now, initial in zip(tokens(), before, strict=True))

    bounded = h.snapshot(workspace)
    assert expired["id"] not in {row["id"] for row in bounded["policies"]}
    bounded_reads = read()
    with monkeypatch.context() as previous:
        previous.setattr(snapshots, "_snapshot_policy_where", _all_policy_rows)
        assert outputs(h.snapshot(workspace)) == outputs(bounded)
        assert read() == bounded_reads

    # Legacy publications can be read from workspace-less catalogue/bulk inputs.
    with monkeypatch.context() as legacy:
        legacy.setattr(snapshots, "_verified_baseline", lambda db, workspace: (None, None))
        engine = h.app.state.engine
        organisation = h.seed["organisation_id"]
        actor = Actor(h.seed["identities"]["admin"], h.seed["department_id"], organisation,
                      "Synthetic operator", frozenset({"admin", "coordinator"}), None, "synthetic")
        with transaction(engine, write=True) as db:
            row = db.get(m.Workspace, wid)
            issued_sources = capture_issued_sources(db, organisation, [row])
            trial = db.begin_nested()
            try:
                shared = snapshots.snapshot_inputs(db, db.get(m.Organisation, organisation))
                assert rule["id"] not in {policy["id"] for policy in shared["policies"]}
                legacy_issued = snapshots.domain_snapshot(db, row, shared_inputs=shared)
                captured = capture_catalogue_sources(db, organisation, [row], captured_at=m.now(),
                                                     issued_sources=issued_sources, before_baselines={})
            finally:
                trial.rollback()
        with catalogue_source_reader(engine, captured, actor) as (db, _):
            shared = snapshots.snapshot_inputs(db, db.get(m.Organisation, organisation))
            replayed = snapshots.domain_snapshot(db, db.get(m.Workspace, wid), shared_inputs=shared)
            assert replayed["policies"] == legacy_issued["policies"]
    expected = next(row for row in issued["policies"] if row["id"] == rule["id"])
    for data in (bounded, legacy_issued):
        assert next(row for row in data["policies"] if row["id"] == rule["id"]) == expected

    unsafe = deepcopy(bounded)
    sessions = sorted((row for row in unsafe["shifts"] if row["id"] in unsafe["focus_ids"]), key=lambda row: row["start"])
    late = sessions[1]
    late["start"], late["end"] = "2026-10-04T11:00:00+00:00", "2026-10-04T15:00:00+00:00"
    for participant in late["participants"]:
        participant["start"], participant["end"] = late["start"], late["end"]
    assert any(finding["code"] == "MIN_REST" for finding in evaluate(unsafe)["findings"])


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_converted_destination_lineage_survives_draft_check_and_issue(h):
    source = h.policy({"kind": "max_duties", "maximum": 5, "window": "week"})
    proposal = proposed(h)
    conversion = h.command("approver", "rule.catalogue.activate", {"reason": "Independent conversion review"},
                           proposal["id"], proposal["revision"])["record"]
    plan = h.get("auditor", f"/api/rules/catalogue/conversions/{conversion['id']}?details=true")["record"]["plan"]
    [binding] = [row for row in plan["bindings"] if row["source_policy_id"] == source["id"]]
    [destination] = binding["destinations"]
    assert destination["kind"] == "policy"
    original = h.get("coordinator", "/api/rules/catalogue/workload_limit/detail?version=2")["entry"]["rule"]
    assert original["id"] == destination["id"]

    def successor(previous, maximum, *, legacy_replacement=False):
        lines = deepcopy(previous["definition"]["rule"]["lines"])
        line = next(line for line in lines if line["id"] == destination["line_id"])
        line["numbers"]["max"]["value"] = maximum
        waiting = h.command("coordinator", "rule.propose", {
            "catalogue_id": "workload_limit", "catalogue_version": 2, "lines": lines,
            "expected_policy_id": previous["id"], "expected_revision": previous["revision"],
            "reason": "Review a new limit on the converted line",
        })["record"]
        if legacy_replacement:
            # The editor writes merged_ids. Seed the historical replaces_id edge before approval
            # so the normal activation records it in both the live row and policy history.
            with transaction(h.app.state.engine, write=True) as db:
                row = db.get(m.Policy, waiting["id"])
                row.definition = {**row.definition, "replaces_id": previous["id"], "merged_ids": []}
        return h.command("approver", "policy.activate", {"reason": "Independent limit review"},
                         waiting["id"], waiting["revision"])["record"]

    replacement = successor(original, 4, legacy_replacement=True)
    merged = successor(replacement, 3)
    assert replacement["definition"]["replaces_id"] == original["id"]
    assert merged["definition"]["merged_ids"] == [replacement["id"]]

    draft = h.shift(h.workspace("Converted rule lineage"))["workspace"]
    checked = h.lifecycle(draft, "validate")
    assert checked["validation"]["valid"] is True
    draft_snapshot = h.snapshot(checked["workspace"])
    assert checked["validation"]["fingerprint"] == draft_snapshot["fingerprint"]
    lineage_ids = {original["id"], replacement["id"], merged["id"]}

    def effective_rule(snapshot, maximum):
        assert [row for row in snapshot["source_bindings"] if row["source_policy_id"] == source["id"]] == [binding]
        [effective] = [row for row in active_rules(snapshot) if row["id"] == source["id"]]
        assert effective["definition"]["rule"]["maximum"] == maximum
        return effective

    def rule_lineage(policies):
        return {row["id"]: (row["status"], row["revision"], row["definition"])
                for row in policies if row["id"] in lineage_ids}

    effective = effective_rule(draft_snapshot, 3)
    with transaction(h.app.state.engine) as db:
        captured = workspace_baselines.latest(db, draft["id"]).canonical_payload["policies"]
    lineage = rule_lineage(captured)
    assert {ident: state for ident, (state, _, _) in lineage.items()} == {
        original["id"]: "retired", replacement["id"]: "retired", merged["id"]: "active",
    }
    publication = h.publish(checked["workspace"])
    assert publication["workspace"]["status"] == "published"
    with transaction(h.app.state.engine) as db:
        issued = db.get(m.Publication, publication["publication_id"])
        assert issued.validation["valid"] is True
        assert issued.validation["input_manifest"]["token"] == issued.fingerprint
        issued_evidence = (issued.snapshot, issued.validation)

    successor(merged, 2)
    current = h.workspace("Rule lineage after publication", start="2026-11-01", end="2026-11-08")
    effective_rule(h.snapshot(current), 2)
    issued_snapshot = h.snapshot(publication["workspace"])
    assert effective_rule(issued_snapshot, 3) == effective
    with transaction(h.app.state.engine) as db:
        issued = db.get(m.Publication, publication["publication_id"])
        assert (issued.snapshot, issued.validation) == issued_evidence
        historical = snapshots.policies_as_of(db, captured, issued.created_at, bindings=issued_snapshot["source_bindings"])
        assert rule_lineage(historical) == lineage


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_approval_stays_current_after_a_captured_rule_retires(h):
    rule = h.policy({"kind": "max_hours", "hours": 40, "window": "week"})
    draft = h.shift(h.workspace("Review after rule retirement"))["workspace"]
    assert not h.snapshot(draft)["wishes"]
    h.command("approver", "policy.retire", {"reason": "Retire without replacement"}, rule["id"], rule["revision"])

    submitted = h.lifecycle(draft, "submit")["workspace"]
    assert submitted["status"] == "submitted"
    assert h.detail(submitted)["review_progress"]["stale_inputs"] is False
    approved = h.lifecycle(submitted, "approve", "approver")["workspace"]
    assert approved["status"] == "approved"
    assert h.detail(approved)["review_progress"]["stale_inputs"] is False


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_review_inputs_keep_a_captured_retirement_after_refreshing_current_sources(h):
    rule = h.policy({"kind": "max_hours", "hours": 40, "window": "week"})
    draft = h.workspace("Review source refresh")
    with transaction(h.app.state.engine) as db:
        stale = snapshots.snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
    retired = h.command("approver", "policy.retire", {"reason": "Retire without replacement"},
                        rule["id"], rule["revision"])["record"]
    with transaction(h.app.state.engine) as db:
        current = snapshots.snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
        assert current["organisation"]["input_revision"] != stale["organisation"]["input_revision"]
        assert rule["id"] not in {row["id"] for row in current["policies"]}
        workspace = db.get(m.Workspace, draft["id"])
        for inputs in (stale, current):
            data = snapshots.domain_snapshot(db, workspace, shared_inputs=inputs, current_mandatory=True)
            rows = {row["id"]: row for row in data["_live_safety_staleness"]["policies"]}
            assert (rows[rule["id"]]["status"], rows[rule["id"]]["revision"]) == ("retired", retired["revision"])
            assert rule["id"] in data["_changed_department_rules"]


def test_reachable_policy_ids_follow_lineage_bindings_and_cycles():
    rows = [
        ("current", "active", "replaced", ["merged", None, 7]),
        ("replaced", "retired", "older", None),
        ("older", "retired", None, "not-a-list"),
        ("merged", "retired", None, []),
        ("orphan", "retired", None, []),
        ("cycle-a", "retired", "cycle-b", []),
        ("cycle-b", "retired", "cycle-a", []),
        ("bound-dest", "retired", None, []),
        ("successor", "retired", "bound-dest", []),
        ("successor-parent", "retired", None, []),
        ("successor-merge", "proposed", None, ["successor-parent"]),
        ("source", "retired", None, []),
    ]
    bindings = [
        ("source", [{"kind": "policy", "id": "bound-dest"}, {"kind": "line", "id": "orphan"}, "malformed"]),
        (None, "not-a-list"),
    ]
    assert snapshots._reachable_policy_ids(rows, bindings) == {
        "current", "replaced", "older", "merged", "source", "bound-dest", "successor",
        "successor-parent", "successor-merge",
    }
    # A bound cycle terminates and keeps both members.
    assert snapshots._reachable_policy_ids(rows, [(None, [{"kind": "policy", "id": "cycle-a"}])]) >= {"cycle-a", "cycle-b"}
    assert snapshots._reachable_policy_ids([], []) == set()


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_snapshot_policy_lineage_never_crosses_departments(h):
    rule = h.policy({"kind": "max_hours", "hours": 40, "window": "week"})
    department_id = h.seed["department_id"]
    with transaction(h.app.state.engine, write=True) as db:
        sample = db.get(m.Policy, rule["id"])
        other = m.Department(organisation_id=h.seed["organisation_id"], name="Synthetic other department")
        db.add(other)
        db.flush()
        foreign = m.Policy(department_id=other.id, name="Foreign retired rule", kind=sample.kind,
                           definition=sample.definition, active=False, status="retired", owner=sample.owner,
                           source=sample.source, starts_on=date(2018, 1, 1), created_by=sample.created_by)
        db.add(foreign)
        db.flush()
        # A current rule that names a foreign ancestor must still load only its own department's rows.
        db.get(m.Policy, rule["id"]).definition = {**sample.definition, "merged_ids": [foreign.id]}
        foreign_id = foreign.id
    with transaction(h.app.state.engine) as db:
        where = snapshots._snapshot_policy_where(
            db, [department_id], m.RuleSourceBinding.department_id.in_([department_id]))
        loaded = set(db.scalars(select(m.Policy.id).where(where)))
    assert rule["id"] in loaded and foreign_id not in loaded

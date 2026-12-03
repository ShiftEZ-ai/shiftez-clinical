"""Focused proof for immutable draft input baselines and refresh decisions."""
from copy import deepcopy
from datetime import date
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DatabaseError

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.snapshots import currency_hint, domain_snapshot, fingerprint, fingerprints, snapshot_hash
from apps.api.snapshots import snapshot_inputs
from apps.api.workspace_baselines import _diff, _strictest_policy, live_safety_inputs, latest, projection, verify, verify_generation_snapshot
from packages.contracts.rule_catalogue import RULE_CATALOGUE, _V2_ENTRIES
from packages.contracts.schemas import GenerationOptions, NEVER_OVERRIDDEN, PolicyDefinition, SAFETY_STRICTNESS, safety_merge_policy


def test_workspace_create_captures_baseline_and_freezes_evaluation(h):
    created = h.workspace("Frozen baseline")
    workspace = created
    baseline = created["baseline"]
    assert created["snapshot_hash"] == baseline["snapshot_hash"]
    assert baseline["scope"] == "department"
    assert set(baseline["included_sources"]) == {
        "people", "duties", "calendars", "rules", "score", "auto", "receipts", "display"
    }

    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.WorkspaceBaseline).where(m.WorkspaceBaseline.workspace_id == workspace["id"]))
        assert row.payload_hash == baseline["snapshot_hash"]
        old_policy = db.scalar(select(m.Policy).where(m.Policy.status == "active"))
        old_definition = deepcopy(old_policy.definition)
        new_definition = {**old_definition, "scope": {"person_ids": [h.seed["people"][0]]}}
        old_policy.definition = new_definition
        old_policy.revision += 1
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1
        baseline_id = row.id
        frozen = next(item for item in verify(row)["policies"] if item["id"] == old_policy.id)
        assert frozen["definition"] == old_definition

    # A draft check evaluates the current revision against its immutable capture.
    with transaction(h.app.state.engine) as db:
        snapshot = domain_snapshot(db, db.get(m.Workspace, workspace["id"]), mandatory_rules=True)
    assert [item["definition"] for item in snapshot["policies"] if item["id"] == old_policy.id] == [new_definition]

    with pytest.raises(DatabaseError, match="immutable workspace baseline"):
        with h.app.state.engine.begin() as db:
            db.execute(text("UPDATE workspace_baselines SET payload_hash = :value WHERE id = :id"),
                       {"value": "0" * 64, "id": baseline_id})


def test_draft_snapshot_overlays_live_safety_rule_after_session_capture(h):
    person = h.seed["people"][0]
    draft = h.shift(h.workspace("Live safety overlay"), people=[])["workspace"]
    restriction = h.policy({"kind": "restriction"}, {"person_id": person})
    snapshot = h.snapshot(draft)
    assert any(policy["id"] == restriction["id"] and
               policy["definition"]["rule"]["kind"] == "restriction"
               for policy in snapshot["policies"])


def test_draft_snapshot_overlays_live_catalogue_safety_rule_after_capture(h):
    import uuid
    draft = h.workspace("Live catalogue safety")
    rule = {"kind": "catalogue", "catalogue_version": 2, "id": "people_per_session", "settings": {},
            "lines": [{"id": str(uuid.uuid4()), "numbers": {"min": {"value": 2, "level": "mandatory"}}}]}
    policy = h.command("coordinator", "rule.propose", {"catalogue_id": "people_per_session",
        "catalogue_version": 2, "lines": rule["lines"], "reason": "Catalogue safety fixture"})["record"]
    policy = h.command("approver", "policy.activate", {"reason": "Independent catalogue review"},
                       policy["id"], policy["revision"])["record"]
    snapshot = h.snapshot(draft)
    assert policy["id"] in {row["id"] for row in snapshot["policies"]}


def test_safety_catalogue_conversion_binds_once_before_and_after_draft_capture(h):
    from packages.domain.conditions import active_rules
    from .test_rule_catalogue_guard import world
    from .test_rule_templates import activate

    draft_before, old, _ = world(h)
    source_id = old["cover"]["id"]
    result = h.command("coordinator", "rule.migrate_to_catalogue", {"reason": "Safety conversion overlay"})
    replacement = next(record for record in result["records"] if source_id in record["definition"]["merged_ids"])
    for record in result["records"]:
        activate(h, record)

    # maintenance freeze matrix rows 425d832da/6ef713812: a SAFETY conversion must bind the
    # live catalogue destination once, while the older frozen source is removed.
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft_before["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        current = snapshot_inputs(db, organisation)
        effective_before = live_safety_inputs(db, row, frozen, current=current)
    before_policies = [policy for policy in effective_before["policies"]
                       if policy["id"] in {source_id, replacement["id"]}]
    assert [policy["id"] for policy in before_policies] == [replacement["id"]]
    assert len([rule for rule in active_rules(effective_before) if rule["id"] == replacement["id"]]) == 1

    draft_after = h.workspace("Safety conversion after", start="2026-10-04", end="2026-10-11")
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft_after["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        current = snapshot_inputs(db, organisation)
        effective_after = live_safety_inputs(db, row, frozen, current=current)
    after_policies = [policy for policy in effective_after["policies"]
                      if policy["id"] in {source_id, replacement["id"]}]
    assert [policy["id"] for policy in after_policies] == [replacement["id"]]
    assert len([rule for rule in active_rules(effective_after) if rule["id"] == replacement["id"]]) == 1


def _catalogue_destination(source, *, hours=12, catalogue_id="rest_between_duties", safety=True):
    line = {"id": str(uuid.uuid4()), "numbers": {
        "min" if safety else "apply": {"value": hours if safety else None, "level": "mandatory" if safety else "medium"}}}
    if not safety:
        line["settings"] = {"balance_goal": {"metric": "duties"}}
    definition = PolicyDefinition.model_validate({
        "scope": {}, "severity": "mandatory", "merged_ids": [source["id"]],
        "rule": {"kind": "catalogue", "id": catalogue_id, "settings": {}, "lines": [line]},
    }).model_dump(mode="json")
    return {**source, "id": str(uuid.uuid4()), "kind": "catalogue", "revision": 1,
            "definition": definition}


def test_looser_live_catalogue_destination_keeps_frozen_safety_source(h):
    source = h.policy({"kind": "min_rest", "hours": 12})
    draft = h.workspace("Frozen rest before conversion")
    result = h.command("coordinator", "rule.migrate_to_catalogue", {"reason": "Amend rest conversion"})
    destination = next(record for record in result["records"] if source["id"] in record["definition"]["merged_ids"])
    assert destination.get("kind") == "catalogue"
    # Amend the reviewed proposal before the independent approver activates it.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, destination["id"])
        definition = deepcopy(row.definition)
        definition["rule"]["lines"][0]["numbers"]["min"]["value"] = 11
        row.definition = definition
    h.command("approver", "policy.activate", {"reason": "Independent review of amended conversion"},
              destination["id"], destination["revision"])
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        current = snapshot_inputs(db, organisation)
        effective = live_safety_inputs(db, row, frozen, current=current)
    selected = [policy for policy in effective["policies"] if policy["id"] in {source["id"], destination["id"]}]
    assert {policy["id"] for policy in selected} == {source["id"], destination["id"]}
    assert any(policy["id"] == source["id"] and policy["definition"]["rule"]["hours"] == 12 for policy in selected)


def test_non_safety_catalogue_destination_keeps_frozen_safety_source(h):
    source = h.policy({"kind": "min_rest", "hours": 12})
    draft = h.workspace("Non-safety conversion destination")
    destination = _catalogue_destination(source, catalogue_id="fair_share", safety=False)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        current = snapshot_inputs(db, organisation)
        current["policies"] = [*current["policies"], destination]
        effective = live_safety_inputs(db, row, frozen, current=current)
    assert source["id"] in {policy["id"] for policy in effective["policies"]}


def test_missing_catalogue_destination_keeps_frozen_safety_source(h):
    source = h.policy({"kind": "min_rest", "hours": 12})
    draft = h.workspace("Missing conversion destination")
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        effective = live_safety_inputs(db, row, frozen, current=snapshot_inputs(db, organisation))
    assert source["id"] in {policy["id"] for policy in effective["policies"]}


def test_draft_fingerprint_tracks_live_bound_inputs(h):
    draft = h.shift(h.workspace("Live fingerprint"), people=[])["workspace"]
    with transaction(h.app.state.engine) as db:
        before = fingerprint(db, db.get(m.Workspace, draft["id"]))
    h.policy({"kind": "restriction"}, {"person_id": h.seed["people"][0]})
    with transaction(h.app.state.engine) as db:
        after_rule = fingerprint(db, db.get(m.Workspace, draft["id"]))
    assert after_rule != before
    h.command("coordinator", "availability.record", {"person_id": h.seed["people"][0], "kind": "recorded_leave",
        "start": "2026-10-04T00:00:00+03:00", "end": "2026-10-05T00:00:00+03:00", "private_reason": "test leave"})
    with transaction(h.app.state.engine) as db:
        after_leave = fingerprint(db, db.get(m.Workspace, draft["id"]))
    assert after_leave != after_rule
    h.policy({"kind": "max_hours", "hours": 80, "window": "week"})
    with transaction(h.app.state.engine) as db:
        assert fingerprint(db, db.get(m.Workspace, draft["id"])) != after_leave


@pytest.mark.parametrize("with_sessions", [False, True], ids=["empty", "with-sessions"])
def test_single_and_batch_fingerprints_share_the_live_overlay(h, with_sessions):
    """Every read path hashes the same effective frozen-plus-live draft inputs."""
    person = h.seed["people"][0]
    draft = h.workspace("Fingerprint invariant")
    if with_sessions:
        draft = h.shift(draft, people=[person])["workspace"]
    unrelated = h.workspace("Unrelated fingerprint draft")

    def values(workspace):
        with transaction(h.app.state.engine) as db:
            row = db.get(m.Workspace, workspace["id"])
            single = fingerprint(db, row)
            batch = fingerprints(db, [row])[row.id]
            stored = (row.validation or {}).get("fingerprint")
            return single, batch, stored

    before = values(draft)
    assert before[0] == before[1]

    safety = h.policy({"kind": "restriction"}, {"person_id": person})
    non_safety = h.policy({"kind": "max_hours", "hours": 80, "window": "week"}, exception=True)
    exception = h.command("coordinator", "exception.create", {
        "policy_id": non_safety["id"], "person_id": person,
        "starts_on": "2026-10-04", "ends_on": "2026-10-11", "reason": "Fingerprint invariant",
    })["record"]
    approved = h.command("approver", "exception.approve", {"reason": "Independent invariant review"},
                         exception["id"], exception["revision"])["record"]
    assert approved["status"] == "approved"
    h.command("coordinator", "availability.record", {
        "person_id": person, "kind": "recorded_leave", "start": "2026-10-04T00:00:00+03:00",
        "end": "2026-10-05T00:00:00+03:00", "private_reason": "Fingerprint invariant",
    })
    checked = h.lifecycle(draft, "validate")["workspace"]
    after = values(checked)
    assert after[0] == after[1] == after[2]
    assert after[0] != before[0]
    assert safety["status"] == "active"

    coordinator = h.detail(checked)["current_fingerprint"]
    approver = h.get("approver", f"/api/workspaces/{checked['id']}")["current_fingerprint"]
    assert coordinator == approver == after[0]

    h.shift(unrelated, people=[h.seed["people"][1]])
    assert values(checked) == after


def test_draft_snapshot_with_unassigned_person_is_byte_identical_from_prepared_inputs(h):
    assigned, unassigned = h.seed["people"][:2]
    draft = h.shift(h.workspace("Prepared people snapshot"), people=[assigned])["workspace"]
    with transaction(h.app.state.engine) as db:
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        workspace = db.get(m.Workspace, draft["id"])
        shared = snapshot_inputs(db, organisation)
        prepared = domain_snapshot(db, workspace, shared_inputs=shared)
        fresh = domain_snapshot(db, workspace)

    assert prepared == fresh
    assert snapshot_hash(prepared) == snapshot_hash(fresh)
    assert unassigned in prepared["people"]


def test_safety_merge_contract_declares_every_kind_and_catalogue_slot():
    for kind in NEVER_OVERRIDDEN:
        assert safety_merge_policy(kind, None) in {"max", "min", "keep_both"}
    for kind, fields in SAFETY_STRICTNESS.items():
        for field in fields:
            assert safety_merge_policy(kind, field) in {"max", "min"}
    entries = [*RULE_CATALOGUE, *_V2_ENTRIES.values()]
    for entry in entries:
        for slots in entry["numbers"].values():
            for slot in slots:
                if slot["kind"] in NEVER_OVERRIDDEN:
                    assert safety_merge_policy(slot["kind"], slot.get("field")) in {"max", "min", "keep_both"}


def test_strictest_reader_keeps_differently_scoped_safety_obligations():
    frozen = {"id": "same", "revision": 1, "status": "active", "active": True,
              "definition": {"scope": {"person_id": "a"}, "rule": {"kind": "min_rest", "hours": 11}}}
    live = {"id": "same", "revision": 2, "status": "active", "active": True,
            "definition": {"scope": {"person_id": "b"}, "rule": {"kind": "min_rest", "hours": 12}}}
    merged = _strictest_policy(frozen, live, "min_rest")
    assert len(merged) == 2 and merged[0]["id"] != merged[1]["id"]


def test_retired_live_safety_revision_is_not_added_to_draft_overlay(h):
    draft = h.workspace("Retired live rule")
    policy = h.policy({"kind": "restriction"})
    h.command("approver", "policy.retire", {"reason": "Synthetic retirement"}, policy["id"], policy["revision"])
    snapshot = h.snapshot(draft)
    assert policy["id"] not in {row["id"] for row in snapshot["policies"]}


def test_resource_pool_is_live_for_drafts_and_stale_but_published_evidence_stays_frozen(h):
    from .test_resources_calendars import pool, typ

    resource = pool(h, capacity=2)
    duty = typ(h, resource, resources=[{"resource_pool_id": resource["id"], "units": 2}])
    draft = h.shift(h.workspace("Live resource draft"), typ=duty["id"])["workspace"]
    before = h.detail(draft)
    assert before["workspace"]["validation_current"]

    published = h.publish(h.shift(h.workspace("Frozen resource publication"), typ=duty["id"])["workspace"])
    publication_id = published["publication_id"]
    issued = h.get("coordinator", "/api/publications/" + publication_id)
    issued_snapshot = deepcopy(issued["snapshot"])
    issued_validation = deepcopy(issued["original_validation"])
    current = h.get("admin", "/api/catalogues")["resource_pools"]
    changed = next(row for row in current if row["id"] == resource["id"])
    h.configure("resource_pools", {"name": changed["name"], "starts_on": changed["starts_on"], "capacity": 1},
                changed["id"], changed["revision"])

    after = h.detail(draft)
    assert not after["workspace"]["validation_current"]
    unchanged = h.get("coordinator", "/api/publications/" + publication_id)
    # 730ead030 / 6c34ffc9a preserve issued evidence; current-read behavior is covered by
    # test_resources_calendars::test_resource_recheck_after_approval_and_frozen_history and
    # test_postgres::test_postgres_pooled_capacity_calendar_and_frozen_history.
    assert unchanged["snapshot"] == issued_snapshot
    assert unchanged["snapshot"]["resource_pools"][resource["id"]]["capacity"] == 2
    assert unchanged["original_validation"] == issued_validation
    current = h.get("coordinator", "/api/publications/" + publication_id + "/coverage")
    finding_codes = {finding["code"] for finding in current["evaluation"]["findings"]}
    assert finding_codes & {"RESOURCE_INACTIVE", "POOLED_RESOURCE_CAPACITY"}

    with transaction(h.app.state.engine) as db:
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        current_inputs = snapshot_inputs(db, organisation)
        draft_row = db.get(m.Workspace, draft["id"])
        published_row = db.get(m.Workspace, published["workspace"]["id"])
        draft_inputs = verify(latest(db, draft_row.id))
        published_inputs = verify(latest(db, published_row.id))
        assert live_safety_inputs(db, draft_row, draft_inputs, current=current_inputs)["resource_pools"][resource["id"]]["capacity"] == 1
        assert live_safety_inputs(db, published_row, published_inputs, current=current_inputs)["resource_pools"][resource["id"]]["capacity"] == 1


def test_qa_2027_legacy_draft_capture_unblocks_refresh_and_generation(h):
    with transaction(h.app.state.engine, write=True) as db:
        actor_id = h.seed["identities"]["coordinator"]
        workspace = m.Workspace(id=m.uid(), created_at=m.now(), department_id=h.seed["department_id"],
                                created_by=actor_id, last_edited_by=actor_id, name="QA 2027 baseline",
                                starts_on=date(2027, 10, 3), ends_on=date(2027, 10, 10),
                                status="draft", revision=1, content_revision=1)
        db.add(workspace)
        db.flush()
        created = {"id": workspace.id, "revision": workspace.revision}

    captured = h.command("coordinator", "workspace.baseline.capture",
                         {"reason": "Capture QA 2027 draft baseline"},
                         created["id"], created["revision"])
    assert captured["baseline"]["snapshot_hash"] == captured["snapshot_hash"]
    assert captured["baseline"]["scope"] == "department"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.AuditEvent.id).where(
            m.AuditEvent.action == "workspace.baseline.capture",
            m.AuditEvent.target_id == created["id"]))

    with transaction(h.app.state.engine, write=True) as db:
        legacy = m.Workspace(id=m.uid(), created_at=m.now(), department_id=h.seed["department_id"],
                             created_by=h.seed["identities"]["coordinator"], last_edited_by=h.seed["identities"]["coordinator"],
                             name="QA 2027 refresh baseline", starts_on=date(2027, 10, 3), ends_on=date(2027, 10, 10),
                             status="draft", revision=1, content_revision=1)
        db.add(legacy)
        db.flush()
        legacy_id, legacy_revision = legacy.id, legacy.revision
    for preview in (h.get("coordinator", f"/api/workspaces/{legacy_id}/baseline/refresh-preview", status=409),
                    h.command("coordinator", "workspace.baseline.refresh.preview", {}, legacy_id, legacy_revision, status=409)):
        assert preview["error"]["code"] == "BASELINE_MISSING"
    with transaction(h.app.state.engine) as db:
        assert latest(db, legacy_id) is None
    first = h.command("coordinator", "workspace.baseline.capture", {}, legacy_id, legacy_revision)
    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, legacy_id, legacy_revision)
    assert preview["baseline"]["id"] == first["baseline"]["id"]
    job = h.command("coordinator", "job.create",
                    {"workspace_id": legacy_id, "kind": "generation"},
                    revision=legacy_revision)["job"]
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job["id"])
        assert row.input_snapshot["baseline"]["hash"] == preview["baseline"]["snapshot_hash"]


def test_capture_missing_changes_currency_hint_baseline_identity(h):
    with transaction(h.app.state.engine, write=True) as db:
        actor_id = h.seed["identities"]["coordinator"]
        workspace = m.Workspace(id=m.uid(), created_at=m.now(), department_id=h.seed["department_id"],
                                created_by=actor_id, last_edited_by=actor_id, name="Missing baseline hint",
                                starts_on=date(2027, 10, 3), ends_on=date(2027, 10, 10),
                                status="draft", revision=1, content_revision=1)
        db.add(workspace)
        db.flush()
        workspace_id, revision = workspace.id, workspace.revision
        before = currency_hint(db, workspace)
    assert before["baseline"] == [None, None]

    captured = h.command("coordinator", "workspace.baseline.capture", {"reason": "Capture missing hint"},
                         workspace_id, revision)
    with transaction(h.app.state.engine) as db:
        after = currency_hint(db, db.get(m.Workspace, workspace_id))
    assert after["baseline"] == [captured["baseline"]["id"], captured["baseline"]["snapshot_hash"]]
    assert after != before


def test_refresh_baseline_refuses_old_activation_receipt(h):
    from apps.worker.main import process_one
    from .test_contextual_feasibility import activate

    draft = h.shift(h.workspace("Refresh receipt"))["workspace"]
    policy = h.command("coordinator", "policy.create", {
        "name": "Refresh receipt rule", "owner": "FM coordinator", "source": "Baseline stamp regression",
        "starts_on": "2026-01-01", "definition": {"rule": {"kind": "restriction"}},
    })["record"]
    job = h.command("approver", "job.create", {
        "workspace_id": draft["id"], "kind": "feasibility",
        "rule_changes": [{"policy_id": policy["id"], "expected_revision": policy["revision"]}],
    }, revision=draft["revision"])["job"]
    assert process_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        before_hint = currency_hint(db, db.get(m.Workspace, draft["id"]))

    with transaction(h.app.state.engine, write=True) as db:
        active = db.scalar(select(m.Policy).where(m.Policy.status == "active"))
        active.definition = {**active.definition, "scope": {"person_ids": ["refresh-change"]}}
        active.revision += 1
    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    applied = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": preview["baseline"]["snapshot_hash"],
        "expected_comparison_hash": preview["comparison_hash"],
        "decisions": {source: "use_department" for source in preview["conflicts"]},
        "reason": "Refresh the draft baseline after reviewed rules",
    }, draft["id"], draft["revision"])
    with transaction(h.app.state.engine) as db:
        after_hint = currency_hint(db, db.get(m.Workspace, draft["id"]))
    assert applied["snapshot_hash"] != before_hint["baseline"][1]
    assert applied["workspace"]["content_revision"] == draft["content_revision"]
    assert before_hint["baseline"] != after_hint["baseline"]
    with pytest.raises(Problem) as error:
        activate(h, policy, job["id"], acknowledge=True)
    assert error.value.code == "RULE_CHECK_REQUIRED"


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_refresh_preview_keeps_unchanged_receipt_accepted(request, backend):
    from apps.worker.main import process_one
    from .test_contextual_feasibility import activate
    h = request.getfixturevalue(backend)

    draft = h.shift(h.workspace("Refresh preview receipt"))["workspace"]
    policy = h.command("coordinator", "policy.create", {
        "name": "Refresh preview receipt rule", "owner": "FM coordinator", "source": "Baseline stamp regression",
        "starts_on": "2026-01-01", "definition": {"rule": {"kind": "restriction"}},
    })["record"]
    job = h.command("approver", "job.create", {
        "workspace_id": draft["id"], "kind": "feasibility",
        "rule_changes": [{"policy_id": policy["id"], "expected_revision": policy["revision"]}],
    }, revision=draft["revision"])["job"]
    assert process_one(h.app.state.engine)
    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    with transaction(h.app.state.engine) as db:
        current = currency_hint(db, db.get(m.Workspace, draft["id"]))
    assert current["baseline"][1] == preview["baseline"]["snapshot_hash"]
    decision = activate(h, policy, job["id"], acknowledge=True)
    assert decision["records"][0]["status"] == "active"


def test_custom_baseline_expands_dependencies_and_reports_omissions(h):
    result = h.command("coordinator", "workspace.create", {
        "name": "Custom baseline", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["score"]},
    })
    baseline = result["baseline"]
    assert baseline["scope"] == "custom"
    assert set(("score", "rules", "people", "receipts")) <= set(baseline["included_sources"])
    assert set(("auto", "display")) <= set(baseline["omitted_sources"])
    assert baseline["dependency_closure"]["score"] == ["rules", "people"]


def test_baseline_scope_and_refresh_contracts_fail_closed_and_permissions_are_explicit(h):
    h.command("coordinator", "workspace.create", {
        "name": "Invalid baseline", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["unknown"]},
    }, status=422)
    created = h.workspace("Refresh permissions")
    h.command("approver", "workspace.baseline.refresh.preview", {}, created["id"], created["revision"], status=403)
    h.command("staff", "workspace.baseline.refresh.preview", {}, created["id"], created["revision"], status=403)
    preview = h.get("coordinator", f"/api/workspaces/{created['id']}/baseline/refresh-preview")
    h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_comparison_hash": preview["comparison_hash"],
        "decisions": {"rules": "invalid"}, "reason": "Reject malformed decision"
    }, created["id"], created["revision"], status=422)
    h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": created["snapshot_hash"], "reason": "A saved baseline alone is insufficient",
    }, created["id"], created["revision"], status=422)


def test_generation_reference_fails_closed_when_baseline_hash_is_tampered(h):
    created = h.workspace("Manifest integrity")
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, created["id"])
        baseline = db.scalar(select(m.WorkspaceBaseline).where(m.WorkspaceBaseline.workspace_id == workspace.id))
        reference = projection(baseline)
        reference["hash"] = "0" * 64
        with pytest.raises(Problem) as rejected:
            verify_generation_snapshot(db, workspace, {"baseline": reference})
        assert rejected.value.code == "BASELINE_INVALID"


def test_baseline_migration_is_additive_and_forward_only():
    import importlib
    migration = importlib.import_module("migrations.versions.0142_workspace_baselines")
    assert migration.SAFETY_CLASS == "additive"
    with pytest.raises(RuntimeError, match="Forward-only"):
        migration.downgrade()


def test_refresh_preview_apply_and_conflict_decision(h):
    created = h.workspace("Refresh baseline")
    with transaction(h.app.state.engine, write=True) as db:
        policy = db.scalar(select(m.Policy).where(m.Policy.status == "active"))
        policy.definition = {**policy.definition, "scope": {"person_ids": ["department-change"]}}
        policy.revision += 1
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1

    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, created["id"], created["revision"])
    read_preview = h.get("coordinator", f"/api/workspaces/{created['id']}/baseline/refresh-preview")
    assert read_preview["changes"] == preview["changes"] and read_preview["conflicts"] == preview["conflicts"]
    assert "rules" in preview["conflicts"] or any(item["source"] == "rules" for item in preview["changes"])
    # A department-only change is accepted without a conflict choice.
    applied = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": created["snapshot_hash"],
        "expected_comparison_hash": preview["comparison_hash"],
        "decisions": {source: "use_department" for source in preview["conflicts"]},
        "reason": "Refresh the draft baseline after reviewed department changes",
    }, created["id"], created["revision"])
    assert applied["applied"] is True
    assert applied["snapshot_hash"] != created["snapshot_hash"]
    assert applied["workspace"]["revision"] == created["revision"] + 1


def conflicting_rule_draft(h, *, mandatory=True):
    local = h.policy({"kind": "max_hours", "hours": 60, "window": "week"}, severity="advisory")
    draft = h.workspace("Review conflicting rule changes")
    draft = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": local["id"], "mode": "set", "amount": 55, "reason": "Keep the local workload limit",
    }, draft["id"], draft["revision"])["workspace"]
    department = (h.policy({"kind": "restriction"}, {"person_id": h.seed["people"][0]}) if mandatory else
                  h.policy({"kind": "max_duties", "maximum": 3, "window": "week"}, severity="advisory"))
    return h.detail(draft)["workspace"], local, department


def refresh_state(h, draft):
    """Authoritative workspace, immutable rows and successful baseline audit events."""
    from apps.api.serialization import record

    with transaction(h.app.state.engine) as db:
        return (record(db.get(m.Workspace, draft["id"])),
                db.execute(select(m.WorkspaceBaseline.id, m.WorkspaceBaseline.payload_hash).where(
                    m.WorkspaceBaseline.workspace_id == draft["id"]).order_by(m.WorkspaceBaseline.workspace_revision,
                                                                              m.WorkspaceBaseline.created_at)).all(),
                db.execute(select(m.AuditEvent.action, m.AuditEvent.reason, m.AuditEvent.detail).where(
                    m.AuditEvent.target_id == draft["id"], m.AuditEvent.action.like("workspace.baseline.%")
                ).order_by(m.AuditEvent.created_at, m.AuditEvent.id)).all())


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_only_the_reviewed_rule_comparison_can_update_the_draft(h):
    draft, local, safety = conflicting_rule_draft(h)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    reason = "Accept the reviewed department rules and retain the local workload limit"

    def apply(review, *, status=200, choice="use_department", revision=None):
        return h.command("coordinator", "workspace.baseline.refresh.apply", {
            "expected_comparison_hash": review["comparison_hash"], "decisions": {"rules": choice}, "reason": " " * 520 + reason + "  ",
        }, draft["id"], review["revision"] if revision is None else revision, status=status)

    first = h.get("coordinator", path)
    assert first["conflicts"] == ["rules"]
    extra = h.policy({"kind": "max_duties", "maximum": 4, "window": "week"}, severity="advisory")
    fresh = h.get("coordinator", path)
    assert fresh["baseline"] == first["baseline"] and fresh["revision"] == first["revision"]
    assert fresh["conflicts"] == first["conflicts"] and fresh["comparison_hash"] != first["comparison_hash"]
    before = refresh_state(h, draft)
    assert apply(first, status=409)["error"]["code"] == "STALE_BASELINE"
    assert apply(fresh, choice="keep_draft", status=409)["error"]["code"] == "SAFETY_RULE"
    assert refresh_state(h, draft) == before

    result = apply(fresh)
    workspace, baselines, events = refresh_state(h, draft)
    assert workspace["revision"] == draft["revision"] + 1
    assert workspace["rule_adjustments"] == before[0]["rule_adjustments"] == fresh["local_adjustments"]
    assert workspace["target_overrides"] == before[0]["target_overrides"]
    assert baselines[:-1] == before[1] and baselines[-1] == (result["baseline"]["id"], result["snapshot_hash"])
    (action, saved_reason, detail), = events
    assert action == "workspace.baseline.refresh.apply" and saved_reason == result["reason"] == reason
    assert detail["baseline_refresh"] == {"comparison_hash": fresh["comparison_hash"], "decisions": {"rules": "use_department"},
                                         "conflicts": ["rules"], "snapshot_hash": result["snapshot_hash"]}
    policies = {row["id"]: row["definition"] for row in h.snapshot(result["workspace"])["policies"]}
    assert policies[local["id"]]["rule"]["hours"] == 55
    assert policies[safety["id"]]["rule"]["kind"] == "restriction" and policies[safety["id"]]["severity"] == "mandatory"
    assert policies[extra["id"]]["rule"]["maximum"] == 4

    with transaction(h.app.state.engine) as db:
        frozen = {p["id"]: p["definition"] for p in verify(latest(db, draft["id"]))["policies"]}
    assert frozen[safety["id"]]["rule"]["kind"] == "restriction" and frozen[extra["id"]]["rule"]["maximum"] == 4
    assert frozen[local["id"]]["rule"]["hours"] == 60
    after = refresh_state(h, draft)
    stale = apply(fresh, status=409)["error"]
    assert stale["code"] == "STALE_REVISION" and not stale["details"]["recoverable"]
    assert apply(fresh, revision=workspace["revision"], status=409)["error"]["code"] == "STALE_BASELINE"
    assert refresh_state(h, draft) == after


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_refresh_keeps_an_advisory_conflict_without_baking_in_local_adjustments(h):
    draft, local, newly_added = conflicting_rule_draft(h, mandatory=False)
    other = h.workspace("Separate draft")
    unrelated = h.policy({"kind": "max_duties", "maximum": 1, "window": "week"}, workspace_id=other["id"])
    review = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    rules, = [item for item in review["changes"] if item["source"] == "rules"]
    assert rules["status"] == "conflict" and not rules["safety"]
    changed = {item["id"]: item for item in rules["rule_changes"]}
    assert unrelated["id"] not in changed and unrelated["name"] not in str(review)
    assert changed[newly_added["id"]]["baseline"] == [] and changed[newly_added["id"]]["department"][0]["definition"]["rule"]["maximum"] == 3
    assert changed[local["id"]]["draft"][0]["definition"]["rule"]["hours"] == 55
    adjustments = refresh_state(h, draft)[0]["rule_adjustments"]
    result = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_comparison_hash": review["comparison_hash"], "decisions": {"rules": "keep"},
        "reason": "Retain the reviewed advisory limits",
    }, draft["id"], review["revision"])
    with transaction(h.app.state.engine) as db:
        frozen = {p["id"]: p["definition"]["rule"] for p in verify(latest(db, draft["id"]))["policies"]}
    evaluated = {p["id"]: p["definition"]["rule"] for p in h.snapshot(result["workspace"])["policies"]}
    assert newly_added["id"] not in frozen and newly_added["id"] not in evaluated
    assert unrelated["id"] in frozen and unrelated["id"] not in evaluated
    assert frozen[local["id"]]["hours"] == 60 and evaluated[local["id"]]["hours"] == 55
    state, _, events = refresh_state(h, draft)
    assert result["workspace"]["rule_adjustments"] == state["rule_adjustments"] == adjustments
    assert h.detail(draft)["workspace"]["rule_adjustments"] == draft["rule_adjustments"]
    assert events[-1].detail["baseline_refresh"]["decisions"] == {"rules": "keep_draft"}


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_department_only_mandatory_addition_must_reach_the_immutable_baseline(h):
    draft = h.workspace()
    policy = h.stored_advisory_safety({"kind": "restriction"}, {"person_id": h.seed["people"][0]})
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    review = h.get("coordinator", path)
    rule, = [item for item in review["changes"] if item["source"] == "rules"]
    assert rule["status"] == "department" and rule["safety"]
    change, = [r for r in rule["rule_changes"] if r["id"] == policy["id"]]
    from packages.domain.conditions import active_rules
    effective, = [p for p in active_rules(h.snapshot(draft)) if p["id"] == policy["id"]]
    assert change["baseline"] == [] and change["department"] == change["draft"]
    shown, = change["draft"]
    assert shown["definition"]["rule"] == effective["definition"]["rule"]
    assert shown["definition"]["severity"] == effective["definition"]["severity"] == "mandatory"
    decision = {"expected_comparison_hash": review["comparison_hash"], "reason": "Adopt the new department restriction"}
    before = refresh_state(h, draft)
    refused = h.command("coordinator", "workspace.baseline.refresh.apply", {**decision, "decisions": {"rules": "keep"}},
                        draft["id"], review["revision"], status=409)
    assert refused["error"]["code"] == "SAFETY_RULE" and refresh_state(h, draft) == before
    saved = h.command("coordinator", "workspace.baseline.refresh.apply", decision, draft["id"], review["revision"])
    with transaction(h.app.state.engine) as db:
        frozen = verify(latest(db, draft["id"]))["policies"]
    for policies in (frozen, h.snapshot(saved["workspace"])["policies"]):
        assert any(p["id"] == policy["id"] and p["definition"]["rule"]["kind"] == "restriction" for p in policies)


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_baseline_review_respects_sandbox_visibility_and_edit_authority(h):
    from apps.api.auth import authenticate
    from apps.api.services.workspace_access import append_access
    from .governance_support import identity

    identity(h, "peer_planner", ["coordinator"])
    local = h.policy({"kind": "max_hours", "hours": 60, "window": "week"}, severity="advisory")
    token = h.client("coordinator").cookies.get("rota_session")
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, token, settings=h.settings)
        row = m.Workspace(id=m.uid(), created_at=m.now(), department_id=actor.department_id,
                          created_by=actor.identity_id, last_edited_by=actor.identity_id, name="Planning exercise",
                          starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11), status="draft", revision=1, content_revision=1)
        db.add(row)
        db.flush()
        append_access(db, actor, row, "shared", "sandbox", "Shared planning exercise")
        draft = {"id": row.id, "revision": row.revision}
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    before = refresh_state(h, draft)
    for role in ("coordinator", "peer_planner"):
        assert h.get(role, path, status=409)["error"]["code"] == "BASELINE_MISSING"
        assert h.command(role, "workspace.baseline.refresh.preview", {}, draft["id"], 1, status=409)["error"]["code"] == "BASELINE_MISSING"
    denied = h.command("peer_planner", "workspace.baseline.capture", {}, draft["id"], 1, status=403)
    assert denied["error"]["code"] == "DRAFT_OWNER_ONLY" and refresh_state(h, draft) == before
    captured = h.command("coordinator", "workspace.baseline.capture", {}, draft["id"], 1)
    assert refresh_state(h, draft)[1] == [(captured["baseline"]["id"], captured["snapshot_hash"])]

    draft = h.command("coordinator", "workspace.rule_adjust", {"policy_id": local["id"], "mode": "set",
                      "amount": 55, "reason": "Set a draft limit"}, draft["id"], 1)["workspace"]
    h.lifecycle(draft, "validate")
    draft = h.detail(draft)["workspace"]
    h.policy({"kind": "max_duties", "maximum": 3, "window": "week"}, severity="advisory")
    before = refresh_state(h, draft)
    review = h.get("peer_planner", path)
    assert review["can_apply"] is False
    assert h.command("peer_planner", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"]) == review
    assert refresh_state(h, draft) == before
    decision = {"expected_comparison_hash": review["comparison_hash"], "decisions": {"rules": "keep_draft"},
                "reason": "Retain the reviewed sandbox limits"}
    denied = h.command("peer_planner", "workspace.baseline.refresh.apply", decision, draft["id"], draft["revision"], status=403)
    assert denied["error"]["code"] == "DRAFT_OWNER_ONLY" and refresh_state(h, draft) == before
    with transaction(h.app.state.engine) as db:
        refusals = db.scalars(select(m.AuditEvent.detail).where(m.AuditEvent.action == "command.refused",
                              m.AuditEvent.target_id == draft["id"])).all()
        assert {event["command_kind"] for event in refusals if event["error_code"] == "DRAFT_OWNER_ONLY"} == {
            "workspace.baseline.refresh.apply", "workspace.baseline.capture"}
        assert not db.scalar(select(m.CommandReceipt.id).where(m.CommandReceipt.command_kind == "workspace.baseline.refresh.preview"))
    copied = h.command("peer_planner", "workspace.create", {"name": "Separate planning exercise",
        "source_workspace_id": draft["id"], "source_revision": draft["revision"], "starts_on": draft["starts_on"],
        "ends_on": draft["ends_on"], "visibility": "private", "purpose": "sandbox"})["workspace"]
    assert copied["id"] != draft["id"] and refresh_state(h, draft) == before
    review = h.get("coordinator", path)
    assert review["can_apply"] is True
    decision["expected_comparison_hash"] = review["comparison_hash"]
    saved = h.command("coordinator", "workspace.baseline.refresh.apply", decision, draft["id"], draft["revision"])
    assert saved["workspace"]["revision"] == draft["revision"] + 1
    state, _, events = refresh_state(h, draft)
    assert saved["workspace"]["rule_adjustments"] == state["rule_adjustments"] == before[0]["rule_adjustments"]
    assert h.detail(draft)["workspace"]["rule_adjustments"] == draft["rule_adjustments"]
    assert events[-1].reason == decision["reason"]

    private_path = f"/api/workspaces/{copied['id']}/baseline/refresh-preview"
    h.get("coordinator", private_path, status=404)
    h.command("coordinator", "workspace.baseline.refresh.preview", {}, copied["id"], copied["revision"], status=404)
    h.policy({"kind": "max_duties", "maximum": 4, "window": "week"}, severity="advisory")
    private_review = h.get("peer_planner", private_path)
    reason = "Retain the privately reviewed baseline"
    private_result = h.command("peer_planner", "workspace.baseline.refresh.apply", {
        "expected_comparison_hash": private_review["comparison_hash"], "reason": " " * 520 + reason,
        "decisions": {group: "use_department" for group in private_review["conflicts"]},
    }, copied["id"], private_review["revision"])
    assert private_result["reason"] == reason
    events = refresh_state(h, copied)[2]
    assert events[-1].reason == "Private draft operation" and events[-1].detail == {"private": True}


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_another_authorized_coordinator_can_refresh_the_integrated_rota(h):
    from .test_planning_groups_drafts import settings

    settings(h)
    workspace = h.workspace()
    workspace = h.command("admin", "workspace.designate", {"reason": "Use the shared department rota"},
                          workspace["id"], workspace["revision"])["workspace"]
    assert workspace["purpose"] == "integrated" and workspace["created_by"] != h.seed["identities"]["admin"]
    policy = h.policy({"kind": "max_duties", "maximum": 4, "window": "week"}, severity="advisory")
    review = h.get("admin", f"/api/workspaces/{workspace['id']}/baseline/refresh-preview")
    applied = h.command("admin", "workspace.baseline.refresh.apply", {"expected_comparison_hash": review["comparison_hash"],
                        "reason": "Accept the department limit"}, workspace["id"], review["revision"])
    with transaction(h.app.state.engine) as db:
        saved = verify(latest(db, workspace["id"]))
    assert any(row["id"] == policy["id"] for row in saved["policies"])
    assert applied["workspace"]["last_edited_by"] == h.seed["identities"]["admin"]


def test_refresh_writes_the_inputs_it_checked_even_if_the_department_changes_during_apply(h, monkeypatch):
    from apps.api import workspace_baselines

    draft = h.workspace("Use the checked display settings")
    department_id = h.seed["department_id"]
    reviewed = {"autoschedule_animation": {"mode": "off"}}
    later = {"autoschedule_animation": {"mode": "fly"}}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, department_id).display_settings = reviewed
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    read_inputs = workspace_baselines.snapshot_inputs

    def edit_after_read(db, organisation):
        inputs = read_inputs(db, organisation)
        db.get(m.Department, department_id).display_settings = later
        db.flush()
        return inputs

    monkeypatch.setattr(workspace_baselines, "snapshot_inputs", edit_after_read)
    result = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_comparison_hash": preview["comparison_hash"], "reason": "Adopt the display settings just reviewed",
    }, draft["id"], preview["revision"])
    with transaction(h.app.state.engine) as db:
        baseline = latest(db, draft["id"])
        assert baseline.id == result["baseline"]["id"]
        assert verify(baseline)["departments"][department_id]["display_settings"] == reviewed
        assert db.get(m.Department, department_id).display_settings == later


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_baseline_freezes_settings_but_keeps_department_row_live(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = {"scoring": {"wish_debt_cap": 2, "wish_budget_points": 10}}
        department.display_settings = {"autoschedule_animation": {"mode": "off"}}
    h.command("staff", "wish.create", {"person_id": h.seed["people"][0], "kind": "prefer_off",
        "first_day": "2026-10-05", "last_day": "2026-10-05", "points": 1})
    draft = h.workspace("Frozen settings, live calendar")
    before = h.snapshot(draft)
    frozen = before["generation_options"]
    assert before["wishes"]
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = {"scoring": {"wish_debt_cap": 7, "wish_budget_points": 0}}
        department.weekend_days = [0, 1]
        department.name = "Live department name"
        calendar = m.OperatingCalendar(department_id=department.id, name="Live operating calendar",
                                       starts_on=date(2026, 1, 1), definition={})
        db.add(calendar)
        db.flush()
        department.operating_calendar_id = calendar.id
        department.revision += 1
        calendar_id = calendar.id
    snapshot = h.snapshot(draft)
    assert snapshot["generation_options"] == frozen
    assert snapshot["wishes"] == before["wishes"]
    assert snapshot["fairness_strengths"] == before["fairness_strengths"]
    assert snapshot["department"]["weekend_days"] == [0, 1]
    assert snapshot["department"]["operating_calendar_id"] == calendar_id
    assert snapshot["department"]["name"] == "Live department name"
    # Captured generation defaults are exposed alongside the captured display settings.
    assert snapshot["department"]["generation_defaults"] == frozen
    assert snapshot["department"]["generation_defaults"]["scoring"]["wish_debt_cap"] == 2
    with transaction(h.app.state.engine) as db:
        from apps.api.serialization import record
        from apps.api.services.jobs import baseline_generation_context
        workspace = db.get(m.Workspace, draft["id"])
        assert snapshot["department"] == {**record(db.get(m.Department, workspace.department_id)),
            "generation_defaults": before["department"]["generation_defaults"],
            "display_settings": before["department"]["display_settings"]}
        defaults, _ = baseline_generation_context(db, workspace)
        assert defaults.scoring.wish_debt_cap == frozen["scoring"]["wish_debt_cap"]
        assert domain_snapshot(db, workspace, operational=True)["generation_options"] == frozen
        current = domain_snapshot(db, workspace, current_scheduling=True)
        assert current["generation_options"]["scoring"]["wish_debt_cap"] == 7
        assert current["department"]["generation_defaults"] == current["generation_options"]
        goals = domain_snapshot(db, workspace, current_goals=True)
        assert goals["department"]["generation_defaults"] == goals["generation_options"] == frozen
        assert goals["fairness_strengths"] == snapshot["fairness_strengths"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, draft["id"]).status = "submitted"
    assert h.snapshot(draft)["department"]["generation_defaults"] == frozen


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_legacy_draft_settings_follow_live_department(h):
    with transaction(h.app.state.engine, write=True) as db:
        actor_id = db.scalar(select(m.Identity.id).limit(1))
        workspace = m.Workspace(created_by=actor_id, last_edited_by=actor_id, department_id=h.seed["department_id"],
            name="Legacy settings control",
            starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11), status="draft")
        db.add(workspace)
        db.flush()
        draft = {"id": workspace.id}
        db.get(m.Department, h.seed["department_id"]).generation_defaults = {"scoring": {"wish_debt_cap": 7}}
    options = h.snapshot(draft)["generation_options"]
    assert options["scoring"]["wish_debt_cap"] == 7
    assert h.get("coordinator", f"/api/jobs?workspace_id={draft['id']}")["generation_defaults"] == options
    with transaction(h.app.state.engine) as db:
        assert domain_snapshot(db, db.get(m.Workspace, draft["id"]), current_goals=True)["generation_options"] == options


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_live_department_changes_do_not_drift_frozen_settings(h):
    draft = h.workspace("Live calendar drift")
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.weekend_days = [0, 1]
        department.revision += 1
        workspace = db.get(m.Workspace, draft["id"])
        baseline = latest(db, workspace.id)
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
        _, _, changes = _diff(baseline, workspace, current)
        assert not {item["source"] for item in changes} & {"score", "auto", "display"}


def set_review_time(h, duty, start):
    definition = {**duty["definition"], "default_timing": {"start_time": start, "end_time": "12:00"}}
    return h.configure("assignment_types", {"name": duty["name"], "starts_on": duty["starts_on"], "definition": definition},
                       duty["id"], duty["revision"])["record"]


def duty_review_draft(h, booked=False):
    duty = h.configure("assignment_types", {"name": "Timed duty", "starts_on": "2020-01-01",
        "definition": {"default_timing": {"start_time": "08:00", "end_time": "12:00"}}})["record"]
    room = next(row for row in h.get("admin", "/api/catalogues")["locations"] if row["id"] == h.seed["locations"][0])
    value = {key: room[key] for key in ("name", "starts_on", "location_type_id", "parent_id", "calendar_id")}
    room = h.configure("locations", {**value, "capacity": 4}, room["id"], room["revision"])["record"]
    draft = h.workspace("Review duty and place")
    if booked:
        draft = h.shift(draft, typ=duty["id"], people=[])["workspace"]
    room = h.configure("locations", {**value, "capacity": 2}, room["id"], room["revision"])["record"]
    return draft, set_review_time(h, duty, "09:00"), room


def series_review_draft(h):
    from .test_resources_calendars import update
    from .test_series_reconciliation import template

    field = {"key": "track", "label": "Track", "kind": "choice", "options": ["Early", "Late"]}
    duty = h.configure("assignment_types", {"name": "Series duty", "starts_on": "2020-01-01",
        "definition": {"fields": [field]}})["record"]
    first, second = h.seed["people"][:2]
    definition = {"anchor": "2026-10-04", "days": [{"weekday": 5, "start_time": "19:00", "end_time": "20:00"}],
        "attributes": {"track": "Early"}, "default_person_ids": [first], "service_ids": [h.seed["services"][0]]}
    series = template(h, assignment_type_id=duty["id"], definition=definition)
    draft = h.shift(h.workspace("Review a recurring duty"), typ=duty["id"], people=[])["workspace"]
    series = update(h, "recurring_series", series, definition={**series["definition"], "attributes": {"track": "Late"},
                                                              "default_person_ids": [second]})
    with transaction(h.app.state.engine) as db:
        names = [db.get(m.Person, i).display_name for i in (first, second)]
    return draft, duty, series, names


def narrow_review_type(h, duty):
    from .test_resources_calendars import update
    field, = duty["definition"]["fields"]
    return update(h, "assignment_types", duty, definition={**duty["definition"], "fields": [{**field, "options": ["Late"]}]})


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("choice", ["use_department", "keep_draft"])
def test_booked_type_and_saved_series_can_be_reviewed_and_reconciled(h, choice, monkeypatch):
    from apps.api import workspace_baselines as baselines
    from .test_resources_calendars import update
    draft, duty, series, names = series_review_draft(h)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    first = h.get("coordinator", path)
    narrow_review_type(h, duty)
    original = baselines.snapshot_inputs

    def stored_inputs(db, org):
        inputs = original(db, org)
        row = inputs["types"][duty["id"]]
        field, = row["definition"]["fields"]
        inputs["types"][duty["id"]] = {**row, "definition": {**row["definition"],
            "fields": [{**field, "historical_member": "Additional stored metadata"}]}}
        return inputs

    monkeypatch.setattr(baselines, "snapshot_inputs", stored_inputs)
    fresh = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    assert fresh["changes"] == h.get("coordinator", path)["changes"]
    assert first["comparison_hash"] != fresh["comparison_hash"]
    for review in (first, fresh):
        group, = [g for g in review["changes"] if g["source"] == "duties"]
        item, = [d for d in group["duty_changes"] if d["id"] == series["id"]]
        assert bool(item.get("draft_attributes_incompatible")) == (review is fresh)
        fields = {f["path"][-1]: [f[k] for k in ("baseline", "department", "draft")] for f in item["fields"]}
        assert fields["track"] == ["Early", "Late", "Early"]
        assert fields["default_person_ids"] == [[names[0]], [names[1]], [names[0]]]
        assert all(i not in str(item) for i in h.seed["people"][:2])
        assert "historical_member" not in str(review) and "Additional stored metadata" not in str(review)
    before = refresh_state(h, draft)

    def apply(review, status):
        return h.command("coordinator", "workspace.baseline.refresh.apply", {"expected_comparison_hash": review["comparison_hash"],
            "decisions": {"duties": choice}, "reason": "  Reconcile the series and type  "},
            draft["id"], draft["revision"], status=status)

    assert apply(first, 409)["error"]["code"] == "STALE_BASELINE" and refresh_state(h, draft) == before
    saved = apply(fresh, 200)
    use = choice == "use_department"
    with transaction(h.app.state.engine) as db:
        raw = verify(latest(db, draft["id"]))
        field, = raw["types"][duty["id"]]["definition"]["fields"]
        assert field["options"] == (["Late"] if use else ["Early", "Late"])
        assert field["historical_member"] == "Additional stored metadata"
        definition = next(r["definition"] for r in raw["recurring_series"] if r["id"] == series["id"])
        assert definition["attributes"] == {"track": "Late" if use else "Early"}
        assert definition["default_person_ids"] == [h.seed["people"][1 if use else 0]]
    workspace, rows, events = refresh_state(h, draft)
    assert rows[:-1] == before[1] and rows[-1][1] == saved["snapshot_hash"] and workspace["revision"] == draft["revision"] + 1
    audit = events[-1].detail["baseline_refresh"]
    assert events[-1].reason == "Reconcile the series and type" and audit["comparison_hash"] == fresh["comparison_hash"]
    assert audit["decisions"] == {"duties": choice}
    with transaction(h.app.state.engine, write=True) as db:
        unaffiliated = m.Person(organisation_id=h.seed["organisation_id"], display_name=names[1], staff_number="SYN-OUTSIDE")
        db.add(unaffiliated)
        db.flush()
        ident = unaffiliated.id
    update(h, "recurring_series", series, definition={**series["definition"], "default_person_ids": [ident]})
    unseen = h.get("coordinator", path)
    duties, = [g["duty_changes"] for g in unseen["changes"] if g["source"] == "duties"]
    fields, = [d["fields"] for d in duties if d["id"] == series["id"]]
    assignees, = [f for f in fields if f["path"][-1] == "default_person_ids"]
    assert assignees["department"] == ["Unavailable person"] and ident not in str(unseen)


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("choice,booked", [("keep_draft", True), ("use_department", False)])
def test_duty_review_shows_and_saves_only_the_scoped_choice(h, choice, booked, monkeypatch):
    from apps.api import workspace_baselines as baselines

    draft, duty, room = duty_review_draft(h, booked)
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed["organisation_id"], name="Separate catalogue")
        db.add(other)
        db.flush()
        service = m.Service(department_id=other.id, name="Separate service", starts_on=date(2020, 1, 1))
        db.add(service)
        db.flush()
        other_id = service.id
    original_inputs = baselines.snapshot_inputs

    def extended_inputs(db, org):
        payload = original_inputs(db, org)
        row = payload["types"][duty["id"]]
        payload["types"][duty["id"]] = {**row, "definition": {**row["definition"], "unlisted": "Synthetic extra field"}}
        return payload

    monkeypatch.setattr(baselines, "snapshot_inputs", extended_inputs)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    old = h.get("coordinator", path)
    set_review_time(h, duty, "10:00")
    fresh = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    assert old["comparison_hash"] != fresh["comparison_hash"] and h.get("coordinator", path)["comparison_hash"] == fresh["comparison_hash"]
    for comparison, start in ((old, "09:00"), (fresh, "10:00")):
        changes, = [c["duty_changes"] for c in comparison["changes"] if c["source"] == "duties"]
        assert {item["id"] for item in changes} == {room["id"], duty["id"]}
        assert "Separate service" not in str(comparison) and "Synthetic extra field" not in str(comparison)
        values = {item["id"]: {tuple(f["path"]): (f["baseline"], f["department"], f["draft"]) for f in item["fields"]}
                  for item in changes}
        assert values[room["id"]]["capacity",] == (4, 2, 2)
        assert values[duty["id"]]["definition", "default_timing", "start_time"] == ("08:00", start, start if booked else "08:00")
    before = refresh_state(h, draft)

    def apply(review, status):
        return h.command("coordinator", "workspace.baseline.refresh.apply", {
            "expected_comparison_hash": review["comparison_hash"], "decisions": {"duties": choice},
            "reason": "  Reviewed the duty and place  "}, draft["id"], draft["revision"], status=status)

    assert apply(old, 409)["error"]["code"] == "STALE_BASELINE" and refresh_state(h, draft) == before
    applied = apply(fresh, 200)
    with transaction(h.app.state.engine) as db:
        saved = verify(latest(db, draft["id"]))
        assert saved["locations"][room["id"]]["capacity"] == (4 if choice == "keep_draft" else 2)
        definition = saved["types"][duty["id"]]["definition"]
        assert definition["default_timing"]["start_time"] == ("08:00" if choice == "keep_draft" else "10:00")
        assert definition["unlisted"] == "Synthetic extra field" and saved["services"][other_id]["name"] == "Separate service"
    workspace, rows, events = refresh_state(h, draft)
    assert workspace["revision"] == draft["revision"] + 1 and rows[:-1] == before[1]
    assert rows[-1][1] == applied["snapshot_hash"] and events[-1].reason == "Reviewed the duty and place"
    audit = events[-1].detail["baseline_refresh"]
    assert audit["decisions"] == {"duties": choice} and audit["comparison_hash"] == fresh["comparison_hash"]
    assert audit["snapshot_hash"] == rows[-1][1]


def test_duty_review_names_changed_references_and_keeps_the_captured_catalogue(h):
    rooms = {r["id"]: r for r in h.get("admin", "/api/catalogues?include=locations")["locations"]}
    room = rooms[h.seed["locations"][0]]
    new_type = h.configure("location_types", {"name": "Alternate place type", "starts_on": "2020-01-01"})["record"]
    draft = h.workspace("Compare place types")
    value = {key: room[key] for key in ("name", "starts_on", "capacity", "parent_id", "calendar_id")}
    h.configure("locations", {**value, "location_type_id": new_type["id"]}, room["id"], room["revision"])
    added = h.configure("services", {"name": "Additional clinic", "starts_on": "2020-01-01"})["record"]
    review = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    group, = [g for g in review["changes"] if g["source"] == "duties"]
    changes = {item["id"]: item for item in group["duty_changes"]}
    field, = changes[room["id"]]["fields"]
    assert field == {"path": ["location_type_id"], "baseline": room["location_type_id"],
                     "department": new_type["id"], "draft": room["location_type_id"]}
    types = h.get("admin", "/api/catalogues?include=location_types")["location_types"]
    old_name = next(t["name"] for t in types if t["id"] == room["location_type_id"])
    assert changes[room["id"]]["labels"] == {"baseline": {room["location_type_id"]: old_name},
        "department": {new_type["id"]: new_type["name"]}, "draft": {room["location_type_id"]: old_name}}
    assert changes[added["id"]]["name"] == added["name"]
    h.command("coordinator", "workspace.baseline.refresh.apply", {"expected_comparison_hash": review["comparison_hash"],
        "decisions": {"duties": "keep_draft"}, "reason": "Keep the saved place type and clinics"}, draft["id"], draft["revision"])
    with transaction(h.app.state.engine) as db:
        saved = verify(latest(db, draft["id"]))
        assert added["id"] not in saved["services"] and saved["locations"][room["id"]]["location_type_id"] == room["location_type_id"]
        assert db.get(m.Service, added["id"]).name == added["name"]


def test_department_frozen_fields_and_live_complement_are_exhaustive(monkeypatch):
    from types import SimpleNamespace
    from apps.api import workspace_baselines as baselines
    frozen = set().union(*baselines.DEPARTMENT_SETTING_FIELDS.values())
    fields = set(m.Department.__mapper__.column_attrs.keys())
    assert frozen <= fields

    def assert_partition(columns):
        row = {field: "live:" + field for field in columns}
        captured = {field: "captured:" + field for field in columns}
        owned = baselines.frozen_department_settings({"departments": {"department": captured}}, "department")
        live = baselines.live_department_settings(row)
        assert set(owned) == frozen
        assert not set(owned) & set(live)
        assert set(owned) | set(live) == columns
        assert {**owned, **live} == {field: ("captured:" if field in frozen else "live:") + field
                                   for field in columns}

    assert_partition(fields)
    future_columns = fields | {"future_department_setting"}
    monkeypatch.setattr(baselines, "m", SimpleNamespace(Department=SimpleNamespace(
        __mapper__=SimpleNamespace(column_attrs=dict.fromkeys(future_columns)))))
    assert_partition(future_columns)


@pytest.mark.parametrize("field,groups", [
    ("generation_defaults", {"score", "auto"}), ("display_settings", {"display"}),
])
def test_department_setting_drift_is_limited_to_its_groups(h, field, groups):
    from apps.api.workspace_baselines import DEPARTMENT_SETTING_FIELDS
    setting = {"mode": "rebalance"} if field == "generation_defaults" else {"rule_catalogue": True}
    draft = h.workspace("Check one settings group")
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        baseline = latest(db, workspace.id)
        saved = verify(baseline)
        current = deepcopy(saved)
        current["departments"]["another"] = {field: setting}
        current["departments"][workspace.department_id]["display_settings"]["unlisted_field"] = 15
        assert _diff(baseline, workspace, current)[2] == []
        current["departments"][workspace.department_id][field] = setting
        if saved["departments"][workspace.department_id][field] == setting:
            current["departments"][workspace.department_id][field] = {}
        _, _, changes = _diff(baseline, workspace, current)
        assert {item["source"] for item in changes if item["source"] in DEPARTMENT_SETTING_FIELDS} == groups


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_comparison_digest_orders_database_rows_and_preserves_setting_order(h, monkeypatch):
    from apps.api import workspace_baselines as baselines
    from .test_series_reconciliation import template
    policy = h.policy({"kind": "max_hours", "hours": 55, "window": "week"}, severity="advisory", exception=True)
    for day, person in enumerate(h.seed["people"][:2]):
        template(h, days=(day,))
        h.command("coordinator", "exception.create", {"policy_id": policy["id"], "person_id": person,
            "starts_on": "2026-10-04", "ends_on": "2026-10-11", "reason": "Historical ordering control"})
    draft = h.workspace("Repeat the comparison through separate reads")
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.display_settings = {"name_particles": ["aa", "bb"]}
        db.add(m.Department(organisation_id=department.organisation_id, name="Separate settings group"))
    first = h.get("coordinator", path)
    original = baselines.snapshot_inputs

    def reverse_rows(db, org):
        current = original(db, org)
        assert len(current["policies"]) > 1 and len(current["department_ids"]) > 1
        assert len(current["recurring_series"]) >= 2 and len(current["exceptions"]) >= 2
        for key in ("policies", "memberships", "department_ids", "recurring_series", "exceptions"):
            current[key].reverse()
        return current

    monkeypatch.setattr(baselines, "snapshot_inputs", reverse_rows)
    repeat = h.get("coordinator", path)
    assert repeat["comparison_hash"] == first["comparison_hash"] and repeat["changes"] == first["changes"]
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.display_settings = {"name_particles": ["bb", "aa"]}
    reordered = h.get("coordinator", path)
    assert reordered["comparison_hash"] != first["comparison_hash"]
    display, = [item for item in reordered["changes"] if item["source"] == "display"]
    values, = [item for item in display["setting_changes"] if item["path"] == ["name_particles"]]
    assert values["department"] == ["bb", "aa"]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_refresh_keeps_only_the_chosen_department_setting_group(h):
    original = {"scoring": {"wish_debt_cap": 2}, "mode": "fill_gaps"}
    updated = {"scoring": {"wish_debt_cap": 7}, "mode": "rebalance"}
    saved_props = [{"key": "time", "on": True}, {"key": "label", "on": True}]
    live_props = [{"key": "label", "on": True}, {"key": "time", "on": False}]
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = original
        department.display_settings = {"autoschedule_animation": {"mode": "off"}, "unlisted_field": "previous",
            "properties": [{**saved_props[0], "historical": "old opaque value"}, saved_props[1]]}
        other = m.Department(organisation_id=department.organisation_id, name="Independent department",
                             generation_defaults=original)
        db.add(other)
        db.flush()
        other_id = other.id
    draft = h.workspace("Independent setting refresh")
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = updated
        department.display_settings = {"autoschedule_animation": {"mode": "fly"}, "unlisted_field": "current",
            "properties": [live_props[0], {**live_props[1], "historical": "current opaque value"}]}
        db.get(m.Department, other_id).generation_defaults = {"mode": "rebalance", "search_minutes": 12}
        department.weekend_days = [0, 1]
        department.revision += 1
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")

    changes = {item["source"]: item for item in preview["changes"]}
    for name in ("score", "auto"):
        assert changes[name]["setting_field"] == "generation_defaults"
        assert changes[name]["setting_changes"] == [
            {"path": ["mode"], "baseline": "fill_gaps", "department": "rebalance"},
            {"path": ["scoring", "wish_debt_cap"], "baseline": 2, "department": 7},
        ]
    assert changes["display"]["setting_field"] == "display_settings"
    assert changes["display"]["setting_changes"] == [
        {"path": ["autoschedule_animation", "mode"], "baseline": "off", "department": "fly"},
        {"path": ["properties"], "baseline": saved_props, "department": live_props}]
    read = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    assert read["changes"] == preview["changes"]
    for response in (preview, read):
        assert all(word not in str(response) for word in ("unlisted_field", "historical", "opaque value"))

    def apply(review, decisions, status=200):
        return h.command("coordinator", "workspace.baseline.refresh.apply", {
            "expected_comparison_hash": review["comparison_hash"], "decisions": decisions,
            "reason": "   Use the reviewed defaults   ",
        }, draft["id"], review["revision"], status=status)

    def saved_defaults():
        with transaction(h.app.state.engine) as db:
            return verify(latest(db, draft["id"]))["departments"][h.seed["department_id"]]["generation_defaults"]

    before = refresh_state(h, draft)
    for keep, accept in (("score", "auto"), ("auto", "score")):
        assert apply(preview, {keep: "keep", accept: "accept"}, 422)["error"]["code"] == "REFRESH_INPUT_INVALID"
    assert refresh_state(h, draft) == before and saved_defaults() == original
    kept = apply(preview, {"auto": "keep", "display": "keep"})
    kept_choices = {"score": "keep_draft", "auto": "keep_draft", "display": "keep_draft"}
    assert kept["decisions"] == refresh_state(h, draft)[2][-1].detail["baseline_refresh"]["decisions"] == kept_choices
    assert saved_defaults() == original
    with transaction(h.app.state.engine) as db:
        departments = verify(latest(db, draft["id"]))["departments"]
        assert departments[other_id]["generation_defaults"] == {"mode": "rebalance", "search_minutes": 12}
        assert departments[h.seed["department_id"]]["display_settings"] == {
            "autoschedule_animation": {"mode": "off"}, "unlisted_field": "current",
            "properties": [{**saved_props[0], "historical": "current opaque value"}, saved_props[1]]}
        assert departments[h.seed["department_id"]]["autoschedule_animation"]["mode"] == "off"
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    refreshed = apply(preview, {"score": "accept", "display": "keep"})
    accepted = {**kept_choices, "score": "use_department", "auto": "use_department"}
    event = refresh_state(h, draft)[2][-1]
    assert event.reason == refreshed["reason"] == "Use the reviewed defaults"
    assert event.detail["baseline_refresh"]["comparison_hash"] == preview["comparison_hash"]
    assert refreshed["decisions"] == event.detail["baseline_refresh"]["decisions"] == accepted
    assert saved_defaults() == updated
    snapshot = h.snapshot(refreshed["workspace"])
    assert snapshot["generation_options"]["scoring"]["wish_debt_cap"] == 7
    assert snapshot["departments"][h.seed["department_id"]]["display_settings"]["autoschedule_animation"]["mode"] == "off"
    assert snapshot["department"]["weekend_days"] == [0, 1]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_refresh_refuses_keep_if_opaque_list_members_have_no_unique_match(h):
    draft = h.workspace("Review historical display properties")
    duplicate = [{"key": "time", "on": True, "historical": "Synthetic first"},
                 {"key": "time", "on": False, "historical": "Synthetic second"}]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).display_settings = {"properties": duplicate}
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    read = h.get("coordinator", path)
    display, = [item for item in read["changes"] if item["source"] == "display"]
    assert display["keep_unavailable"] and "Synthetic first" not in str(read) and "Synthetic second" not in str(read)
    before = refresh_state(h, draft)
    value = {"expected_comparison_hash": read["comparison_hash"], "reason": "Use the complete current display"}

    def apply(choice, status):
        return h.command("coordinator", "workspace.baseline.refresh.apply", {**value, "decisions": {"display": choice}},
                         draft["id"], draft["revision"], status=status)

    assert apply("keep_draft", 409)["error"]["code"] == "BASELINE_KEEP_UNAVAILABLE" and refresh_state(h, draft) == before
    apply("use_department", 200)
    with transaction(h.app.state.engine) as db:
        assert verify(latest(db, draft["id"]))["departments"][h.seed["department_id"]]["display_settings"]["properties"] == duplicate


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_deferred_generation_keeps_frozen_display_and_score_settings(h):
    from apps.worker.main import claim_job, prepare_deferred_generation
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = {"scoring": {"wish_debt_cap": 2}}
        department.display_settings = {"autoschedule_animation": {"mode": "off"}}
    draft = h.shift(h.workspace("Frozen run settings"), people=[])["workspace"]
    job = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                    revision=draft["revision"])["job"]
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = {"scoring": {"wish_debt_cap": 7}}
        department.display_settings = {"autoschedule_animation": {"mode": "fly"}}
        department.weekend_days = [0, 1]
        department.revision += 1
        claim = claim_job(db)
    prepare_deferred_generation(h.app.state.engine, claim, h.settings)
    with transaction(h.app.state.engine) as db:
        snapshot = db.get(m.Job, job["id"]).input_snapshot
        assert snapshot["autoschedule_animation"]["mode"] == "off"
        assert snapshot["generation_options"]["scoring"]["wish_debt_cap"] == 2
        assert snapshot["generation_defaults"]["scoring"]["wish_debt_cap"] == 2
        assert GenerationOptions.model_validate(snapshot["department"]["generation_defaults"]).model_dump(mode="json") == snapshot["generation_options"]
        assert snapshot["department"]["weekend_days"] == [0, 1]

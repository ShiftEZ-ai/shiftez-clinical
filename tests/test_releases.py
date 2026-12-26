"""Release notes and staged rollouts: who writes, who reads, and which organisations a feature reaches."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import feature_flags, releases
from packages.contracts import schemas as s
from .conftest import grant_branding_editor
from .test_organisation_isolation import OTHER, tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

NOTES, ROLLOUTS, FLAGS = "/api/releases", "/api/feature-rollouts", "/api/organisation/feature-flags"
FLAG = "pilot_planner"


@pytest.fixture(autouse=True)
def running(monkeypatch):
    monkeypatch.setattr(releases, "__version__", "0.9.0")


def put(h, role, path, status=200, **body):
    response = h.client(role).put(path, json=body)
    assert response.status_code == status, response.text
    return response.json()


def note(h, version, status=200, role="operator", **body):
    return put(h, role, f"{NOTES}/{version}", status,
               **{"title": f"Version {version}", "summary": "Synthetic notes", "published": True, **body})


def rollout(h, stage, status=200, role="operator", key=FLAG, **body):
    return put(h, role, f"{ROLLOUTS}/{key}", status, **{"name": "Pilot planner", "stage": stage, **body})


def versions(h, role):
    return [row["version"] for row in h.get(role, NOTES)["releases"]]


def is_on(engine, organisation_id, key=FLAG):
    with transaction(engine) as db:
        bind_organisation(db, organisation_id)
        on = feature_flags.is_feature_enabled(db, organisation_id, key)
        assert (key in feature_flags.enabled_features(db, organisation_id)) is on
        return on


def test_readers_see_published_notes_of_the_versions_that_run_here(h):
    note(h, "0.8.0"), note(h, "0.10.0"), note(h, "0.9.0"), note(h, "0.7.0", published=False)
    assert versions(h, "staff") == ["0.9.0", "0.8.0"]
    assert versions(h, "operator") == ["0.10.0", "0.9.0", "0.8.0", "0.7.0"]  # 0.10 is newer than 0.9
    assert h.get("staff", NOTES)["can_manage"] is False
    assert [row["upcoming"] for row in h.get("operator", NOTES)["releases"]] == [True, False, False, False]


def test_an_edit_needs_the_revision_it_read_and_keeps_the_publication_date(h):
    first = note(h, "0.9.0", items=[{"kind": "new", "text": "Synthetic change"}])
    second = note(h, "0.9.0", title="Better title", expected_revision=first["revision"])
    assert second["published_at"] == first["published_at"] and second["items"] == []
    for stale in (None, first["revision"]):
        assert note(h, "0.9.0", 409, expected_revision=stale)["error"]["code"] == "STALE_REVISION"
    assert note(h, "0.8.0", 404, expected_revision=1)["error"]["code"] == "NOT_FOUND"
    draft = note(h, "0.9.0", published=False, expected_revision=second["revision"])
    assert versions(h, "staff") == [] and draft["published_at"] is None
    assert note(h, "0.9.0", expected_revision=draft["revision"])["published_at"] == first["published_at"]


@pytest.mark.parametrize("version", ["1.2", "v1.2.3", "1.2.3-rc.1", "01.2.3", "1.2.3\n"])
def test_a_version_is_three_numbers(h, version):
    note(h, version.replace("\n", "%0A"), 422)


def test_empty_notes_are_not_published(h):
    note(h, "0.9.0", 422, summary=" ")
    note(h, "0.9.0", summary=" ", published=False)


@pytest.mark.parametrize("role", [r for r in s.ROLE_NAMES if r not in ("operator", "programme_lead")])  # the last has no demo sign-in
def test_only_the_developer_role_writes_notes_and_rollouts(h, role):
    note(h, "0.9.0", 403, role=role), rollout(h, "everyone", 403, role=role)
    assert h.client(role).get(ROLLOUTS).status_code == 403
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.ReleaseNote)) is None and db.scalar(select(m.FeatureRollout)) is None


def test_a_rollout_reaches_only_its_organisations_and_off_stops_it_everywhere(tenants):  # noqa: F811
    h, _, other, _ = tenants
    grant_branding_editor(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine=tenants[1])), seed=h.seed))
    engine, here, there = h.app.state.engine, h.seed["organisation_id"], other["organisation_id"]
    saved = rollout(h, "gradual", organisation_ids=[here])
    assert saved["reached"] == 1 and is_on(engine, here) and not is_on(engine, there)
    assert [f["enabled"] for f in h.get("admin", FLAGS)["offered"]] == [True]
    assert h.get("admin", "/api/me")["features"] == [FLAG]
    # The other organisation is neither offered the feature nor told about it.
    assert h.get(OTHER + "admin", FLAGS)["offered"] == [] and h.get(OTHER + "admin", "/api/me")["features"] == []

    put(h, "admin", f"{FLAGS}/{FLAG}", enabled=False)  # an organisation may decline what it is offered
    assert not is_on(engine, here) and [f["enabled"] for f in h.get("admin", FLAGS)["offered"]] == [False]
    saved = rollout(h, "everyone", expected_revision=saved["revision"])
    assert saved["reached"] == 2 and not is_on(engine, here) and is_on(engine, there)

    put(h, "admin", f"{FLAGS}/{FLAG}", enabled=True)
    assert is_on(engine, here)
    rollout(h, "off", expected_revision=saved["revision"])
    assert not is_on(engine, here) and not is_on(engine, there)  # whatever an organisation stored


def test_a_new_rollout_can_be_taken_back(tenants):  # noqa: F811
    h, engine, _, _ = tenants
    grant_branding_editor(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine=engine)), seed=h.seed))
    put(h, "admin", f"{FLAGS}/{FLAG}", enabled=True)
    saved = rollout(h, "off")
    assert h.get("admin", "/api/me")["features"] == []  # the rollout decides now
    remove = lambda role, revision: h.client(role).delete(f"{ROLLOUTS}/{FLAG}", params={"rollout_id": saved["id"], "expected_revision": revision})
    assert remove("admin", saved["revision"]).status_code == 403
    assert remove("operator", saved["revision"] + 1).json()["error"]["code"] == "STALE_REVISION"
    assert remove("operator", saved["revision"]).status_code == 200
    assert h.get("admin", "/api/me")["features"] == [FLAG]  # and each organisation again
    again = rollout(h, "everyone")  # someone else's, under the same key and revision
    assert again["revision"] == saved["revision"] and remove("operator", saved["revision"]).status_code == 404


def test_the_first_turn_off_is_audited_as_a_change(h):
    grant_branding_editor(h)
    rollout(h, "everyone")
    put(h, "admin", f"{FLAGS}/{FLAG}", enabled=False)
    with transaction(h.app.state.engine) as db:
        detail = db.scalar(select(m.AuditEvent.detail).where(m.AuditEvent.action == "feature_flag.update"))
    assert (detail["previous_enabled"], detail["enabled"]) == (True, False)


def test_a_kept_note_is_not_the_reason_for_the_next_change(h):
    grant_branding_editor(h)
    put(h, "admin", f"{FLAGS}/{FLAG}", enabled=True, note="Pilot group")
    put(h, "admin", f"{FLAGS}/{FLAG}", enabled=False, note="Pilot group")
    with transaction(h.app.state.engine) as db:
        reasons = list(db.scalars(select(m.AuditEvent.reason).where(
            m.AuditEvent.action == "feature_flag.update").order_by(m.AuditEvent.created_at)))
    assert reasons == ["Pilot group", f"Turned off {FLAG}"]


def test_raising_the_share_only_adds_organisations():
    reached = [{o for o in map(str, range(400)) if feature_flags.reaches(
        SimpleNamespace(flag_key=FLAG, stage="gradual", percent=share, organisation_ids=[]), o)} for share in (0, 10, 50, 100)]
    assert reached[0] == set() and reached[0] < reached[1] < reached[2] < reached[3] and len(reached[3]) == 400
    assert 20 <= len(reached[1]) <= 60 and 160 <= len(reached[2]) <= 240


def test_a_rollout_names_real_organisations_and_never_a_safety_rule(h):
    assert rollout(h, "gradual", 404, organisation_ids=["00000000-0000-0000-0000-000000000000"])["error"]["code"] == "ORGANISATION_NOT_FOUND"
    for key in ("disable_min_rest", "safety"):
        rollout(h, "everyone", 422, key=key)
    rollout(h, "gradual", 422, percent=101)
    with transaction(h.app.state.engine, write=True) as db:  # a row written around the API is off
        db.add(m.FeatureRollout(flag_key="min_rest", name="Synthetic", stage="everyone"))
    assert not is_on(h.app.state.engine, h.seed["organisation_id"], "min_rest")


def test_changes_are_audited_with_what_they_replaced(h):
    first = rollout(h, "gradual", percent=10, organisation_ids=[h.seed["organisation_id"]])
    rollout(h, "everyone", percent=10, expected_revision=first["revision"])
    note(h, "0.9.0")
    with transaction(h.app.state.engine) as db:
        rows = [(e.action, e.actor_id, e.detail) for e in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action.in_(("feature_rollout.update", "release_note.update"))).order_by(m.AuditEvent.created_at))]
    assert [r[0] for r in rows] == ["feature_rollout.update"] * 2 + ["release_note.update"]
    assert {r[1] for r in rows} == {h.seed["identities"]["operator"]}
    first, second = ({c["field"]: (c["before"], c["after"]) for c in row[2]["changes"]} for row in rows[:2])
    # A count: an auditor of the Developer's department reads this log, not which organisations exist.
    assert first == {"stage": (None, "gradual"), "percent": (None, 10), "organisations": (None, 1)}
    assert second == {"stage": ("gradual", "everyone"), "organisations": (1, 0)}
    assert h.seed["organisation_id"] not in str(rows[0][2])
    assert [(r[2]["organisations_added"], r[2]["organisations_removed"]) for r in rows[:2]] == [(1, 0), (0, 1)]

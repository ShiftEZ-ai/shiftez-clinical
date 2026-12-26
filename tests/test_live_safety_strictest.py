"""Live safety revisions keep the strictest frozen value in an existing draft."""
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.workspace_baselines import live_safety_inputs, latest, verify
from packages.domain.validation import evaluate
from apps.api.workspace_baselines import _strictest_policy
from tests.test_bulk_draft_session_creation import creation
from tests.unit_seed import fast_lifecycle, fast_publish, fast_shift, fast_workspace


@pytest.fixture(params=["h", pytest.param("pg", marks=pytest.mark.postgres)])
def database(request):
    return request.getfixturevalue(request.param)


def _findings(h, workspace):
    fast_lifecycle(h, workspace, "validate")
    return evaluate(h.snapshot(workspace))["findings"]


def _has(findings, codes):
    return any(row.get("code") in codes for row in findings)


def _legacy_revision(h, current, hours):
    # policy.create with replaces_id creates a new policy id and retires the
    # predecessor on activation; no governed command creates a same-id legacy
    # revision, so this covers the real replacement path.
    proposal = h.command("coordinator", "policy.create", {
        "name": "Revised minimum rest",
        "owner": "Synthetic safety owner",
        "source": "Strictest live revision fixture",
        "starts_on": "2020-01-01",
        "definition": {"rule": {"kind": "min_rest", "hours": hours}, "replaces_id": current["id"]},
    })["record"]
    return h.command("approver", "policy.activate", {"reason": "Independent safety review"},
                     proposal["id"], proposal["revision"])["record"]


def _catalogue_revision(h, entry, current, line):
    proposal = h.command("coordinator", "rule.propose", {
        "catalogue_id": entry,
        "catalogue_version": 2,
        "expected_policy_id": current["id"],
        "expected_revision": current["revision"],
        "lines": [line],
        "reason": "Strictest live catalogue revision fixture",
    })["record"]
    return h.command("approver", "policy.activate", {"reason": "Independent catalogue review"},
                     proposal["id"], proposal["revision"])["record"]


# The governed rule.propose path always allocates a replacement Policy row;
# there is no command-level same-id catalogue line edit to exercise here.


def _catalogue(h, entry, number, key):
    line = {"id": str(uuid4()), "numbers": {key: {"value": number, "level": "mandatory"}}}
    proposal = h.command("coordinator", "rule.propose", {
        "catalogue_id": entry,
        "catalogue_version": 2,
        "lines": [line],
        "reason": "Strictest live catalogue fixture",
    })["record"]
    return h.command("approver", "policy.activate", {"reason": "Independent catalogue review"},
                     proposal["id"], proposal["revision"])["record"], line


def _rest_rota(h, person, gap_hours):
    workspace = fast_workspace(h, "Strictest rest draft")
    first_start = datetime.fromisoformat("2026-10-04T08:00:00+02:00")
    first_end = datetime.fromisoformat("2026-10-04T12:00:00+02:00")
    second_start = first_end + timedelta(hours=gap_hours)
    second_end = second_start + timedelta(hours=4)
    items = []
    for start, end in ((first_start, first_end), (second_start, second_end)):
        item = creation(h, workspace)
        span = {"start": start.isoformat(), "end": end.isoformat()}
        item["payload"].update(span, participants=[{"person_id": person, **span}])
        items.append(item)
    seeded = h.command("coordinator", "bulk.apply", {"items": items, "reason": "Seed the two rest test duties"},
                       hydrate_validation=False)
    assert seeded["counts"]["changed"] == len(items)
    return seeded["items"][-1]["results"][0]["workspace"]


@pytest.mark.parametrize("frozen,live,gap,expected", [(11, 12, 11.5, True), (12, 10, 11, True)],
                         ids=["tightening", "relaxation"])
def test_live_strictest_legacy_min_rest(database, frozen, live, gap, expected):
    h = database
    current = h.policy({"kind": "min_rest", "hours": frozen})
    draft = _rest_rota(h, h.seed["people"][0], gap)
    issued = fast_publish(h, _rest_rota(h, h.seed["people"][1], 13))
    before = h.get("coordinator", "/api/publications/" + issued["publication_id"])["snapshot"]
    _legacy_revision(h, current, live)
    findings = _findings(h, draft)
    assert _has(findings, {"MIN_REST"}) is expected, findings
    fresh = _rest_rota(h, h.seed["people"][0], gap)
    assert _has(_findings(h, fresh), {"MIN_REST"}) is (live > gap)
    assert h.get("coordinator", "/api/publications/" + issued["publication_id"])["snapshot"] == before


@pytest.mark.parametrize("frozen,live,people,code,expected", [
    (2, 1, 1, {"COVERAGE_GAP", "SCOPED_COVERAGE_GAP"}, True),
    (2, 3, 2, {"COVERAGE_GAP", "SCOPED_COVERAGE_GAP"}, True),
], ids=["relaxation", "tightening"])
def test_live_strictest_catalogue_minimum_cover(database, frozen, live, people, code, expected):
    h = database
    current, line = _catalogue(h, "people_per_session", frozen, "min")
    draft = fast_shift(h, fast_workspace(h, "Strictest cover draft"), people=h.seed["people"][:people])["workspace"]
    issued = fast_publish(h, fast_shift(h, fast_workspace(h, "Issued cover"), people=h.seed["people"][:2])["workspace"])
    before = h.get("coordinator", "/api/publications/" + issued["publication_id"])["snapshot"]
    _catalogue_revision(h, "people_per_session", current,
                        {**line, "numbers": {"min": {"value": live, "level": "mandatory"}}})
    assert _has(_findings(h, draft), code) is expected
    fresh = fast_shift(h, fast_workspace(h, "Fresh cover draft"), people=h.seed["people"][:people])["workspace"]
    assert _has(_findings(h, fresh), code) is (live > people)
    assert h.get("coordinator", "/api/publications/" + issued["publication_id"])["snapshot"] == before


@pytest.mark.parametrize("frozen,live,gap,expected", [(12, 10, 11, True), (10, 12, 11, True)],
                         ids=["relaxation", "tightening"])
def test_live_strictest_catalogue_duty_spacing(database, frozen, live, gap, expected):
    h = database
    current, line = _catalogue(h, "duty_spacing", frozen, "min")
    draft = _rest_rota(h, h.seed["people"][0], gap)
    issued = fast_publish(h, _rest_rota(h, h.seed["people"][1], 13))
    before = h.get("coordinator", "/api/publications/" + issued["publication_id"])["snapshot"]
    _catalogue_revision(h, "duty_spacing", current,
                        {**line, "numbers": {"min": {"value": live, "level": "mandatory"}}})
    assert _has(_findings(h, draft), {"MIN_REST"}) is expected
    fresh = _rest_rota(h, h.seed["people"][0], gap)
    assert _has(_findings(h, fresh), {"MIN_REST"}) is (live > gap)
    assert h.get("coordinator", "/api/publications/" + issued["publication_id"])["snapshot"] == before


def _supervision_setup(h, trainees):
    # The harness seeds people[0] as a trainee. Keep trainee and supervisor roles disjoint.
    supervisor = h.seed["people"][1]
    trainee_ids = [h.seed["people"][0], *h.seed["people"][2:]][:trainees]
    for trainee in trainee_ids:
        h.command("coordinator", "membership.create", {
            "person_id": trainee, "category_id": h.seed["trainee_category"], "starts_on": "2020-01-01"})
    catalogue = h.get("credentialer", "/api/catalogues")
    eligible = {(row["person_id"], row["service_id"]) for row in catalogue["eligibilities"]}
    service = h.seed["services"][0]
    for person in (supervisor, *trainee_ids):
        if (person, service) not in eligible:
            h.command("credentialer", "eligibility.create", {
                "person_id": person, "service_id": service, "starts_on": "2020-01-01"})
    grants = {(row["person_id"], row["capability_id"]) for row in catalogue["grants"]}
    if (supervisor, h.seed["supervisor_capability"]) not in grants:
        h.command("credentialer", "grant.create", {
            "person_id": supervisor, "capability_id": h.seed["supervisor_capability"],
            "starts_on": "2020-01-01", "evidence": "Strictest supervision fixture"})
    typ = h.configure("assignment_types", {"name": "Strictest supervision", "starts_on": "2020-01-01",
        "definition": {"requirements": [], "supervision": {
            "trainee_category_ids": [h.seed["trainee_category"]],
            "capability_id": h.seed["supervisor_capability"], "trainees_per_supervisor": 2,
            "require_pairing": True}}})["record"]["id"]
    return typ, supervisor, trainee_ids


def _supervised_rota(h, setup, trainees, day):
    typ, supervisor, trainee_ids = setup
    start = f"{day}T08:00:00+02:00"
    end = f"{day}T12:00:00+02:00"
    people = [{"person_id": supervisor, "start": start,
               "end": end, "participation": "supervisor"}]
    for person in trainee_ids[:trainees]:
        people.append({"person_id": person, "start": start,
                       "end": end, "participation": "trainee",
                       "supervisor_person_id": supervisor})
    workspace = fast_workspace(h, "Strictest supervision draft")
    return fast_shift(h, workspace, typ=typ, people=people, start=start, end=end)["workspace"]


# For supervision capacity, a lower maximum is stricter; a higher maximum is a relaxation.
@pytest.mark.parametrize("frozen,live,trainees,expected", [(1, 2, 2, True), (2, 1, 2, True)],
                         ids=["relaxation", "tightening"])
def test_live_strictest_catalogue_supervision(database, frozen, live, trainees, expected):
    h = database
    current, line = _catalogue(h, "supervision", frozen, "max")
    setup = _supervision_setup(h, trainees)
    draft = _supervised_rota(h, setup, trainees, "2026-10-04")
    issued = fast_publish(h, _supervised_rota(h, setup, 1, "2026-10-06"))
    before = h.get("coordinator", "/api/publications/" + issued["publication_id"])["snapshot"]
    _catalogue_revision(h, "supervision", current,
                        {**line, "numbers": {"max": {"value": live, "level": "mandatory"}}})
    assert _has(_findings(h, draft), {"SUPERVISOR_CAPACITY", "SUPERVISOR_SCOPED_CAPACITY", "SUPERVISION_GAP"}) is expected
    fresh = _supervised_rota(h, setup, trainees, "2026-10-08")
    fresh_findings = _findings(h, fresh)
    assert _has(fresh_findings, {"SUPERVISOR_CAPACITY", "SUPERVISOR_SCOPED_CAPACITY", "SUPERVISION_GAP"}) is (live < trainees)
    assert h.get("coordinator", "/api/publications/" + issued["publication_id"])["snapshot"] == before


def _numeric_policy(kind, field, value):
    return {"id": "same-policy", "revision": 1, "status": "active", "active": True,
            "definition": {"rule": {"kind": kind, field: value}}}


@pytest.mark.parametrize("kind,field,frozen,live,expected", [
    ("min_rest", "hours", 12, 10, 12),
    ("min_rest", "hours", 10, 12, 12),
    ("minimum_cover", "minimum", 2, 1, 2),
    ("minimum_cover", "minimum", 2, 3, 3),
    ("maximum_participants", "maximum", 3, 5, 3),
    ("maximum_participants", "maximum", 5, 3, 3),
    ("supervision_limit", "maximum", 3, 5, 3),
    ("supervision_limit", "maximum", 5, 3, 3),
], ids=["rest-relax", "rest-tighten", "cover-relax", "cover-tighten",
        "participants-relax", "participants-tighten", "supervision-relax", "supervision-tighten"])
def test_reader_strictest_numeric_safety_revision(kind, field, frozen, live, expected):
    """The private reader merge keeps the stricter value for each numeric safety kind."""
    [merged] = _strictest_policy(_numeric_policy(kind, field, frozen),
                                 _numeric_policy(kind, field, live), kind)
    assert merged["definition"]["rule"][field] == expected


def _catalogue_policy(catalogue_id, key, value, revision=1):
    return {"id": "same-policy", "revision": revision, "status": "active", "active": True,
            "definition": {"rule": {"kind": "catalogue", "id": catalogue_id,
                                      "catalogue_version": 2,
                                      "lines": [{"id": "line", "numbers": {
                                          key: {"value": value, "level": "mandatory"}}}]}}}


@pytest.mark.parametrize("catalogue_id,key,frozen,live,expected", [
    ("people_per_session", "min", 2, 1, 2),
    ("people_per_session", "min", 2, 3, 3),
    ("duty_spacing", "min", 12, 10, 12),
    ("duty_spacing", "min", 10, 12, 12),
    ("supervision", "max", 1, 2, 1),
    ("supervision", "max", 2, 1, 1),
], ids=["cover-relax", "cover-tighten", "rest-relax", "rest-tighten",
        "supervision-relax", "supervision-tighten"])
def test_reader_strictest_catalogue_safety_slot(catalogue_id, key, frozen, live, expected):
    """The private merge keeps catalogue safety minima upward and maxima downward."""
    [merged] = _strictest_policy(_catalogue_policy(catalogue_id, key, frozen),
                                 _catalogue_policy(catalogue_id, key, live), "catalogue")
    assert merged["definition"]["rule"]["lines"][0]["numbers"][key]["value"] == expected


@pytest.mark.parametrize("catalogue_id,key,frozen,live,expected", [
    ("people_per_session", "min", 2, 1, 2),
    ("people_per_session", "min", 2, 3, 3),
    ("duty_spacing", "min", 12, 10, 12),
    ("duty_spacing", "min", 10, 12, 12),
    ("supervision", "max", 1, 2, 1),
    ("supervision", "max", 2, 1, 1),
], ids=["cover-relax", "cover-tighten", "rest-relax", "rest-tighten",
        "supervision-relax", "supervision-tighten"])
def test_reader_public_catalogue_safety_slot(database, catalogue_id, key, frozen, live, expected):
    """The public draft overlay exposes catalogue safety with minima upward and maxima downward."""
    h = database
    draft = h.workspace("Public catalogue strictest reader")
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        frozen_inputs = verify(latest(db, workspace.id))
        frozen_inputs = {**frozen_inputs,
                         "policies": [_catalogue_policy(catalogue_id, key, frozen, 1)]}
        current_inputs = {**deepcopy(frozen_inputs),
                          "policies": [_catalogue_policy(catalogue_id, key, live, 2)]}
        projected = live_safety_inputs(db, workspace, frozen_inputs, current=current_inputs)
    assert projected["policies"][0]["definition"]["rule"]["lines"][0]["numbers"][key]["value"] == expected


def test_mandatory_overlay_preserves_a_frozen_catalogue_restriction(h):
    from packages.contracts.schemas import safety_rule

    draft = h.workspace("Frozen catalogue restriction")
    frozen = _catalogue_policy("workload_limit", "apply", None)
    frozen["definition"]["rule"]["lines"][0]["settings"] = {"restriction": {}}
    live = _catalogue_policy("workload_limit", "max", 2, 2)
    live["definition"]["severity"] = "mandatory"
    live["definition"]["rule"]["lines"][0]["settings"] = {"block_quota": {"metric": "duties"}}
    assert safety_rule(frozen["definition"]) and not safety_rule(live["definition"])
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        inputs = verify(latest(db, workspace.id))
        old_inputs = {**inputs, "policies": [frozen]}
        live_inputs = {**inputs, "policies": [live]}
        projected = live_safety_inputs(db, workspace, old_inputs, current=live_inputs, include_mandatory=True)
    restriction, quota = projected["policies"]
    assert restriction == frozen
    assert quota["_source_policy_id"] == frozen["id"] and quota["id"] != frozen["id"]
    assert quota["definition"] == live["definition"]


def test_reader_strictest_team_lead_lines():
    frozen = {"id": "same-policy", "definition": {"rule": {"kind": "catalogue", "id": "team_leads",
        "lines": [{"id": "line", "numbers": {"min": {"value": 2}, "max": {"value": 3}}}]}}}
    live = {"id": "same-policy", "definition": {"rule": {"kind": "catalogue", "id": "team_leads",
        "lines": [{"id": "line", "numbers": {"min": {"value": 1}, "max": {"value": 5}}}]}}}
    [merged] = _strictest_policy(frozen, live, "team_lead_requirement")
    numbers = merged["definition"]["rule"]["lines"][0]["numbers"]
    assert numbers["min"]["value"] == 2 and numbers["max"]["value"] == 3

    old_line = frozen["definition"]["rule"]["lines"][0]
    live_line = live["definition"]["rule"]["lines"][0]
    first = {"conditions": [{"field": "person_ids", "values": [str(uuid4())]}]}
    second = {"conditions": [{"field": "person_ids", "values": [str(uuid4())]}]}
    old_line["settings"] = {"team_lead_requirement": {"selection_order": [first, second]}}
    live_line["settings"] = {"team_lead_requirement": {"selection_order": [second, first]}}
    [merged] = _strictest_policy(frozen, live, "team_lead_requirement")
    [merged_line] = merged["definition"]["rule"]["lines"]
    assert merged_line["numbers"] == {"min": {"value": 2}, "max": {"value": 3}}
    assert merged_line["settings"] == live_line["settings"]
    assert old_line["settings"]["team_lead_requirement"]["selection_order"] == [first, second]
    assert live_line["numbers"]["min"]["value"] == 1


DUTY_A, DUTY_B, LEAD_A, LEAD_B = (str(uuid4()) for _ in range(4))


def _tree(field, *values):
    return {"match": "all", "conditions": [{"field": field, "op": "any", "values": list(values)}]}


def _lead_line(ident="line", *, duty=DUTY_A, people=(LEAD_A,), minimum=1, maximum=1, **fields):
    numbers = {key: {"value": value, "level": "mandatory"}
               for key, value in (("min", minimum), ("max", maximum)) if value is not None}
    return {"id": ident, "where": _tree("assignment_type_ids", duty),
            "who": _tree("person_ids", *people) if people else None, "numbers": numbers,
            "settings": {"team_lead_requirement": {"continuity": "whole_duty"}}, **fields}


def _lead_policy(ident, *lines, on=True, **fields):
    return {"id": ident, "revision": 1, "kind": "catalogue", "name": "Synthetic team leads", "status": "active",
            "active": True, "department_id": "department", "starts_on": "2020-01-01", "ends_on": None,
            "definition": {"severity": "mandatory", "scope": {}, "rule": {
                "kind": "catalogue", "id": "team_leads", "catalogue_version": 1, "on": on, "lines": list(lines)}}, **fields}


def _lead_obligations(policies):
    """Every (scope, dates, settings, minimum, maximum) the checks and the solver read."""
    from packages.domain.conditions import active_rules

    return [(row["definition"]["scope"], row["starts_on"], row["ends_on"],
             {key: value for key, value in row["definition"]["rule"].items() if key not in ("minimum", "maximum")},
             row["definition"]["rule"]["minimum"], row["definition"]["rule"]["maximum"])
            for row in active_rules(policies) if row["definition"]["rule"]["kind"] == "team_lead_requirement"]


def _assert_binds(policies, source):
    """Each captured obligation still binds with the same reach and with limits at least as strict."""
    current = _lead_obligations(policies)
    for *reach, minimum, maximum in _lead_obligations([source]):
        matching = [row for row in current if list(row[:-2]) == reach]
        assert max((row[-2] for row in matching), default=0) >= minimum, (reach, current)
        assert maximum is None or min((row[-1] for row in matching if row[-1] is not None), default=99) <= maximum, (
            reach, current)


@pytest.mark.parametrize("captured,live", [
    ([_lead_line("kept"), _lead_line("gone", duty=DUTY_B)], [_lead_line("kept")]),
    ([_lead_line()], [_lead_line(people=(LEAD_B,))]),
    ([_lead_line()], [_lead_line(people=(LEAD_A, LEAD_B))]),
    ([_lead_line()], [_lead_line(people=())]),
    ([_lead_line()], [_lead_line(duty=DUTY_B)]),
    ([_lead_line()], [_lead_line(settings={"team_lead_requirement": {"continuity": "continuous"}})]),
    ([_lead_line(settings={"team_lead_requirement": {"count_scope": "concurrent_duties"}})], [_lead_line()]),
    ([_lead_line()], [_lead_line(weekdays=[0])]),
    ([_lead_line()], [_lead_line(start_time="10:00", end_time="12:00")]),
    ([_lead_line()], [_lead_line(starts_on="2030-01-01")]),
    ([_lead_line()], [_lead_line(maximum=None)]),
    ([_lead_line("monday", weekdays=[0], minimum=1, maximum=3), _lead_line("tuesday", weekdays=[1], minimum=2, maximum=3)],
     [_lead_line("tuesday", weekdays=[1], minimum=1, maximum=3), _lead_line("monday", weekdays=[0], minimum=1, maximum=3)]),
], ids=["removed", "who-changed", "who-widened", "who-everyone", "where-changed", "continuity-changed",
        "count-scope-changed", "weekdays-changed", "hours-changed", "dates-changed", "maximum-removed", "lines-that-differ-by-weekday"])
def test_strictest_team_leads_keep_every_captured_and_live_line(captured, live):
    captured, live = _lead_policy("captured", *captured), _lead_policy("live", *live)
    before = deepcopy((captured, live))
    policies = _strictest_policy(captured, live, "team_lead_requirement")
    _assert_binds(policies, captured)
    _assert_binds(policies, live)
    assert len({policy["id"] for policy in policies}) == len(policies)
    assert (captured, live) == before


def test_strictest_team_leads_keep_captured_lines_when_the_live_rule_is_off():
    captured = _lead_policy("captured", _lead_line())
    policies = _strictest_policy(captured, _lead_policy("live", _lead_line(), on=False), "team_lead_requirement")
    _assert_binds(policies, captured)
    # A rule that was off when captured adds nothing to the live one.
    live = _lead_policy("live", _lead_line(minimum=1, maximum=3))
    policies = _strictest_policy(_lead_policy("captured", _lead_line(minimum=2, maximum=2), on=False), live,
                                 "team_lead_requirement")
    assert _lead_obligations(policies) == _lead_obligations([live])


def test_strictest_team_leads_match_the_same_people_written_differently():
    captured = _lead_policy("captured", _lead_line(people=(LEAD_A, LEAD_B), minimum=2, maximum=3))
    same = _lead_line("rewritten", people=(LEAD_B, LEAD_A), minimum=1, maximum=2, weekdays=list(range(7)), settings={})
    [merged] = _strictest_policy(captured, _lead_policy("live", same), "team_lead_requirement")
    [line] = merged["definition"]["rule"]["lines"]
    assert merged["id"] == "captured" and line["id"] == "rewritten"
    assert (line["numbers"]["min"]["value"], line["numbers"]["max"]["value"]) == (2, 2)
    assert "_lead_count_sources" not in merged


def test_strictest_team_leads_keep_conflicting_limits_through_a_further_live_version():
    captured = _lead_policy("captured", _lead_line("old", minimum=2, maximum=2))
    newest = _lead_policy("newest", _lead_line("new", minimum=1, maximum=1))
    older = _lead_policy("older", _lead_line("older", minimum=1, maximum=3), _lead_line("other", duty=DUTY_B))
    first, *kept = _strictest_policy(captured, newest, "team_lead_requirement")
    assert not kept and first["_lead_count_sources"]["new"]["min"]["bound"]["line_id"] == "old"
    policies = _strictest_policy(first, older, "team_lead_requirement")
    for source in (captured, newest, older):
        _assert_binds(policies, source)


@pytest.mark.parametrize("newer", [
    {"on": False},
    {"numbers": {"min": {"value": 1, "level": "mandatory", "counts": "all"}, "max": {"value": 1, "level": "mandatory"}}},
    {"numbers": {"min": {"value": 1, "level": "mandatory"}, "max": {"value": 1, "level": "mandatory"}, "peak": {"value": 1}}},
    {"settings": {"team_lead_requirement": {"continuity": "whole_duty", "handover": True}}},
], ids=["line-field", "number-field", "number", "setting"])
@pytest.mark.parametrize("newer_is_captured", [True, False], ids=["captured", "live"])
def test_strictest_team_leads_never_merge_what_only_one_version_says(newer, newer_is_captured):
    plain, unknown = _lead_line("plain"), _lead_line("newer", **newer)
    captured, live = (unknown, plain) if newer_is_captured else (plain, unknown)
    policies = _strictest_policy(_lead_policy("captured", captured), _lead_policy("live", live), "team_lead_requirement")
    lines = [{key: value for key, value in line.items() if not key.startswith("_")}
             for policy in policies for line in policy["definition"]["rule"]["lines"]]
    assert sorted(lines, key=lambda line: line["id"]) == [unknown, plain]


@pytest.mark.parametrize("damage", [{"catalogue_version": 99}, {"catalogue_version": 99, "lines": []}, {"on": None},
                                    {"lines": [{"id": "line", "numbers": {"min": 1}}]}],
                         ids=["version", "version-without-lines", "switch", "number"])
@pytest.mark.parametrize("damaged_is_captured", [True, False], ids=["captured", "live"])
def test_strictest_team_leads_keep_a_rule_this_version_cannot_read_whole(damage, damaged_is_captured):
    captured, live = _lead_policy("captured", _lead_line()), _lead_policy("live", _lead_line())
    (captured if damaged_is_captured else live)["definition"]["rule"].update(damage)
    first, second = _strictest_policy(captured, live, "team_lead_requirement")
    assert first == captured
    assert second["definition"] == live["definition"] and second["_source_policy_id"] == "live" and second["id"] != "live"


def _reversed(tree):
    return {**tree, "conditions": [_reversed(node) if "conditions" in node else {**node, "values": node["values"][::-1]}
                                   for node in tree["conditions"][::-1]]}


def _reordered_people(rule):
    for line in rule["lines"]:
        line["who"] = _reversed(line["who"])
        # The groups themselves keep their places here: who leads first is part of what the rule says.
        order = line["settings"]["team_lead_requirement"].get("selection_order", [])
        order[:] = [_reversed(group) for group in order]


def _empty_fields(rule):
    for line in rule["lines"]:
        line.update(weekdays=[], start_time=None, end_time=None, starts_on=None, ends_on=None, calendar_entry_id=None,
                    note="", source_bindings={})


def _settings_on_the_line(rule):
    inherited = rule.pop("settings")["team_lead_requirement"]
    for line in rule["lines"]:
        line["settings"]["team_lead_requirement"] = {**inherited, **line["settings"]["team_lead_requirement"]}


def _older_shape(rule):
    """What an older version stored: none of the fields that have a default."""
    del rule["catalogue_version"], rule["on"]
    for line in rule["lines"]:
        for tree in (line["who"], line["where"]):
            if tree["match"] == "all":
                del tree["match"]
            for node in tree["conditions"]:
                node.pop("op", None)
        for number in line["numbers"].values():
            del number["level"]


def _defaults_written_out(rule):
    for line in rule["lines"]:
        line.update(weekdays=list(range(7)), start_time="00:00", end_time="24:00")
        line["settings"]["team_lead_requirement"].setdefault("count_scope", "duty")


REWRITES = {
    "same": lambda rule: None,
    "lines reordered": lambda rule: rule["lines"].reverse(),
    "people and groups reordered": _reordered_people,
    "empty fields": _empty_fields,
    "inherited settings written out": _settings_on_the_line,
    "note": lambda rule: [line.update(note="Synthetic reworded note") for line in rule["lines"]],
    "dates of the rule": lambda rule: [line.update(starts_on="2020-01-01", ends_on="2030-01-01") for line in rule["lines"]],
    "older shape": _older_shape,
    "defaults written out": _defaults_written_out,
}


def test_an_unchanged_lead_rule_written_differently_never_stops_a_draft(h):
    """A draft whose captured rule means the same as the live one gets exactly the live rule's answer."""
    a, b, c = h.seed["people"]
    led, misled = (h.configure("assignment_types", {"name": name, "starts_on": "2020-01-01", "definition": {
        "requirements": [{"minimum": 1, "maximum": 3}]}})["record"]["id"] for name in ("Well led duty", "Badly led duty"))
    draft = fast_shift(h, fast_workspace(h), typ=led, people=[a, b])["workspace"]
    draft = fast_shift(h, draft, typ=misled, people=[c], start="2026-10-05T08:00:00+02:00",
                       end="2026-10-05T12:00:00+02:00")["workspace"]
    data = h.snapshot(draft)
    for shift in data["shifts"]:
        for participant in shift["participants"]:
            participant["team_lead"] = participant["person_id"] in (a, c)

    groups = [_tree("person_ids", a, c), _tree("person_ids", b)]
    lines = [_lead_line("ordered", duty=led, people=(a, b, c), minimum=1, maximum=2,
                        settings={"team_lead_requirement": {"selection_order": groups}}),
             _lead_line("grouped", duty=misled, settings={"team_lead_requirement": {}},
                        who={"match": "any", "conditions": [_tree("person_ids", a), _tree("person_ids", b, a)]})]
    plain = _lead_policy("captured-policy", *lines, department_id=draft["department_id"], ends_on="2030-01-01")
    plain["definition"]["rule"]["settings"] = {"team_lead_requirement": {"continuity": "continuous"}}

    def answer(policies):
        return evaluate(deepcopy({**data, "policies": policies}))["findings"]

    def in_the_draft(captured, live):
        with transaction(h.app.state.engine) as db:
            workspace = db.get(m.Workspace, draft["id"])
            inputs = verify(latest(db, workspace.id))
            return live_safety_inputs(db, workspace, {**inputs, "policies": [deepcopy(captured)]},
                                      current={**inputs, "policies": [deepcopy(live)]})["policies"]

    for name, rewrite in REWRITES.items():
        rewritten = {**deepcopy(plain), "name": "Synthetic other title"}
        rewrite(rewritten["definition"]["rule"])
        assert name == "same" or rewritten["definition"] != plain["definition"], name
        for captured, live in ((rewritten, plain), (plain, rewritten)):
            live = {**live, "id": "live-policy"}  # An approved change is a new row, so the draft compares the two.
            policies = in_the_draft(captured, live)
            assert len(policies) == 1 and "_lead_count_sources" not in policies[0], name
            assert _lead_obligations(policies) == _lead_obligations([live]), name
            alone = answer([{**live, "id": captured["id"]}])  # a draft names the rule it captured
            # The rule is really read: only the badly led duty is found, and the well led one never is.
            assert {(row["code"], row["shift_id"]) for row in alone if row["code"].startswith("LEAD")} == {
                (code, data["shifts"][1]["id"]) for code in ("LEAD_GAP", "LEAD_NOT_QUALIFIED")}, name
            assert answer(policies) == alone, name

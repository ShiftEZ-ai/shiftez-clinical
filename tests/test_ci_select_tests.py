"""A pull request runs the invariant guards, the tests it changes and the tests closest to its changed code."""
from collections import defaultdict
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from packages.web_assets import COMPILED
from scripts import ci_select_tests, ci_test_history
from scripts.ci_review_gate import CRITICAL_PATHS, names_on
from scripts.ci_select_tests import Repository, invariant_guards, select, worker_limit
from scripts.ci_shard_tests import durations, matrix, plan_shards

ROOT = Path(__file__).resolve().parents[1]
ALWAYS = {f"tests/test_{name}.py" for name in (
    "mandatory_safety_rules", "postgres_markers", "mandatory_duty_runs", "golden_coverage", "tenancy_ownership",
    "web_design", "version", "no_control_characters", "route_screens",
    "legacy_prefix_guard")}
SOLVER = {"tests/test_cp_sat_generation.py", "tests/test_golden_scenarios.py", "tests/test_cross_rota_scoped_rest_safety.py"}
ISOLATION, DATA_SAFETY = "tests/test_organisation_isolation.py", "tests/test_data_safety.py"
ISOLATION_BACKGROUND = "tests/test_organisation_isolation_background.py"
FEATURE_FLAGS = "tests/test_organisation_feature_flags.py"
ROTA_SAFETY = "tests/test_generated_rota_safety.py"
GENERATED = {ROTA_SAFETY, "tests/test_generated_undo.py", "tests/test_generated_condition_parity.py"}
FIXED_BREACH = "tests/test_fixed_breach_feasibility.py"
HEAVY = SOLVER | GENERATED | {ISOLATION, ISOLATION_BACKGROUND, DATA_SAFETY, FEATURE_FLAGS, FIXED_BREACH}
# New routes, commands and Undo entries that no sweep covers yet.
API_DECLARATIONS = {"tests/test_api_declaration_guards.py", "tests/test_bulk_command_permissions.py"}
UNDO_DECLARATIONS = "tests/test_undo_registry_cases.py"
# These check every test file, so a pull request that changes only tests can break them.
TEST_TREE = {f"tests/test_{name}.py" for name in (
    "timing_guard", "cpu_budget", "clock_guard", "route_handlers", "route_json", "wait_triggers")}
WEB_TREE = {"tests/test_web_ssot_guards.py", "tests/test_web_preloads.py"}  # The client and the browser tests.
# These read the stylesheets as text: a comment in app.css broke main (#4677), its own run had left the guard out.
STYLES = {f"tests/test_{name}.py" for name in (
    "css_cascade_layers_guard", "css_size_tokens_guard", "theme_colour_tokens_guard", "web_css_tokens")}
SMOKE = "tests/test_browser_schedule_smoke.py"
BUDGET = 16 * 60 * 4


@pytest.fixture(autouse=True)
def clear_github_event_environment(monkeypatch):
    """Keep the real runner event from changing tests that simulate their own CI environment."""
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)


@pytest.fixture(scope="module")
def repository():
    return Repository()


@pytest.fixture(scope="module")
def seed():
    return ci_test_history.load(ci_test_history.SEED)


@pytest.fixture
def small(tmp_path):
    """A synthetic checkout: test_direct imports the service, test_far reaches it through the app."""
    files = {
        "apps/api/service.py": "", "apps/api/app.py": "from .service import (\n    run,  # the entry point\n)\n",
        "tests/conftest.py": "from apps.api import app\n",
        "tests/test_guard.py": "import pytest\npytestmark = pytest.mark.invariant\n",
        "tests/test_heavy.py": "import pytest\npytestmark = pytest.mark.invariant(guards=('apps/api/service.py',))\n",
        "tests/test_direct.py": "def test_a():\n    from apps.api.service import run\n",
        "tests/test_far.py": "import apps.api.app\n", "tests/test_unrelated.py": "import json\n",
        "tests/test_browser_page.py": "", "tests/test_client.py": "",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    return Repository(tmp_path)


def add(repository, texts):
    """Add synthetic test files to a checkout."""
    for path, text in texts.items():
        repository.tests.append(path)
        repository.text[path] = text
        repository.imports[path] = repository.resolve(path)
        for target in repository.imports[path]:
            repository.importers[target].add(path)


def history(sources=None, seconds=1, files=()):
    return {"files": {path: {"seconds": seconds, "unit": 0} for path in files}, "sources": sources or {}}


def test_invariant_guards_are_found_by_marker(repository):
    guards = {path: found for path in repository.tests if (found := invariant_guards(repository.text[path])) is not None}
    assert {path for path, found in guards.items() if not found} == ALWAYS
    assert {path for path, found in guards.items() if found} == (
        HEAVY | TEST_TREE | WEB_TREE | STYLES | API_DECLARATIONS | {SMOKE, UNDO_DECLARATIONS})
    for found in filter(None, guards.values()):
        for prefix in found:
            assert any(ROOT.glob(prefix.rstrip("/") + "*")), f"{prefix} guards nothing"


@pytest.mark.parametrize("source,expected", [
    ("", None),
    ("pytestmark = pytest.mark.invariant", ()),
    ("pytestmark = [pytest.mark.unit, pytest.mark.invariant]", ()),
    ("@pytest.mark.invariant\ndef test_a(): pass", ()),
    ("pytestmark = pytest.mark.invariant(guards=('a/', 'b.py'))", ("a/", "b.py")),
    ("pytestmark = pytest.mark.invariant(guards=PATHS)", ()),
    ("pytestmark = pytest.mark.invariant(guards='a/')", ()),
    ("pytestmark = pytest.mark.invariant(guards=('a/',))\n@pytest.mark.invariant\ndef test_a(): pass", ()),
])
def test_an_unreadable_guard_list_always_runs_in_full(source, expected):
    assert invariant_guards(source) == expected


@pytest.mark.parametrize("changed,escalated", [
    ("README.md", set()),
    ("apps/api/commands.py", set()),
    ("migrations/env.py", {ISOLATION, DATA_SAFETY, FEATURE_FLAGS}),
    ("apps/api/auth.py", {ISOLATION, DATA_SAFETY, FEATURE_FLAGS}),
    ("apps/api/services/test_classification.py", {ISOLATION, DATA_SAFETY}),
    ("apps/api/services/access.py", {ISOLATION, FEATURE_FLAGS}),
    ("packages/domain/cp_sat.py", SOLVER | {ROTA_SAFETY, FIXED_BREACH}),
    ("packages/contracts/schemas.py", SOLVER | GENERATED | {FEATURE_FLAGS, FIXED_BREACH}),
    ("packages/contracts/tenancy.py", HEAVY),
    ("tests/conftest.py", HEAVY),
    ("requirements/test.lock", HEAVY),
])
@pytest.mark.parametrize("warm", [False, True])
def test_heavy_guards_escalate_for_the_code_they_protect(repository, seed, changed, escalated, warm):
    known = {**seed, "sources": {"apps/api/main.py": ["tests/test_about.py"]}} if warm else seed
    # No budget: the escalation must not depend on how much room is left.
    chosen = select([changed], repository, known, budget=0)
    assert {path for path in HEAVY if chosen[path] == "full"} == escalated
    assert all(chosen[path] == "full" for path in ALWAYS)
    assert HEAVY <= chosen.keys()


@pytest.mark.parametrize("changed,escalated", [
    ("tests/test_about.py", TEST_TREE),
    ("tests/test_browser_segmented.py", TEST_TREE | WEB_TREE),
    ("tests/clock_support.py", TEST_TREE),
    ("apps/web/src/app.ts", WEB_TREE | {SMOKE, "tests/test_clock_guard.py"}),
    ("apps/web/public/assets/app.css", WEB_TREE | {SMOKE, "tests/test_clock_guard.py"}),
    ("packages/domain/quotas.py", {"tests/test_clock_guard.py"}),
    ("README.md", set()),
])
def test_tree_wide_guards_and_the_browser_smoke_run_for_what_they_check(repository, seed, changed, escalated):
    chosen = select([changed], repository, seed, budget=0)
    assert {path for path in TEST_TREE | WEB_TREE | {SMOKE} if chosen.get(path) == "full"} == escalated
    # A browser file has no unit layer: planning it as one would start a browser for no test.
    assert chosen.get(SMOKE) in ("full", None)


@pytest.mark.parametrize("changed,escalated", [
    ("apps/api/routes.py", API_DECLARATIONS),
    ("packages/contracts/schemas.py", API_DECLARATIONS),
    ("apps/web/src/api.ts", {UNDO_DECLARATIONS}),
    ("tests/undo_cases.py", {UNDO_DECLARATIONS}),
    ("README.md", set()),
])
def test_declaration_guards_run_for_what_they_list_and_their_sweeps_never_as_guards(repository, seed, changed, escalated):
    chosen = select([changed], repository, seed, budget=0)
    assert {path for path in API_DECLARATIONS | {UNDO_DECLARATIONS} if chosen[path] == "full"} == escalated
    # Minutes long, so they are chosen by closeness and never required.
    for sweep in ("api_get_role_privacy_sweep", "api_command_sweep_settings", "undo_registry"):
        assert invariant_guards(repository.text[f"tests/test_{sweep}.py"]) is None


@pytest.mark.parametrize("budget", [0, BUDGET])
@pytest.mark.parametrize("sheet", ["app.css", "schedule_teams.css"])
def test_a_changed_stylesheet_always_runs_the_style_guards(repository, seed, sheet, budget):
    chosen = select([f"apps/web/public/assets/{sheet}", "tests/test_browser_form_steps.py"], repository, seed, budget=budget)
    assert {path for path in STYLES if chosen.get(path) == "full"} == STYLES


def test_every_guard_that_scans_the_test_tree_is_an_invariant(repository):
    scan = re.compile(r"""(?:Path\(__file__\)\.parent|\(ROOT / ['"]tests['"]\)|Path\(['"]tests['"]\)|\btests)\.r?glob\(""")
    scanners = {path for path in repository.tests if scan.search(repository.text[path])}
    assert TEST_TREE - {"tests/test_clock_guard.py"} <= scanners
    # Slow on purpose: they start pytest or plan the whole suite. conftest.py already marks every browser file.
    left_to_main = {"tests/test_collection_markers.py", "tests/test_ci_shard_tests.py"}
    missing = {path for path in scanners - left_to_main if invariant_guards(repository.text[path]) is None}
    assert not missing, f"Mark these with pytest.mark.invariant(guards=('tests/',)): {missing}"


@pytest.mark.parametrize("changed,caller", [
    ("apps/api/commands.py", "tests/test_bulk_command_permissions.py"),
    ("apps/api/services/notifications.py", "tests/test_inbox_ack_all.py"),  # Three imports away.
])
def test_indirect_callers_are_selected_within_the_budget(repository, seed, changed, caller):
    chosen = select([changed], repository, seed, BUDGET, edited=repository.text[changed])
    assert chosen[caller] == "full"
    # A test without a record costs what the selection takes it for, or every new test file would move the sum.
    cost = durations(seed)
    spent = sum(cost(path, depth) for path, depth in chosen.items())
    assert spent < 1.1 * BUDGET
    assert 0 < sum(map(cost, browser_tests(chosen))) <= 1.1 * BUDGET * ci_select_tests.BROWSER_FLOOR


def test_import_graph_resolves_relative_nested_and_removed_modules(small, tmp_path):
    assert small.imports["apps/api/app.py"] == {"apps/api/service.py"}
    # Every test loads conftest, so reaching a test through it says nothing.
    assert small.distances(["apps/api/service.py"]) == {
        "apps/api/service.py": 0, "apps/api/app.py": 1, "tests/test_direct.py": 1, "tests/test_far.py": 2}
    (tmp_path / "apps/api/service.py").unlink()
    removed = Repository(tmp_path, removed=["apps/api/service.py"])
    assert removed.distances(["apps/api/service.py"]) == small.distances(["apps/api/service.py"])


def test_closest_tests_come_first_and_unrelated_ones_never(small):
    changed = ["apps/api/service.py"]
    guards = {"tests/test_guard.py": "full", "tests/test_heavy.py": "full"}
    known = history(files=small.tests)
    assert select(changed, small, known, budget=10) == {**guards, "tests/test_direct.py": "full", "tests/test_far.py": "full"}
    assert select(changed, small, known, budget=3) == {**guards, "tests/test_direct.py": "full"}


@pytest.mark.parametrize("record,unit", [(None, 10), ({"seconds": 8}, 8), ({"seconds": 10, "unit": 0}, 0)])
def test_a_guards_unit_layer_without_a_time_costs_what_the_plan_packs(small, record, unit):
    """test_heavy runs its unit layer here. Until main has timed that layer, it counts in full."""
    parts = [f"tests/test_part_{number}.py" for number in range(20)]
    add(small, dict.fromkeys(parts, "import apps.api.app"))
    known = history(files=small.tests, seconds=10)
    known["files"].update((path, {"seconds": 1, "unit": 0}) for path in ("tests/test_guard.py", *parts[:3]))
    del known["files"]["tests/test_heavy.py"]
    if record:
        known["files"]["tests/test_heavy.py"] = record
    chosen = select(["apps/api/app.py"], small, known, budget=20)
    assert chosen["tests/test_heavy.py"] == "unit" and durations(known)("tests/test_heavy.py", "unit") == unit
    planned = plan_shards(chosen, known, lambda path: (False, False), max_workers=1, target=1000, cores=1)
    assert planned_work(planned["tests"]) == sum(durations(known)(path, depth) for path, depth in chosen.items())
    assert planned_work(planned["tests"]) <= 20


def test_required_tests_never_starve_the_changed_codes_own_and_closest_tests(small):
    add(small, {"tests/test_service.py": "", "tests/test_large.py": "import apps.api.service",
                "tests/test_small.py": "import apps.api.service"})
    known = history(files=small.tests)
    for path, seconds in {"tests/test_guard.py": 500, "tests/test_service.py": 90, "tests/test_large.py": 30,
                          "tests/test_far.py": 9}.items():
        known["files"][path]["seconds"] = seconds
    chosen = select(["apps/api/service.py"], small, known, budget=400)
    # The test named after the file runs whatever it costs. It leaves 10s of the closest tests' 100s. The two that fit
    # come before the test that is further away, which then no longer fits.
    assert {path for path, depth in chosen.items() if depth == "full"} == {
        "tests/test_guard.py", "tests/test_heavy.py", "tests/test_service.py", "tests/test_direct.py", "tests/test_small.py"}


@pytest.mark.parametrize("changed", [
    ["packages/contracts/rule_catalogue.py"], ["apps/api/services/planning.py"],
    ["packages/contracts/rule_catalogue.py", "apps/api/services/planning.py", "apps/api/errors.py", "apps/api/main.py"]])
def test_the_real_plan_keeps_direct_tests_beside_heavy_guards(repository, seed, tmp_path, changed):
    plan = tmp_path / "plan.json"
    subprocess.run([sys.executable, "-m", "scripts.ci_select_tests", "--history", str(tmp_path / "none"), "--plan", str(plan),
                    "--changed", *changed], cwd=ROOT, check=True, capture_output=True,
                   env={**os.environ, "CI_MAX_WORKERS": "16", "CI_TARGET_SHARD_SECONDS": "60", "GITHUB_OUTPUT": ""})
    shards = [shard for bucket in ("tests", "browser") for shard in json.loads(plan.read_text(encoding="utf-8"))[bucket]]
    planned = {argument.partition("::")[0] for shard in shards for argument in shard["full"]}
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    # Packing leaves room for start-up. Selection does not, or the guards would push these tests out.
    edited = "\n".join(repository.text[path] for path in changed if path in repository.text and not path.startswith("tests/"))
    chosen = select(changed, repository, seed, 16 * 60 * cores, edited)
    assert planned == {path for path, depth in chosen.items() if depth == "full"}
    near = {path for path, distance in repository.distances(changed).items()
            if distance == 1 and path in repository.tests}
    assert len(planned & near - HEAVY - ALWAYS) >= 20
    assert len(shards) <= 16


def test_recorded_use_selects_callers_that_no_import_shows(small):
    known = history({"apps/api/service.py": ["tests/test_client.py"], "apps/api/app.py": ["tests/test_client.py"]}, files=small.tests)
    assert select(["apps/api/service.py"], small, known, budget=10)["tests/test_client.py"] == "full"


def test_changed_tests_always_run_and_deleted_tests_never(small):
    chosen = select(["tests/test_unrelated.py", "tests/test_browser_page.py", "tests/test_deleted.py"], small, history(), budget=0)
    assert chosen["tests/test_unrelated.py"] == chosen["tests/test_browser_page.py"] == "full"
    assert "tests/test_deleted.py" not in chosen


def test_a_shared_browser_helper_selects_its_importers(repository, seed):
    chosen = select(["tests/browser_seed.py"], repository, seed, budget=BUDGET)
    assert chosen["tests/test_browser_a11y.py"] == "full"


def test_the_shared_browser_harness_runs_every_browser_test(planned, repository, tmp_path, capsys, api_calls):
    _, _, plan = planned(tmp_path, ["tests/test_browser.py"], repository, tmp_path, GH_TOKEN="")
    assert files_of(plan["browser"]) == {(path, "full") for path in browser_tests(repository.tests)}
    assert plan["test_blast_radius"]["triggered"] and api_calls == []


@pytest.fixture
def pages(small):
    """Twenty browser tests that all load every web module, as the preloaded page does. Test 7 names a drawn class."""
    add(small, {f"tests/test_browser_{number}.py": f"page.locator('.shared-view .part-{number}')" for number in range(20)})
    browser = [path for path in small.tests if "browser" in path]
    sources = dict.fromkeys(("apps/web/src/week.ts", "apps/web/public/assets/app.css"), browser)
    return small, history(sources, files=small.tests)


def browser_tests(chosen):
    return {path for path in chosen if ci_select_tests.is_browser(path)}


@pytest.mark.parametrize("source", ["apps/web/src/week.ts", "apps/web/public/assets/app.css"])
def test_a_web_change_selects_the_browser_tests_that_name_what_it_changes(pages, source):
    repository, known = pages
    edited = "box.append(el('b', {class: 'shared-view part-7'}))"
    assert browser_tests(select([source], repository, known, 100, edited)) == {"tests/test_browser_7.py"}
    # Loading a module that every page preloads, or sharing a word that every test has, is no sign of a relation.
    assert browser_tests(select([source], repository, known, 100, "shared-view")) == set()


def test_a_web_file_that_few_pages_load_selects_them(pages):
    repository, known = pages
    known["sources"]["apps/web/src/lazy.ts"] = ["tests/test_browser_3.py"]
    assert browser_tests(select(["apps/web/src/lazy.ts"], repository, known, 100)) == {"tests/test_browser_3.py"}


EVERY_PAGE = " ".join(f"part-{number}" for number in range(20))


def test_a_product_change_outside_the_web_code_runs_only_the_floor_of_browser_tests(pages):
    repository, known = pages
    count = lambda source, **options: len(browser_tests(select([source], repository, known, 16, EVERY_PAGE, **options)))
    for source in ("apps/api/service.py", "packages/contracts/schemas.py", "migrations/versions/0001_a.py"):
        assert count(source) == 16 * ci_select_tests.BROWSER_FLOOR == 1
        assert count(source, browser_floor=0.25) == 4
        assert count(source, browser_floor=0) == 0
    # The floor is for product code only, however high it is set.
    for source in ("README.md", "scripts/tool.py", ".github/workflows/ci.yml"):
        assert count(source, browser_floor=0.5) == 0


@pytest.fixture
def mixed(pages):
    """The pages, and twenty Python tests that each name one of the drawn classes. All of them use the service."""
    repository, known = pages
    python = {f"tests/test_part_{number}.py": f"import apps.api.service\nPART = 'part-{number}'\n" for number in range(20)}
    add(repository, python)
    known["files"].update(history(files=python)["files"])
    # Free, so that only the tests a test case is about use the budget.
    for path in ("guard", "heavy", "direct", "far"):
        known["files"][f"tests/test_{path}.py"]["seconds"] = 0
    return repository, known


def python_parts(chosen):
    return {path for path in chosen if path.startswith("tests/test_part_")}


@pytest.mark.parametrize("browser_seconds,browser,python", [(1, 10, 10), (3, 5, 5)])
def test_a_mixed_change_splits_by_the_related_test_time_on_each_side(mixed, browser_seconds, browser, python):
    repository, known = mixed
    for path in browser_tests(repository.tests):
        known["files"][path]["seconds"] = browser_seconds
    chosen = select(["apps/web/src/week.ts", "apps/api/service.py"], repository, known, 20, EVERY_PAGE)
    # Equal times share the 20 seconds equally. Browser tests that take three times as long get three times as much.
    assert (len(browser_tests(chosen)), len(python_parts(chosen))) == (browser, python)


def test_python_work_does_not_grow_with_the_extra_web_workers(mixed):
    repository, known = mixed
    for path in browser_tests(repository.tests):
        known["files"][path]["seconds"] = 0.5
    changed = ["apps/web/src/week.ts", "apps/api/service.py"]
    # In proportion, Python would get 16 of the 24 seconds. It gets what the same change would without its web file,
    # and the browser tests the rest.
    chosen = select(changed, repository, known, 24, EVERY_PAGE, python_budget=12)
    assert (len(browser_tests(chosen)), len(python_parts(chosen))) == (20, 12)
    # Nor does it take over what the browser tests cannot use.
    chosen = select(changed, repository, known, 24, "part-7", python_budget=12)
    assert (len(browser_tests(chosen)), len(python_parts(chosen))) == (1, 12)


def test_the_closest_python_tests_keep_their_share_of_a_mostly_browser_change(mixed):
    repository, known = mixed
    for path in browser_tests(repository.tests):
        known["files"][path]["seconds"] = 10
    # In proportion, Python would get 3 of the 32 seconds. Its share is 8, and the browser tests get the other 24.
    chosen = select(["apps/web/src/week.ts", "apps/api/service.py"], repository, known, 32, EVERY_PAGE, python_budget=16)
    assert len(browser_tests(chosen)) == 2 and len(python_parts(chosen)) >= 32 * ci_select_tests.DIRECT_SHARE


def test_a_web_change_keeps_the_python_share_and_the_browser_floor_beside_large_guards(mixed):
    repository, known = mixed
    changed = ["apps/web/src/week.ts", "apps/api/service.py"]
    known["files"]["tests/test_guard.py"]["seconds"] = 1000
    chosen = select(changed, repository, known, 32, EVERY_PAGE, python_budget=16)
    assert len(browser_tests(chosen)) == 32 * ci_select_tests.BROWSER_FLOOR == 2
    assert len(python_parts(chosen)) == 16 * ci_select_tests.DIRECT_SHARE == 4


def test_a_slow_direct_test_is_not_crowded_out_by_cheap_users_of_a_hub(small, tmp_path):
    for name in ("models", "capture"):
        (tmp_path / f"apps/api/{name}.py").write_text("", encoding="utf-8")
    repository = Repository(tmp_path)
    add(repository, {f"tests/test_hub_{number}.py": "from apps.api import models\n" for number in range(30)}
        | {"tests/test_slow.py": "from apps.api import models, capture\n"})
    known = history(files=repository.tests)
    known["files"]["tests/test_slow.py"]["seconds"] = 20
    chosen = select(["apps/api/models.py", "apps/api/capture.py"], repository, known, budget=25)
    assert chosen["tests/test_slow.py"] == "full"
    # What is left still goes to the others.
    assert sum(path.startswith("tests/test_hub_") for path in chosen) == 4


def test_a_large_distant_test_never_crowds_out_direct_tests(small):
    rare = [f"rare_word_{number}" for number in range(12)]
    add(small, {f"tests/test_filler_{number}.py": "" for number in range(40)} | {
        "tests/test_service.py": "import apps.api.service\n",
        "tests/test_near.py": f"import apps.api.service\n{rare[0]}\n",
        "tests/test_wide.py": "import apps.api.app\n" + "\n".join(rare)})
    known = history({"apps/api/service.py": ["tests/test_client.py"]}, files=small.tests, seconds=10)
    known["files"]["tests/test_wide.py"]["seconds"] = 20
    assert small.distances(["apps/api/service.py"])["tests/test_wide.py"] == 2
    # The test named after the file is first, and uses the room of the others. Then come the tests that import or use
    # the file, those that share most with the change first. The distant test shares more than any, but comes last.
    order = ["service", "near", "client", "direct", "wide"]
    for budget, count in ((30, 1), (40, 2), (50, 3), (60, 4), (80, 5)):  # The two guards take 20 seconds.
        chosen = select(["apps/api/service.py"], small, known, budget, edited=" ".join(rare))
        assert chosen.keys() - {"tests/test_guard.py", "tests/test_heavy.py"} == {
            f"tests/test_{name}.py" for name in order[:count]}, budget


def test_a_change_whose_guards_use_the_whole_budget_still_runs_related_tests(pages):
    repository, known = pages
    known["files"]["tests/test_heavy.py"]["seconds"] = 1000
    chosen = select(["apps/api/service.py"], repository, known, budget=16, edited="part-7")
    assert {"tests/test_direct.py", "tests/test_browser_7.py"} <= chosen.keys()
    # Every test but the heavy guard costs one second, so beside the two guards only the two shares are left to fill.
    assert len(chosen) <= 2 + 16 * (ci_select_tests.BROWSER_FLOOR + ci_select_tests.DIRECT_SHARE)


def test_a_checkout_without_invariant_tests_is_refused(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("", encoding="utf-8")
    with pytest.raises(SystemExit, match="No invariant tests"):
        select(["README.md"], Repository(tmp_path), history(), budget=10)


def test_recorded_needs_apply_until_the_test_changes(small):
    path = "tests/test_direct.py"
    record = {"signature": small.signature(path), "postgres": True, "web": False}
    assert small.needs({"files": {path: record}})(path) == (True, False)
    assert small.needs({"files": {path: {**record, "signature": "old"}}})(path) == (True, False)
    small.text["tests/test_unrelated.py"] = "def test_a(pg): pass\n"
    assert small.needs({"files": {}})("tests/test_unrelated.py") == (True, True)


@pytest.mark.parametrize("path", ["tests/test_web_tdz_guard.py", "tests/test_web_service_worker.py",
                                  "tests/test_compiled_client.py", "tests/test_web_design.py"])
def test_a_recorded_run_never_drops_the_web_build_node_reads_outside_python(repository, path):
    # Node reads the compiled client in its own process, where the recorder cannot see it.
    record = {"seconds": 1, "signature": repository.signature(path), "postgres": False, "web": False}
    assert repository.needs({"files": {path: record}})(path) == (False, True)


def test_every_client_module_test_keeps_the_web_build(repository):
    users = [path for path in repository.tests if "client_modules" in repository.text[path]]
    assert len(users) > 100
    history = {"files": {path: {"seconds": 1, "signature": repository.signature(path), "web": False} for path in users}}
    needs = repository.needs(history)
    assert all(needs(path)[1] for path in users)


@pytest.mark.parametrize("line", [
    "SRC = ROOT / 'apps' / 'web' / 'src'", 'SRC = ROOT.joinpath("apps", "web")', "load('generated.js')", "NAME = 'generated.ts'",
    "run(['node', script])", "run(['npm', 'test'])", "shutil.which('node')", "run('node --check x.js', shell=True)",
    "def test_a(client_modules): pass", "PATH = 'apps/web/src/dom.ts'", "from playwright.sync_api import Page"])
@pytest.mark.parametrize("where", ["tests/test_unrelated.py", "tests/support.py"])
def test_anything_that_reads_the_web_client_keeps_needs_web_whatever_its_history_says(small, line, where):
    path = "tests/test_unrelated.py"
    small.text[where] = small.text.get(where, "") + f"\n{line}\n"
    small.imports[path] = {where} - {path}
    small.imports.setdefault(where, set())
    record = {"seconds": 1, "signature": small.signature(path), "postgres": False, "web": False}
    history = {"files": {path: record}, "sources": {}}
    assert small.needs(history)(path) == (False, True)
    planned = plan_shards({path: "full"}, history, small.needs(history), max_workers=1, target=60, cores=4)
    assert matrix(planned["tests"]) == [{"shard": 1, "postgres": False, "needs_web": True}]


def test_a_plain_test_and_every_browser_test_get_the_right_web_flag(small):
    paths = ["tests/test_unrelated.py", "tests/test_browser_page.py"]
    history = {"files": {path: {"seconds": 1, "signature": small.signature(path), "web": False} for path in paths}, "sources": {}}
    planned = plan_shards(dict.fromkeys(paths, "full"), history, small.needs(history), max_workers=2, target=60, cores=4)
    assert [matrix(planned[bucket])[0]["needs_web"] for bucket in ("tests", "browser")] == [False, True]


@pytest.fixture
def full_run(monkeypatch):
    """A push to main on an idle organisation of 180 runners."""
    for name, value in {"EVENT_NAME": "push", "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
                        "CI_MAX_WORKERS": "120", "CI_ORG_CONCURRENCY": "180"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CI_PR_BUFFER", raising=False)
    monkeypatch.setattr(ci_select_tests, "busy_jobs", lambda: 0)
    return monkeypatch


@pytest.mark.parametrize("total,busy,buffer,expected", [
    ("180", 0, None, 164), ("180", 2, "", 162), ("180", 60, "16", 104), ("180", 0, "0", 180),
    ("180", 170, None, 60), ("180", 900, None, 60), ("500", 0, None, 256), ("500", 300, None, 184), ("40", 0, None, 40),
])
def test_a_full_run_takes_the_free_runners(full_run, total, busy, buffer, expected):
    full_run.setenv("CI_ORG_CONCURRENCY", total)
    full_run.setattr(ci_select_tests, "busy_jobs", lambda: busy)
    if buffer is not None:
        full_run.setenv("CI_PR_BUFFER", buffer)
    for event in ("push", "schedule", "workflow_dispatch"):
        full_run.setenv("EVENT_NAME", event)
        assert worker_limit() == expected


@pytest.mark.parametrize("event,ref,expected", [
    ("push", "refs/heads/release/v0.1", 120), ("push", "refs/heads/main", 70), ("push", "refs/heads/releases", 70),
    ("push", "refs/tags/release/v0.1", 70), ("workflow_dispatch", "refs/heads/release/v0.1", 70)])
def test_only_a_hotfix_push_takes_the_runners_kept_for_pull_requests(full_run, capsys, event, ref, expected):
    for name, value in {"EVENT_NAME": event, "GITHUB_EVENT_NAME": event, "GITHUB_REF": ref, "CI_PR_BUFFER": "50"}.items():
        full_run.setenv(name, value)
    full_run.setattr(ci_select_tests, "busy_jobs", lambda: 60)
    assert worker_limit() == expected
    assert f"{0 if expected == 120 else 50} kept for pull requests" in capsys.readouterr().out


@pytest.mark.parametrize("name,value", [
    ("CI_ORG_CONCURRENCY", ""), ("CI_ORG_CONCURRENCY", " "), ("CI_ORG_CONCURRENCY", "many"), ("CI_ORG_CONCURRENCY", "0"),
    ("CI_ORG_CONCURRENCY", "-5"), ("CI_ORG_CONCURRENCY", "1.5"), ("CI_PR_BUFFER", "few"), ("CI_PR_BUFFER", "-1"),
    ("EVENT_NAME", "pull_request")])
def test_without_a_usable_capacity_the_fixed_limit_applies(full_run, name, value):
    full_run.setenv(name, value)
    assert worker_limit() == 120
    full_run.setenv("CI_MAX_WORKERS", "900")
    assert worker_limit() == 256


@pytest.mark.parametrize("error", [TimeoutError(), OSError("no route"), KeyError("total_count"), ValueError("not JSON")])
def test_a_failed_capacity_request_never_fails_the_plan(full_run, capsys, error):
    def fail():
        raise error

    full_run.setattr(ci_select_tests, "busy_jobs", fail)
    assert worker_limit() == 120
    assert "::warning::Using 120 workers" in capsys.readouterr().out


def answer_with(monkeypatch, answer):
    for name, value in {"GH_TOKEN": "synthetic", "GITHUB_REPOSITORY": "example/synthetic",
                        "GITHUB_API_URL": "https://api.example.test"}.items():
        monkeypatch.setenv(name, value)
    requests = []

    def urlopen(request, timeout):
        assert 0 < timeout <= ci_select_tests.API_SECONDS and request.get_header("Authorization") == "Bearer synthetic"
        requests.append(request.full_url.removeprefix("https://api.example.test/repos/example/synthetic/actions/runs"))
        return io.BytesIO(json.dumps(answer(requests[-1])).encode())

    monkeypatch.setattr(ci_select_tests, "urlopen", urlopen)
    return requests


def test_busy_jobs_are_counted_over_every_active_run_and_page(monkeypatch):

    def answer(path):
        if path.startswith("?status="):
            # A run that starts between the two requests is listed by both, and counts once.
            runs = [{"id": 1}, {"id": 2}] if "in_progress" in path else [{"id": 2}]
            return {"total_count": len(runs), "workflow_runs": runs}
        if path.startswith("/2/"):
            return {"total_count": 3, "jobs": [{"status": status} for status in ("queued", "completed", "in_progress")]}
        return {"total_count": 130, "jobs": [{"status": "in_progress"}] * (100 if path.endswith("&page=1") else 30)}

    requests = answer_with(monkeypatch, answer)
    assert ci_select_tests.busy_jobs() == 132
    assert len(requests) == len(set(requests)) == 5


def test_an_unreadable_or_slow_api_answer_is_an_error_not_a_count(monkeypatch):
    answer_with(monkeypatch, lambda path: {"message": "Not Found"})
    with pytest.raises(KeyError):
        ci_select_tests.busy_jobs()
    monkeypatch.setattr(ci_select_tests, "API_SECONDS", 0)
    with pytest.raises(TimeoutError):
        ci_select_tests.busy_jobs()


@pytest.fixture(scope="module")
def planned(repository, seed):
    """Run main() for a change to these paths. Gives the workers, the arguments of select() and the plan.

    With given=False, main() finds the paths itself, as it does in CI."""
    def run(tmp_path, changed, checkout=repository, root=ROOT, given=True, **variables):
        seen, plan = {}, tmp_path / "plan.json"
        with pytest.MonkeyPatch.context() as patch:
            for name in ("CI_PR_WEB_MAX_WORKERS", "CI_PR_BROWSER_FLOOR", "CI_PR_WEB_BLAST_THRESHOLD", "CI_PR_FULL_WEB_WORKERS",
                         "CI_ORG_CONCURRENCY", "CI_PR_BUFFER", "GH_TOKEN", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "EVENT_NAME", "FULL_CI", "PR_DRAFT",
                         "CI_MAIN_MAX_WORKERS", "CI_MAIN_TARGET_SHARD_SECONDS"):
                patch.delenv(name, raising=False)
            for name, value in {"CI_MAX_WORKERS": "16", "CI_TARGET_SHARD_SECONDS": "60", **variables}.items():
                patch.setenv(name, value)
            patch.setattr(os, "sched_getaffinity", lambda pid: range(4), raising=False)
            patch.setattr(ci_select_tests, "ROOT", root)
            patch.setattr(ci_select_tests, "Repository", lambda removed=(): checkout)
            patch.setattr(ci_select_tests, "select", lambda *args, **options: seen.update(options) or select(*args, **options))
            patch.setattr(sys, "argv", ["ci_select_tests", "--history", str(tmp_path / "history.json"), "--plan", str(plan),
                                        *(["--changed", *changed] if given else [])])
            if not given:
                patch.setenv("BASE_REF", "main")
                patch.setattr(ci_select_tests, "prepare_base", lambda branch: "base")
                patch.setattr(ci_select_tests, "git", lambda *arguments: "\0".join(changed))
                patch.setattr(ci_select_tests, "changed_lines", lambda base: "")
            ci_select_tests.main()
        return seen.get("budget", 0) / 240, seen, json.loads(plan.read_text(encoding="utf-8"))
    return run


@pytest.fixture
def recorded(small, tmp_path):
    """The small checkout with a record of each test, so that planning need not read files only it has."""
    (tmp_path / "history.json").write_text(json.dumps(history(files=small.tests)), encoding="utf-8")
    return small


def planned_work(shards):
    return sum(shard["full_seconds"] + shard["unit_seconds"] for shard in shards)


@pytest.fixture
def busy(small, tmp_path):
    """A checkout with more related tests than any plan has room for: a minute each, all with a record. The real suite
    grows with every pull request, so only a fixed one can show how a plan shares its time."""
    pages = {f"tests/test_browser_{number}.py": f"PART = 'part-{number}'" for number in range(100)}
    python = {f"tests/test_part_{number}.py": f"import apps.api.service\nPART = 'part-{number}'" for number in range(200)}
    add(small, pages | python)
    # Each part is drawn by one page and named by one Python test. The web module is used by 30 Python tests.
    (tmp_path / "apps/web/src").mkdir(parents=True)
    (tmp_path / "apps/web/src/week.ts").write_text(" ".join(f"part-{number}" for number in range(200)), encoding="utf-8")
    known = history({"apps/web/src/week.ts": list(python)[:30]}, seconds=60, files=small.tests)
    (tmp_path / "history.json").write_text(json.dumps(known), encoding="utf-8")
    return small


CLIENT = "tests/test_client_"
# The files that #4425 changed. Its own run passed without the four client tests below, which then failed on main.
PR_4425 = [*(f"apps/web/src/{name}.ts" for name in (
    "app", "draft_impact", "duty_now", "forms", "planner_tools", "planner_week", "supervisor_options")),
    *(f"tests/test_{name}.py" for name in (
        "browser_refusal_messages", "browser_typed_session", "client_draft_move", "client_duty_now"))]
MISSED_BY_4425 = {f"{CLIENT}{name}.py" for name in (
    "supervisor_options", "untouched_supervisor", "kept_while_checking", "assign_override")}


def client_files(chosen):
    return {path for path in chosen if path.startswith(CLIENT)}


@pytest.mark.parametrize("budget", [0, 2 * BUDGET])
def test_the_change_that_broke_main_runs_the_client_tests_it_broke(repository, seed, budget):
    chosen = select(PR_4425, repository, seed, budget, python_budget=BUDGET)
    assert {path for path in MISSED_BY_4425 if chosen.get(path) == "full"} == MISSED_BY_4425


def test_a_client_test_runs_for_each_module_it_names_itself(small):
    add(small, {
        "tests/client_page.py": "PAGE = 'week.js'", "tests/test_support.py": "PAGE = 'week.js'",
        f"{CLIENT}compiled.py": "client_modules / 'week.js'", f"{CLIENT}source.py": "read('apps/web/src/week.ts')",
        f"{CLIENT}computed.py": "[f'{name}.js' for name in ('other', 'week')]",
        f"{CLIENT}helper.py": "from .client_page import PAGE\nOTHER = 'other.js'", f"{CLIENT}week.py": "'other.js'",
        # These name another module, one that only ends the same, or take the name from another test file.
        f"{CLIENT}other.py": "'other.js'", f"{CLIENT}longer.py": "'last_week.js' + 'other.js'",
        f"{CLIENT}borrowed.py": "from .test_support import PAGE\nOTHER = 'other.js'"})
    small.tests.remove("tests/client_page.py")
    for path in ("tests/client_page.py", "tests/test_support.py"):
        small.modules[small.module(path)] = path
    for path in small.tests:
        small.imports[path] = small.resolve(path)
    small.web_modules = {"week", "last_week", "other", "nested"}
    known = history(files=small.tests, seconds=1000)
    chosen = select(["apps/web/src/week.ts"], small, known, budget=0)
    direct = {f"{CLIENT}{name}.py" for name in ("compiled", "source", "computed", "helper", "week")}
    assert client_files(chosen) == direct and all(chosen[path] == "full" for path in direct)
    assert client_files(select(["apps/web/src/nested.ts"], small, known, budget=0)) == set()
    small.web_modules.remove("week")  # Deleted by the change.
    assert client_files(select(["apps/web/src/week.ts"], small, known, budget=0)) == direct


def test_a_client_test_that_names_no_module_runs_for_every_client_change(repository, small, seed):
    """Nothing says which modules it uses, so it must never be left out, and no list of names has to be kept."""
    unnamed = {f"{CLIENT}{name}.py" for name in ("catalogue_finding_keys", "kept_attendance")}
    for source in ("apps/web/src/zip.ts", "apps/web/src/new_module.ts"):
        chosen = select([source], repository, seed, budget=0)
        assert {path for path in unnamed if chosen.get(path) == "full"} == unnamed
    added = {f"{CLIENT}new.py": "from .test_client_named import run", f"{CLIENT}prose.py": "# Runs in Node.js."}
    add(small, {f"{CLIENT}named.py": "'other.js'", **added})
    small.web_modules = {"other", "week"}
    assert client_files(select(["apps/web/src/week.ts"], small, history(files=small.tests), budget=0)) == set(added)


@pytest.mark.parametrize("changed", ["README.md", "apps/api/service.py", "apps/web/public/assets/app.css"])
def test_a_change_outside_the_client_modules_requires_no_client_test(small, changed):
    before = select([changed], small, history(files=small.tests), budget=100)
    add(small, {f"{CLIENT}named.py": "'week.js'", f"{CLIENT}new.py": ""})
    assert select([changed], small, history(files=small.tests), budget=100) == before


def test_client_tests_push_out_no_other_test(mixed):
    repository, known = mixed
    changed = ["apps/web/src/week.ts", "apps/api/service.py"]
    before = select(changed, repository, known, 20, EVERY_PAGE)
    added = {f"{CLIENT}{number}.py": "'week.js'" for number in range(20)}
    add(repository, added)
    known["files"].update(history(files=added)["files"])
    assert select(changed, repository, known, 20, EVERY_PAGE) == {**before, **dict.fromkeys(added, "full")}


@pytest.mark.parametrize("limit,workers", [(None, 32), ("48", 48), ("4", 4), ("many", 32)])
def test_client_tests_get_their_share_of_the_web_workers(planned, busy, tmp_path, limit, workers):
    variables = {} if limit is None else {"CI_PR_WEB_MAX_WORKERS": limit}
    source = ["apps/web/src/week.ts"]
    _, _, before = planned(tmp_path, source, busy, tmp_path, **variables)
    added = {f"{CLIENT}{number}.py": "'week.js'" for number in range(20)}
    add(busy, added)
    known = json.loads((tmp_path / "history.json").read_text(encoding="utf-8"))
    known["files"].update(history(seconds=60, files=added)["files"])
    (tmp_path / "history.json").write_text(json.dumps(known), encoding="utf-8")
    used, _, plan = planned(tmp_path, source, busy, tmp_path, **variables)
    assert used == workers and len(plan["tests"]) + len(plan["browser"]) <= workers
    assert added.keys() <= {path for path, _ in files_of(plan["tests"])}
    if workers >= 32:  # Twenty more minutes of tests, but at most two for the longest shard on its four cores.
        longest = lambda shards: max(shard["full_seconds"] + shard["unit_seconds"] for shard in shards) / 4
        assert len(plan["tests"]) > len(before["tests"])
        assert longest(plan["tests"] + plan["browser"]) <= longest(before["tests"] + before["browser"]) + 120
    _, _, backend = planned(tmp_path, ["apps/api/service.py"], busy, tmp_path, **variables)
    assert not client_files(path for path, _ in files_of(backend["tests"]))
    assert len(backend["tests"]) + len(backend["browser"]) <= 16


@pytest.mark.parametrize("source", ["apps/web/src/planner_week.ts", "apps/web/src/side_panel.ts", "apps/web/src/schedule_export.ts"])
def test_a_web_module_gets_the_web_workers_and_the_browser_smoke(planned, tmp_path, source):
    workers, options, plan = planned(tmp_path, [source])
    assert workers == ci_select_tests.WEB_WORKERS == 32 and options["python_budget"] == BUDGET
    assert len(plan["tests"]) + len(plan["browser"]) <= 32
    assert any(argument.partition("::")[0] == SMOKE for shard in plan["browser"] for argument in shard["full"])


def test_a_web_change_gets_mostly_browser_tests_within_its_budget(planned, busy, tmp_path):
    workers, options, plan = planned(tmp_path, ["apps/web/src/week.ts"], busy, tmp_path)
    assert workers == 32 and options["python_budget"] == BUDGET
    assert len(plan["tests"]) + len(plan["browser"]) <= 32
    browser, python = planned_work(plan["browser"]), planned_work(plan["tests"])
    assert 0.7 < browser / (browser + python) < 0.95
    assert len(plan["browser"]) >= 22 and len(plan["tests"]) >= 2
    assert 0.95 * 2 * BUDGET < browser + python <= 2 * BUDGET


def test_a_mixed_change_gets_the_web_workers_for_both_sides(planned, busy, tmp_path):
    workers, _, plan = planned(tmp_path, ["apps/web/src/week.ts", "apps/api/service.py"], busy, tmp_path)
    assert workers == 32 and len(plan["tests"]) + len(plan["browser"]) <= 32
    assert len(plan["browser"]) >= 10 and len(plan["tests"]) >= 10
    # The guards are part of the Python budget, and the extra web workers all go to browser tests.
    assert 0.95 * BUDGET < planned_work(plan["tests"]) <= BUDGET
    assert 0.95 * BUDGET < planned_work(plan["browser"]) <= BUDGET


@pytest.mark.parametrize("source", ["apps/api/services/planning.py", "packages/contracts/rule_catalogue.py"])
def test_a_backend_change_keeps_the_normal_workers_and_a_few_browser_tests(planned, tmp_path, source):
    workers, _, plan = planned(tmp_path, [source], CI_PR_WEB_MAX_WORKERS="48")
    assert workers == 16 and len(plan["tests"]) + len(plan["browser"]) <= 16
    assert 1 <= len(plan["browser"]) <= 2
    assert 0 < planned_work(plan["browser"]) <= BUDGET * ci_select_tests.BROWSER_FLOOR


@pytest.mark.parametrize("source", ["README.md", "DELIVERY.md", ".github/pull_request_template.md", "scripts/ci_quality.py"])
def test_a_docs_or_ci_change_starts_no_browser(planned, tmp_path, source):
    workers, _, plan = planned(tmp_path, [source], CI_PR_WEB_MAX_WORKERS="48", CI_PR_BROWSER_FLOOR="0.5")
    assert workers == 16 and plan["browser"] == []


@pytest.mark.parametrize("name,value,expected", [
    ("CI_PR_WEB_MAX_WORKERS", "48", 48), ("CI_PR_WEB_MAX_WORKERS", " 1 ", 1), ("CI_PR_WEB_MAX_WORKERS", "256", 256),
    ("CI_PR_BROWSER_FLOOR", "0.125", 0.125), ("CI_PR_BROWSER_FLOOR", "0", 0), ("CI_PR_BROWSER_FLOOR", "0.5", 0.5),
    ("CI_PR_WEB_MAX_WORKERS", "", 32), ("CI_PR_BROWSER_FLOOR", " ", 1 / 16),
])
def test_repository_variables_size_a_web_change(planned, recorded, tmp_path, capsys, name, value, expected):
    workers, options, plan = planned(tmp_path, ["apps/web/src/app.ts"], recorded, **{name: value})
    assert (workers if name == "CI_PR_WEB_MAX_WORKERS" else options["browser_floor"]) == expected
    assert "::warning::" not in capsys.readouterr().out


@pytest.mark.parametrize("name,value", [
    *(("CI_PR_WEB_MAX_WORKERS", value) for value in ("many", "0", "-4", "257", "32.5", "nan")),
    *(("CI_PR_BROWSER_FLOOR", value) for value in ("some", "-0.1", "0.51", "nan", "inf", "1/16")),
])
def test_an_unusable_repository_variable_falls_back_to_its_default(planned, recorded, tmp_path, capsys, name, value):
    workers, options, _ = planned(tmp_path, ["apps/web/src/app.ts"], recorded, **{name: value})
    assert (workers, options["browser_floor"]) == (32, 1 / 16)
    assert f"::warning::{name} must be a number" in capsys.readouterr().out


def web(*names):
    return [f"apps/web/{name}" for name in names]


def files_of(shards):
    return {(argument.partition("::")[0], depth) for shard in shards for depth in ("full", "unit") for argument in shard[depth]}


SHARED = web("public/index.html", "public/assets/app.css", "public/assets/schedule_teams.css", "src/app.ts", "src/startup.ts",
             "src/loading_clock.ts", "src/dom.ts", "src/generated.ts", "src/api.ts", "src/types.ts")
LEAVES = web("src/autoschedule_live.ts", "src/rules_pack.ts", "src/published_changes.ts", "src/schedule_export.ts",
             "src/fix_list.ts")


def test_the_reach_of_a_web_file_comes_from_the_pages_and_imports_of_this_checkout(repository, seed):
    reach = ci_select_tests.web_reach([*SHARED, *LEAVES], repository, seed, ROOT)
    assert reach.keys() == {*SHARED, *LEAVES}
    assert all(reach[path] == 1 for path in SHARED[:6])
    # Far enough from the threshold that one more import does not move these across it.
    assert all(reach[path] > 0.4 for path in SHARED[6:])
    assert all(reach[path] < 0.15 for path in LEAVES)


def test_every_static_import_of_the_client_is_counted():
    _, importers = ci_select_tests.web_structure(ROOT)
    found = {(path.name, name) for path in (ROOT / "apps/web/src").rglob("*.ts")
             for name in re.findall(r"""\bfrom\s*['"]\./([\w-]+)\.js['"]""", path.read_text(encoding="utf-8"))}
    assert found and found == {(Path(path).name, Path(target).stem) for target, paths in importers.items() for path in paths}


@pytest.fixture
def client(small, tmp_path):
    """A client of ten modules: the page runs entry and boot, eight modules import hub, and only one imports leaf."""
    files = {
        "public/index.html": """<link rel="stylesheet" href="/assets/main.css"><link rel="icon" href="/assets/icon.png">
            <link rel="modulepreload" href="/assets/leaf.js"><script src="/assets/boot.js"></script>
            <script type="module" src="/assets/entry.js"></script>""",
        "public/assets/main.css": "", "public/assets/print.css": "", "public/assets/icon.png": "", "tsconfig.json": "{}",
        "src/entry.ts": "import {\n  a,\n} from './hub.js';import type {B} from './leaf.js';\nvoid import('./lazy.js');\n",
        "src/boot.ts": "import {clock} from './clock.js';\n", "src/clock.ts": "", "src/hub.ts": "import {x} from './part_0.js';",
        "src/leaf.ts": "", "src/lazy.ts": "// import {no} from './leaf.js'\n",
        **{f"src/part_{number}.ts": "export {a} from './hub.js';" for number in range(4)},
    }
    for name, text in files.items():
        path = tmp_path / "apps/web" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    add(small, {f"tests/test_browser_{number}.py": "" for number in range(4)})
    return small, tmp_path


def test_reach_is_read_from_pages_direct_importers_and_recorded_use(client):
    repository, root = client
    browser = [f"tests/test_browser_{number}.py" for number in range(4)]
    # The page preloads leaf, so every browser test has a record of it. That says nothing.
    known = history({"apps/web/src/leaf.ts": browser, "apps/web/tsconfig.json": browser, "apps/web/src/gone.ts": browser,
                     "apps/web/public/assets/print.css": [browser[0], "tests/test_client.py", "tests/test_browser_gone.py"]})
    expected = {"public/index.html": 1, "public/assets/main.css": 1, "src/entry.ts": 1, "src/boot.ts": 1, "src/clock.ts": 1,
                "src/hub.ts": 0.5, "src/part_0.ts": 0.1, "src/leaf.ts": 0.1, "src/lazy.ts": 0,
                "public/assets/print.css": 0.25, "public/assets/icon.png": 0, "tsconfig.json": 0}
    changed = [*web(*expected, "src/gone.ts"), "apps/api/service.py"]
    assert ci_select_tests.web_reach(changed, repository, known, root) == dict(zip(web(*expected), expected.values()))
    cold = ci_select_tests.web_reach(changed, repository, history(), root)
    assert cold["apps/web/public/assets/print.css"] == 0 and cold["apps/web/src/hub.ts"] == 0.5
    # However low the threshold, a file without reach never escalates.
    assert ci_select_tests.web_blast_radius(web("tsconfig.json", "src/lazy.ts", "src/gone.ts"), repository, known, 0, root) == []


@pytest.fixture
def api_calls(monkeypatch):
    """Requests to GitHub during the test. Planning survives a failed one, so raising alone would not show it."""
    calls = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        raise OSError("401")

    monkeypatch.setattr(ci_select_tests, "urlopen", urlopen)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/synthetic")
    return calls


@pytest.mark.parametrize("source", web("src/app.ts", "src/dom.ts", "src/loading_clock.ts", "public/assets/app.css"))
def test_a_change_to_the_shared_client_runs_every_browser_test_and_the_same_python_tests(
        planned, repository, tmp_path, capsys, api_calls, source):
    summary = tmp_path / "summary.md"
    _, _, plan = planned(tmp_path, [source], GH_TOKEN="", CI_ORG_CONCURRENCY="180", GITHUB_STEP_SUMMARY=str(summary))
    output = capsys.readouterr().out
    assert files_of(plan["browser"]) == {(path, "full") for path in browser_tests(repository.tests)}
    assert 32 < len(plan["tests"]) + len(plan["browser"]) <= 60
    blast = plan["web_blast_radius"]
    assert blast["triggered"] and blast["threshold"] == 0.25 and [file["path"] for file in blast["files"]] == [source]
    assert (blast["browser_tests"], blast["browser_shards"]) == (len(browser_tests(repository.tests)), len(plan["browser"]))
    assert blast["note"] in output and blast["note"] in summary.read_text(encoding="utf-8")
    assert api_calls == [] and "::warning::" not in output

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ci_select_tests, "web_blast_radius", lambda *args: [])
        _, _, normal = planned(tmp_path, [source])
    assert files_of(normal["tests"]) == files_of(plan["tests"])
    assert files_of(normal["browser"]) < files_of(plan["browser"])


@pytest.mark.parametrize("source", [*web("src/autoschedule_live.ts", "src/rules_pack.ts", "tsconfig.json", "src/gone.ts"),
                                    "apps/api/services/planning.py"])
def test_a_change_with_little_reach_keeps_the_normal_plan(planned, repository, tmp_path, api_calls, source):
    summary = tmp_path / "summary.md"
    _, _, plan = planned(tmp_path, [source], GH_TOKEN="", CI_ORG_CONCURRENCY="180", GITHUB_STEP_SUMMARY=str(summary))
    assert "web_blast_radius" not in plan and not summary.exists() and api_calls == []
    assert len(files_of(plan["browser"])) < len(browser_tests(repository.tests))
    assert len(plan["tests"]) + len(plan["browser"]) <= (32 if source.startswith("apps/web/") else 16)


@pytest.mark.parametrize("variables,most", [
    ({}, 60), ({"CI_ORG_CONCURRENCY": "180"}, 60), ({"CI_ORG_CONCURRENCY": "20"}, 20), ({"CI_ORG_CONCURRENCY": "1"}, 16),
    ({"CI_PR_FULL_WEB_WORKERS": "80"}, 80), ({"CI_PR_FULL_WEB_WORKERS": "80", "CI_ORG_CONCURRENCY": "70"}, 70),
    ({"CI_PR_FULL_WEB_WORKERS": "8", "CI_ORG_CONCURRENCY": "180"}, 8),
])
def test_an_escalated_plan_fills_its_static_worker_limit(planned, tmp_path, capsys, api_calls, variables, most):
    _, _, plan = planned(tmp_path, web("src/app.ts"), GH_TOKEN="", EVENT_NAME="pull_request", **variables)
    assert len(plan["tests"]) + len(plan["browser"]) == most
    assert api_calls == [] and "::warning::" not in capsys.readouterr().out


@pytest.mark.parametrize("total,busy,most,expected", [
    ("180", 0, 60, 60), ("180", 900, 60, 60), ("40", 900, 60, 40), ("180", 900, 20, 20),
    ("180", 100, 120, 80), ("180", 900, 120, 60), ("180", 0, 120, 120), ("1", 0, 60, 16),
])
def test_with_a_token_an_escalated_plan_shrinks_to_the_free_runners_but_not_below_a_full_run(
        monkeypatch, total, busy, most, expected):
    # The buffer is kept for pull requests, so it never counts against one.
    for name, value in {"GH_TOKEN": "synthetic", "CI_ORG_CONCURRENCY": total, "CI_PR_BUFFER": "50"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(ci_select_tests, "busy_jobs", lambda: busy)
    assert ci_select_tests.full_web_worker_limit(most) == expected


def test_an_escalated_plan_survives_a_failed_request_and_an_unusable_capacity(monkeypatch, capsys, api_calls):
    monkeypatch.setenv("GH_TOKEN", "synthetic")
    monkeypatch.setenv("CI_ORG_CONCURRENCY", "40")
    assert ci_select_tests.full_web_worker_limit(60) == 40
    assert api_calls and "::warning::Using 40 workers" in capsys.readouterr().out
    for value in ("many", "0", "-5", "1.5"):
        monkeypatch.setenv("CI_ORG_CONCURRENCY", value)
        assert ci_select_tests.full_web_worker_limit(60) == 60
        assert "::warning::CI_ORG_CONCURRENCY must be" in capsys.readouterr().out


# What ci.yml gives the plan of a pull request with the full-ci label.
FULL_CI = {"EVENT_NAME": "pull_request", "FULL_CI": "true", "GH_TOKEN": "", "CI_ORG_CONCURRENCY": "180",
           "CI_MAX_WORKERS": "120", "CI_TARGET_SHARD_SECONDS": "90"}


@pytest.mark.parametrize("source", ["README.md", "apps/api/commands.py", *web("src/week.ts", "src/app.ts")])
def test_the_full_ci_label_runs_every_test_like_a_full_run(planned, repository, tmp_path, capsys, api_calls, source):
    _, seen, plan = planned(tmp_path, [source], given=False, **FULL_CI)
    output = capsys.readouterr().out
    assert not seen and "changed" not in plan and "web_blast_radius" not in plan
    everything = {(path, "full") for path in repository.tests}
    assert files_of(plan["tests"]) | files_of(plan["browser"]) == everything
    assert files_of(plan["browser"]) == {(path, "full") for path in browser_tests(repository.tests)}
    # More than any web change gets, so neither CI_PR_WEB_MAX_WORKERS nor CI_PR_FULL_WEB_WORKERS applies.
    assert 60 < len(plan["tests"]) + len(plan["browser"]) <= 120
    assert api_calls == [] and "::warning::" not in output

    _, _, pushed = planned(tmp_path, [], given=False, **{**FULL_CI, "EVENT_NAME": "push", "FULL_CI": "false",
                                                          "CI_ORG_CONCURRENCY": ""})
    assert pushed == plan


@pytest.mark.parametrize("variables", [{"FULL_CI": "false"}, {"FULL_CI": ""}, {}])
@pytest.mark.parametrize("source", ["apps/api/services/planning.py", *web("src/week.ts")])
def test_without_the_label_a_pull_request_still_gets_its_selection(planned, repository, tmp_path, api_calls, source, variables):
    workers, _, plan = planned(tmp_path, [source], given=False, EVENT_NAME="pull_request", GH_TOKEN="",
                               CI_ORG_CONCURRENCY="180", **variables)
    limit = 32 if source.startswith("apps/web/") else 16
    assert workers == limit and len(plan["tests"]) + len(plan["browser"]) <= limit
    assert plan["changed"] == [source] and api_calls == []
    assert len(files_of(plan["tests"]) | files_of(plan["browser"])) < len(repository.tests)


def test_paths_given_by_hand_are_planned_whatever_the_label_says(planned, tmp_path):
    _, _, labelled = planned(tmp_path, ["apps/api/services/planning.py"], **{**FULL_CI, "CI_MAX_WORKERS": "16"})
    _, _, plain = planned(tmp_path, ["apps/api/services/planning.py"], CI_TARGET_SHARD_SECONDS="90")
    assert labelled == plain and labelled["changed"] == ["apps/api/services/planning.py"]


@pytest.mark.parametrize("total,buffer,most,expected", [
    ("180", "", "120", 120), ("180", "80", "120", 100), ("100", "", "120", 84), ("100", "0", "120", 100),
    ("70", "", "120", 60), ("180", "170", "120", 60), ("40", "", "120", 40),  # Never below a full run's floor.
    ("180", "", "50", 50), ("500", "", "900", 256), ("", "", "120", 120),
])
def test_a_labelled_pull_request_is_sized_without_asking_github(monkeypatch, capsys, api_calls, total, buffer, most, expected):
    for name, value in {**FULL_CI, "CI_ORG_CONCURRENCY": total, "CI_PR_BUFFER": buffer, "CI_MAX_WORKERS": most}.items():
        monkeypatch.setenv(name, value)
    assert worker_limit(ci_select_tests.full_ci()) == expected
    output = capsys.readouterr().out
    assert api_calls == [] and "::warning::" not in output and "busy" not in output


# What ci.yml gives the plan of a pull request without the label.
UNLABELLED = {"EVENT_NAME": "pull_request", "FULL_CI": "false", "GH_TOKEN": "", "CI_ORG_CONCURRENCY": "180",
              "CI_MAIN_MAX_WORKERS": "120", "CI_MAIN_TARGET_SHARD_SECONDS": "90"}


def outputs(path):
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines())


def test_every_extra_full_run_path_exists_and_none_repeats_a_critical_path():
    extra = ci_select_tests.FULL_CI_EXTRA_PATHS
    assert ci_select_tests.FULL_CI_PATHS == CRITICAL_PATHS + extra
    assert len(set(extra)) == len(extra) and not names_on(CRITICAL_PATHS, extra)
    for path in extra:
        assert (ROOT / path).is_dir() if path.endswith("/") else (ROOT / path).is_file(), path


@pytest.mark.parametrize("path", [
    "packages/domain/cp_sat.py", "apps/worker/main.py", "migrations/versions/0001_synthetic.py", "tests/conftest.py",
    "apps/api/db.py", "apps/api/auth.py", "apps/api/models.py", "apps/api/services/jobs.py",
    "apps/api/services/approved_rules.py", ".github/workflows/ci.yml", *ci_select_tests.FULL_CI_EXTRA_PATHS])
def test_a_critical_or_high_risk_path_escalates(path):
    assert ci_select_tests.full_ci_escalation(["README.md", path, "apps/web/src/week.ts"]) == [path]


@pytest.mark.parametrize("path", [
    "apps/api/services/home.py", "apps/web/src/foo.ts", "tests/test_about.py", "README.md", "DELIVERY.md",
    # Only the named file or directory counts, not one that is named like it.
    "apps/api/models.py.md", "apps/workers/main.py", "tests/unit/conftest.py", "docs/packages/domain/notes.md"])
def test_an_ordinary_path_does_not_escalate(path):
    assert ci_select_tests.full_ci_escalation([path]) == []


def test_the_paths_that_escalate_are_sorted_and_named_once():
    assert ci_select_tests.full_ci_escalation(["migrations/env.py", "README.md", "apps/worker/main.py", "migrations/env.py"]) == [
        "apps/worker/main.py", "migrations/env.py"]


@pytest.mark.parametrize("changed,escalated", [
    (["apps/worker/main.py"], ["apps/worker/main.py"]),
    # app.ts alone would run every browser test on CI_PR_FULL_WEB_WORKERS.
    (["migrations/env.py", "apps/api/auth.py", *web("src/app.ts")], ["apps/api/auth.py", "migrations/env.py"]),
])
def test_an_escalated_pull_request_gets_the_plan_of_a_labelled_one(
        planned, repository, tmp_path, capsys, api_calls, changed, escalated):
    summary, output = tmp_path / "summary.md", tmp_path / "output"
    _, seen, plan = planned(tmp_path, changed, given=False, **UNLABELLED, GITHUB_STEP_SUMMARY=str(summary),
                            GITHUB_OUTPUT=str(output), CI_PR_WEB_MAX_WORKERS="8", CI_PR_FULL_WEB_WORKERS="8")
    printed = capsys.readouterr().out
    assert not seen and files_of(plan["tests"]) | files_of(plan["browser"]) == {(path, "full") for path in repository.tests}
    shards = len(plan["tests"]) + len(plan["browser"])
    assert 60 < shards <= 120
    # Far below the 30-minute job limit, which 16 workers would reach.
    assert max(planned_work([shard]) for shard in plan["tests"] + plan["browser"]) < 4 * 10 * 60
    assert api_calls == [] and "::warning::" not in printed

    escalation = plan.pop("full_ci_escalation")
    assert escalation["triggered"] is True and escalation["files"] == escalated
    assert all(path in escalation["note"] for path in escalated)
    assert printed.count(escalation["note"]) == 1 and escalation["note"] in summary.read_text(encoding="utf-8")
    assert "web_blast_radius" not in plan and "blast-radius" not in printed
    assert outputs(output)["full_ci"] == "true"
    assert json.loads(outputs(output)["tests"]) == matrix(plan["tests"])

    output.unlink()
    _, _, labelled = planned(tmp_path, changed, given=False, **FULL_CI, GITHUB_OUTPUT=str(output))
    assert outputs(output)["full_ci"] == "true"
    assert labelled == plan  # The label needs no reason, so its plan names no files.


@pytest.mark.parametrize("variables,workers,target", [
    ({}, 120, 90), ({"CI_MAIN_MAX_WORKERS": "", "CI_MAIN_TARGET_SHARD_SECONDS": ""}, 120, 90),
    ({"CI_MAIN_MAX_WORKERS": "99", "CI_MAIN_TARGET_SHARD_SECONDS": "70"}, 99, 70),
    ({"CI_ORG_CONCURRENCY": "100"}, 84, 90), ({"CI_ORG_CONCURRENCY": "100", "CI_PR_BUFFER": "30"}, 70, 90),
    ({"CI_ORG_CONCURRENCY": "70"}, 60, 90), ({"CI_ORG_CONCURRENCY": ""}, 120, 90),
])
def test_an_escalated_pull_request_is_sized_by_the_full_run_variables(
        planned, recorded, tmp_path, monkeypatch, capsys, api_calls, variables, workers, target):
    seen = {}
    monkeypatch.setattr(ci_select_tests, "plan_shards", lambda *args, **options: seen.update(options) or plan_shards(*args, **options))
    planned(tmp_path, ["apps/worker/main.py"], recorded, given=False, **{**UNLABELLED, **variables})
    assert (seen["max_workers"], seen["target"]) == (workers, target - ci_select_tests.STARTUP_SECONDS)
    assert api_calls == [] and "::warning::" not in capsys.readouterr().out


@pytest.mark.parametrize("name,value", [
    *(("CI_MAIN_MAX_WORKERS", value) for value in ("bogus", "0", "-1", "257", "32.5", "9" * 400)),
    *(("CI_MAIN_TARGET_SHARD_SECONDS", value) for value in ("bogus", "nan", "inf", "-inf", "0", "-5", "99999", "1e-320")),
])
def test_an_unusable_full_run_variable_falls_back_to_its_default(
        planned, recorded, tmp_path, monkeypatch, capsys, api_calls, name, value):
    seen = {}
    monkeypatch.setattr(ci_select_tests, "plan_shards", lambda *args, **options: seen.update(options) or plan_shards(*args, **options))
    planned(tmp_path, ["apps/worker/main.py"], recorded, given=False, **{**UNLABELLED, name: value})
    assert (seen["max_workers"], seen["target"]) == (120, 90 - ci_select_tests.STARTUP_SECONDS)
    printed = capsys.readouterr().out
    assert printed.count("::warning::") == 1 and f"::warning::{name} must be a number" in printed and api_calls == []
    # An ordinary pull request does not use them, so it does not warn either.
    planned(tmp_path, ["README.md"], recorded, given=False, **{**UNLABELLED, name: value})
    assert "::warning::" not in capsys.readouterr().out


@pytest.mark.parametrize("source", ["apps/api/services/home.py", *web("src/foo.ts"), "tests/test_about.py", "README.md"])
def test_an_ordinary_pull_request_keeps_its_selection_and_size(planned, tmp_path, capsys, api_calls, source):
    summary, output = tmp_path / "summary.md", tmp_path / "output"
    workers, _, plan = planned(tmp_path, [source], given=False, **UNLABELLED, GITHUB_STEP_SUMMARY=str(summary),
                               GITHUB_OUTPUT=str(output))
    assert workers == (32 if source.startswith("apps/web/") else 16)
    assert len(plan["tests"]) + len(plan["browser"]) <= workers
    assert plan["changed"] == [source] and "full_ci_escalation" not in plan and not summary.exists()
    assert outputs(output)["full_ci"] == "false" and "Automatic full run" not in capsys.readouterr().out
    # The variables of a full run change nothing here.
    _, _, tuned = planned(tmp_path, [source], given=False, **{**UNLABELLED, "CI_MAIN_MAX_WORKERS": "7",
                                                               "CI_MAIN_TARGET_SHARD_SECONDS": "7"})
    assert tuned == plan and api_calls == []


@pytest.mark.parametrize("changed,label", [
    ([".github/workflows/ci.yml", "apps/worker/main.py"], False), (web("src/api.ts"), False),
    (["packages/domain/cp_sat.py", *web("src/app.ts")], True), (["README.md"], True)])
def test_a_draft_stays_small_whatever_it_changes_and_a_ready_one_does_not(
        planned, repository, tmp_path, capsys, api_calls, changed, label):
    summary, output = tmp_path / "summary.md", tmp_path / "output"
    # What ci.yml gives a draft: the size of an ordinary pull request, with or without the label.
    draft = {**UNLABELLED, "FULL_CI": str(label).lower(), "PR_DRAFT": "true"}
    _, _, plan = planned(tmp_path, changed, given=False, **draft, GITHUB_STEP_SUMMARY=str(summary), GITHUB_OUTPUT=str(output))
    printed = capsys.readouterr().out
    assert 0 < len(plan["tests"]) + len(plan["browser"]) <= 16
    assert plan["changed"] == changed and "full_ci_escalation" not in plan and "web_blast_radius" not in plan
    assert len(files_of(plan["tests"]) | files_of(plan["browser"])) < len(repository.tests)
    assert outputs(output)["full_ci"] == "false" and "::warning::" not in printed and api_calls == []
    for text in (printed, summary.read_text(encoding="utf-8")):
        assert "Draft pull request: capped at fast selective CI (<= 16 shards)" in text
        assert "Marking it ready for review starts a new run, with full CI when the change needs it." in text

    ready = {**(FULL_CI if label else UNLABELLED), "PR_DRAFT": "false"}
    _, _, plan = planned(tmp_path, changed, given=False, **ready)
    assert "Draft" not in capsys.readouterr().out
    assert len(plan["tests"]) + len(plan["browser"]) > 16
    assert ("full_ci_escalation" in plan) == (not label and bool(ci_select_tests.full_ci_escalation(changed)))
    assert ("web_blast_radius" in plan) == (not label and changed == web("src/api.ts"))


@pytest.mark.parametrize("source,variables,most", [
    ("apps/worker/main.py", {"CI_MAX_WORKERS": "8"}, 8), ("apps/worker/main.py", {"CI_MAX_WORKERS": "120"}, 16),
    *((path, {"CI_MAX_WORKERS": "8"}, 8) for path in web("src/api.ts")),
    *((path, {"CI_PR_WEB_MAX_WORKERS": "6"}, 6) for path in web("src/api.ts")),
    *((path, {"CI_MAX_WORKERS": "120", "CI_PR_WEB_MAX_WORKERS": "200"}, 16) for path in web("src/api.ts"))])
def test_a_draft_keeps_a_lower_limit_and_never_takes_a_higher_one(
        planned, recorded, tmp_path, monkeypatch, source, variables, most):
    seen = {}
    monkeypatch.setattr(ci_select_tests, "plan_shards", lambda *args, **options: seen.update(options) or plan_shards(*args, **options))
    workers, _, _ = planned(tmp_path, [source], recorded, given=False, **{**UNLABELLED, "PR_DRAFT": "true", **variables})
    assert workers == seen["max_workers"] == most


MALFORMED = ("wat", "bad", "nan", "inf", "-1", "0", "1e-320")


@pytest.mark.parametrize("source", ["apps/worker/main.py", *web("src/api.ts")])
@pytest.mark.parametrize("name", ["CI_MAX_WORKERS", "CI_TARGET_SHARD_SECONDS"])
@pytest.mark.parametrize("value", MALFORMED)
def test_a_malformed_size_gives_a_draft_the_defaults_and_a_warning(
        planned, recorded, tmp_path, monkeypatch, capsys, source, name, value):
    seen = {}
    monkeypatch.setattr(ci_select_tests, "plan_shards", lambda *args, **options: seen.update(options) or plan_shards(*args, **options))
    _, _, plan = planned(tmp_path, [source], recorded, given=False, **{**UNLABELLED, "PR_DRAFT": "true", name: value})
    assert (seen["max_workers"], seen["target"]) == (16, 60 - ci_select_tests.STARTUP_SECONDS)
    assert 0 < len(plan["tests"]) + len(plan["browser"]) <= 16
    printed = capsys.readouterr().out
    assert printed.count("::warning::") == 1 and f"::warning::{name} must be a number" in printed


def test_a_draft_of_the_whole_checkout_survives_two_malformed_sizes(planned, tmp_path):
    _, _, plan = planned(tmp_path, web("src/api.ts"), given=False, **{
        **UNLABELLED, "PR_DRAFT": "true", "CI_MAX_WORKERS": "wat", "CI_TARGET_SHARD_SECONDS": "1e-320"})
    assert 0 < len(plan["tests"]) + len(plan["browser"]) <= 16


@pytest.mark.parametrize("value", MALFORMED)
def test_a_malformed_size_gives_a_full_run_its_own_defaults(planned, recorded, tmp_path, monkeypatch, capsys, value):
    seen = {}
    monkeypatch.setattr(ci_select_tests, "plan_shards", lambda *args, **options: seen.update(options) or plan_shards(*args, **options))
    for variables in (FULL_CI, {**FULL_CI, "EVENT_NAME": "push", "FULL_CI": "false", "CI_ORG_CONCURRENCY": ""}):
        planned(tmp_path, ["README.md"], recorded, given=False,
                **{**variables, "CI_MAX_WORKERS": value, "CI_TARGET_SHARD_SECONDS": value})
        assert (seen["max_workers"], seen["target"]) == (120, 90 - ci_select_tests.STARTUP_SECONDS)
        assert capsys.readouterr().out.count("::warning::") == 2


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_the_draft_flag_means_nothing_outside_a_pull_request(monkeypatch, event):
    monkeypatch.setenv("PR_DRAFT", "true")
    monkeypatch.setenv("EVENT_NAME", event)
    assert not ci_select_tests.draft_pull_request()


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_the_label_flag_means_nothing_outside_a_pull_request(full_run, event):
    full_run.setenv("EVENT_NAME", event)
    full_run.setenv("FULL_CI", "true")
    full_run.setattr(ci_select_tests, "busy_jobs", lambda: 60)
    assert not ci_select_tests.full_ci() and worker_limit(ci_select_tests.full_ci()) == 104


@pytest.mark.parametrize("name,value,expected", [
    ("CI_PR_WEB_BLAST_THRESHOLD", "0.5", 0.5), ("CI_PR_WEB_BLAST_THRESHOLD", "1", 1), ("CI_PR_WEB_BLAST_THRESHOLD", " ", 0.25),
    *(("CI_PR_WEB_BLAST_THRESHOLD", value, None) for value in ("0", "-0.1", "1.01", "nan", "nope")),
    ("CI_PR_FULL_WEB_WORKERS", "1", 1), ("CI_PR_FULL_WEB_WORKERS", "256", 256), ("CI_PR_FULL_WEB_WORKERS", "", 60),
    *(("CI_PR_FULL_WEB_WORKERS", value, None) for value in ("0", "-1", "257", "many")),
])
def test_blast_radius_variables_are_checked_only_for_a_web_change(
        planned, recorded, tmp_path, monkeypatch, capsys, name, value, expected):
    seen = {}
    radius, limit = ci_select_tests.web_blast_radius, ci_select_tests.full_web_worker_limit
    monkeypatch.setattr(ci_select_tests, "web_blast_radius",
                        lambda *args: seen.update(CI_PR_WEB_BLAST_THRESHOLD=args[3]) or radius(*args))
    monkeypatch.setattr(ci_select_tests, "full_web_worker_limit",
                        lambda most: seen.update(CI_PR_FULL_WEB_WORKERS=most) or limit(most))
    planned(tmp_path, web("src/app.ts"), recorded, **{name: value})
    default = {"CI_PR_WEB_BLAST_THRESHOLD": 0.25, "CI_PR_FULL_WEB_WORKERS": 60}[name]
    assert seen[name] == (default if expected is None else expected)
    assert (f"::warning::{name} must be a number" in capsys.readouterr().out) == (expected is None)
    seen.clear()
    planned(tmp_path, ["apps/api/service.py"], recorded, **{name: value})
    assert not seen and "::warning::" not in capsys.readouterr().out


def test_the_workflow_fetches_the_web_client_only_where_needed_and_reads_jobs_only_in_the_plan():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    for job in ("tests", "browser"):
        assert [step.get("name") or step["uses"].partition("@")[0] for step in jobs[job]["steps"]
                if step.get("if") == "matrix.needs_web"] == [
            "actions/setup-node", "actions/download-artifact", "Check the web client from Static checks"]
    # The issue line is only for a pull request. Everything else in this job always runs.
    assert [step["if"] for step in jobs["static"]["steps"] if "if" in step] == ["github.event_name == 'pull_request'"]
    assert workflow["env"]["CI_TARGET_SHARD_SECONDS"] == (
        "${{ github.event_name == 'pull_request' && (github.event.pull_request.draft"
        " || !contains(github.event.pull_request.labels.*.name, 'full-ci'))"
        " && (vars.CI_PR_TARGET_SHARD_SECONDS || vars.CI_TARGET_SHARD_SECONDS || '60')"
        " || (vars.CI_MAIN_TARGET_SHARD_SECONDS || vars.CI_TARGET_SHARD_SECONDS || '90') }}")
    # The gate reads this run's job times and checks out no code.
    assert jobs["plan"]["permissions"] == jobs["ci-gate"]["permissions"] == {"contents": "read", "actions": "read"}
    assert not [step for step in jobs["ci-gate"]["steps"] if "uses" in step]
    step, = [step for step in jobs["plan"]["steps"] if step.get("id") == "plan"]
    # A pull request's own code runs in this step, so it gets no token.
    assert step["env"]["GH_TOKEN"] == "${{ github.event_name != 'pull_request' && github.token || '' }}"
    assert step["env"]["CI_ORG_CONCURRENCY"] == "${{ vars.CI_ORG_CONCURRENCY }}"
    # A pull request that escalates is sized as the label would size it.
    for name in ("MAX_WORKERS", "TARGET_SHARD_SECONDS"):
        for variables in ({}, {f"CI_MAIN_{name}": "77"}, {"CI_TARGET_SHARD_SECONDS": "50"}):
            assert evaluate(step["env"][f"CI_MAIN_{name}"], "pull_request", **variables) == evaluate(
                workflow["env"][f"CI_{name}"], "pull_request", labels=("full-ci",), **variables)
    for name in ("CI_PR_BUFFER", "CI_PR_WEB_MAX_WORKERS", "CI_PR_BROWSER_FLOOR",
                 "CI_PR_WEB_BLAST_THRESHOLD", "CI_PR_FULL_WEB_WORKERS"):
        assert step["env"][name] == f"${{{{ vars.{name} }}}}"
    assert [path.name for path in sorted((ROOT / ".github/workflows").iterdir())] == [
        "ci.yml", "dependency-review.yml", "release.yml", "review-gate.yml"]


REPAIR = "sudo sh -c apt-get update && apt-get install -f -y"
DOWNLOAD = "python -m playwright install --with-deps chromium"
REFILL = "sudo apt-get install --reinstall --download-only -y one two"


@pytest.fixture
def install_chromium(tmp_path):
    """Runs the real step. The commands that would change this machine or wait are only recorded."""
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["browser"]["steps"]
    step, = [step for step in steps if step.get("name") == "Install Chromium"]
    log, commands, output = tmp_path / "log", tmp_path / "bin", tmp_path / "output"
    debs = tmp_path / ".cache/playwright-debs"

    def run(cached=(), downloaded=(), fails=""):
        debs.mkdir(parents=True)
        for name in cached:
            (debs / name).write_text("old", encoding="utf-8")
        commands.mkdir()
        copies = "".join(f'echo new > "{debs}/{name}"\n' for name in downloaded)
        for name in ("sudo", "python", "sleep", "timeout", "cp"):
            body = {"timeout": 'shift 2; exec "$@"\n', "cp": copies}.get(name, "")
            if name == "sudo":
                body = f'[[ "$1" != tee ]] || cat > "{tmp_path}/apt.conf"\n'
            (commands / name).write_text(f'#!/bin/bash\necho "{name} $*" >> "{log}"\n'
                                         f'case "{name} $*" in {fails or "never"}) exit 1;; esac\n{body}', encoding="utf-8")
            (commands / name).chmod(0o755)
        result = subprocess.run(["bash", "-e", "-c", step["run"]], check=False, capture_output=True, text=True,
                                env={"HOME": str(tmp_path), "GITHUB_OUTPUT": str(output), "CHROMIUM_CACHE_MATCHED_KEY": "",
                                     "PATH": f"{commands}:{os.environ['PATH']}"})
        ran = log.read_text(encoding="utf-8").splitlines()
        assert ran[0] == "sudo tee /etc/apt/apt.conf.d/99ci-timeouts"
        assert (tmp_path / "apt.conf").read_text(encoding="utf-8").splitlines() == [
            'Acquire::http::Timeout "30";', 'Acquire::https::Timeout "30";', 'Acquire::Retries "2";']
        # Every download is started by a time limit. The limit itself is not listed again below.
        limited = [re.sub(r"^timeout --kill-after=15 (180|60) ", "", line) for line in ran if line.startswith("timeout ")]
        ran = [line for line in ran[1:] if not line.startswith(("timeout ", "cp "))]
        assert [line for line in ran if line.startswith("python ") or "apt-get update" in line or "--reinstall" in line
                ] == limited
        saved = output.read_text(encoding="utf-8") if output.exists() else None
        return result, ran, saved, {path.name: path.read_text(encoding="utf-8").strip() for path in debs.glob("*.deb")}
    return run


def test_without_a_cache_chromium_is_downloaded_and_saved(install_chromium):
    result, ran, saved, debs = install_chromium(downloaded=["one_1_all.deb"])
    assert result.returncode == 0, result.stderr
    assert ran == ["sudo apt-get clean", DOWNLOAD]
    assert saved == "save_cache=true\n" and debs == {"one_1_all.deb": "new"}


@pytest.mark.parametrize("downloaded,complete", [
    (["one_2_all.deb", "two_2_amd64.deb", "three_1_all.deb"], True),
    (["one_2_all.deb"], False),  # A cache without package two would pass the next install and leave Chromium unable to start.
])
def test_cached_packages_that_do_not_install_are_replaced_by_a_complete_set(install_chromium, downloaded, complete):
    result, ran, saved, debs = install_chromium(["one_1_all.deb", "two_1%3a1_amd64.deb"], downloaded, '"sudo dpkg -i"*')
    assert result.returncode == 0, result.stderr
    assert ran[0].startswith("sudo dpkg -i --auto-deconfigure ")
    assert ran[1:] == ["sudo apt-get clean", REPAIR, DOWNLOAD, REFILL]
    assert debs == dict.fromkeys(downloaded, "new")
    assert saved == f"save_cache={str(complete).lower()}\n"


@pytest.mark.parametrize("cached,fails,before,stuck", [
    ([], '"python "*', ["sudo apt-get clean"], DOWNLOAD),
    (["one_1_all.deb"], '"sudo dpkg -i"*|"sudo sh -c apt-get update"*', ["sudo apt-get clean"], REPAIR),
    (["one_1_all.deb"], '"python "*', [], "python -m playwright install chromium"),
])
def test_a_stalled_download_is_tried_three_times_and_then_fails(install_chromium, cached, fails, before, stuck):
    result, ran, saved, _ = install_chromium(cached, fails=fails)
    assert result.returncode == 1 and "::warning::Try 3 of 3 failed" in result.stdout
    # A surviving apt-get would keep the lock from the next try.
    tries = [line for pause in (5, 15, 1)
             for line in (stuck, "sudo pkill -KILL -s SESSION", f"sleep {pause}", "sudo dpkg --configure -a")]
    assert [re.sub(r"-s \d+$", "-s SESSION", line) for line in ran if not line.startswith("sudo dpkg -i")] == [*before, *tries]
    assert saved is None


def test_a_failed_refill_is_tried_twice_and_only_costs_the_cache(install_chromium):
    result, ran, saved, _ = install_chromium(["one_1_all.deb", "two_1_all.deb"], ["one_2_all.deb", "two_2_all.deb"],
                                             '"sudo dpkg -i"*|"sudo apt-get install --reinstall"*')
    assert result.returncode == 0, result.stderr
    assert ran.count(REFILL) == 2 and len([line for line in ran if line.startswith("sudo pkill -KILL -s ")]) == 2
    assert saved == "save_cache=false\n"


def test_a_rebuilt_chromium_cache_replaces_the_restored_one():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    prefix = ("${{ runner.os }}-${{ runner.arch }}-${{ steps.playwright.outputs.version }}"
              "-${{ steps.playwright.outputs.image }}")
    users = {name for name, job in jobs.items() for step in job.get("steps", []) if "playwright-debs" in str(step.get("with"))}
    assert users == {"tests", "browser", "quality", "quality-screens", "quality-walk"}  # The shards of tests and browser share their steps.
    for name in users:
        restore, install, save = [step for step in jobs[name]["steps"] if step.get("name") == "Install Chromium"
                                  or "playwright-debs" in str(step.get("with"))]
        assert restore["uses"].startswith("actions/cache/restore@") and restore["id"] == "chromium_cache"
        assert restore["with"]["key"] == f"playwright-chromium-v2-{prefix}-${{{{ github.run_id }}}}-${{{{ github.run_attempt }}}}"
        assert restore["with"]["restore-keys"].splitlines() == [
            f"playwright-chromium-v2-{prefix}-", f"playwright-chromium-{prefix}"]
        assert install["id"] == "install_chromium"
        only = "github.job == 'browser' && " if name in ("tests", "browser") else ""
        assert save["if"] == f"{only}steps.install_chromium.outputs.save_cache == 'true'"
        assert save["uses"].startswith("actions/cache/save@") and save["continue-on-error"] is True
        assert save["with"] == {key: restore["with"][key] for key in ("path", "key")}
    # The retry on a red main uses the same bounded downloads, and stops early enough for its alert.
    retry, = [step for step in jobs["red-main-guard"]["steps"] if step.get("name") == "Install Chromium"]
    shard, = [step for step in jobs["browser"]["steps"] if step.get("name") == "Install Chromium"]
    assert retry["run"] == shard["run"] and retry["timeout-minutes"] <= 5


def git(root, *arguments):
    return subprocess.run(["git", "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.test", *arguments],
                          cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize("merged", [True, False])
def test_shallow_checkout_finds_the_pull_request_changes(tmp_path, monkeypatch, merged):
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    for number in range(4):
        git(origin, "commit", "-q", "--allow-empty", "-m", f"base {number}")
    fork = git(origin, "rev-parse", "HEAD")
    git(origin, "checkout", "-q", "-b", "topic")
    (origin / "feature.py").write_text("", encoding="utf-8")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "topic")
    git(origin, "commit", "-q", "--allow-empty", "-m", "more")
    git(origin, "checkout", "-q", "main")
    (origin / "landed.py").write_text("", encoding="utf-8")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "landed later")
    expected = git(origin, "rev-parse", "main") if merged else fork
    git(origin, "checkout", "-q", "topic")
    if merged:
        git(origin, "checkout", "-q", "-b", "pull", "main")
        git(origin, "merge", "-q", "--no-ff", "-m", "merge", "topic")
    git(tmp_path, "clone", "-q", "--depth=2", "--single-branch", "--branch", "pull" if merged else "topic", origin.as_uri(), "clone")
    monkeypatch.setattr(ci_select_tests, "ROOT", clone)
    monkeypatch.setenv("BASE_REF", "main")
    base = ci_select_tests.prepare_base("main")
    assert base == expected == git(clone, "merge-base", "HEAD", "origin/main")
    assert git(clone, "diff", "--name-only", base, "HEAD") == "feature.py"


def test_changed_lines_are_the_edited_code_outside_the_tests(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    for folder in ("apps/web", "tests"):
        (tmp_path / folder).mkdir(parents=True)
    files = {"apps/web/app.css": ".kept {}\n.before {}\n", "apps/web/notes.md": "", "tests/test_a.py": ""}
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    for name in files:
        (tmp_path / name).write_text(".kept {}\n.after {}\n", encoding="utf-8")
    git(tmp_path, "commit", "-q", "-am", "edit")
    monkeypatch.setattr(ci_select_tests, "ROOT", tmp_path)
    assert ci_select_tests.changed_lines(base) == ".before {}\n.after {}"


def test_workflow_gates_every_job_with_pinned_actions():
    source = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(source)
    jobs = workflow["jobs"]
    assert set(jobs["ci-gate"]["needs"]) == {"static", "plan", "tests", "browser"}
    assert workflow["permissions"] == {"contents": "read"}
    # PyYAML reads the "on" key as True. Pushes verify main and hotfix branches, and are never cancelled.
    assert workflow[True]["push"]["branches"] == ["main", "release/*"]
    assert workflow["concurrency"]["cancel-in-progress"] == (
        "${{ github.event_name == 'pull_request' || (github.event_name == 'workflow_dispatch' "
        "&& github.ref_name != 'main' && !startsWith(github.ref_name, 'release/')) }}")
    assert "format('ci-push-{0}', github.ref_name)" in workflow["concurrency"]["group"]
    # The release job runs no steps itself: it calls release.yml, whose own tests check its runners and actions.
    assert {job["runs-on"] for name, job in jobs.items() if name != "release"} == {"ubuntu-24.04"}
    # The organisation allows only GitHub's own actions (and a few named others), so a third-party action fails the
    # whole run before any job starts. uv is installed from its hash-pinned lock instead.
    assert all(re.fullmatch(r"actions/[\w./-]+@[0-9a-f]{40}", use) for use in re.findall(r"uses: (\S+)", source)
               if use != "./.github/workflows/release.yml")
    # The browser job shares the test job's steps, so its install is the same script.
    installs = {step["run"] for job in jobs.values() for step in job.get("steps", [])
                if "uv pip install" in step.get("run", "")}
    uv = "pip install --require-hashes --only-binary=:all: -r requirements/uv-tool.lock"
    assert len(installs) == 2 and all(uv in run for run in installs)


def evaluate(expression, event, ref_name="main", quality=None, labels=(), full_ci="", draft=False, **variables):
    """Evaluate one of ci.yml's expressions for a run. && and || return an operand, as Python's and/or do."""
    ref = f"refs/pull/{ref_name}" if event == "pull_request" else f"refs/heads/{ref_name}"
    results = SimpleNamespace(result="success", outputs=SimpleNamespace(lane="", tests="[1]", browser="[1]", full_ci=full_ci))
    context = {
        "github": SimpleNamespace(event_name=event, ref_name=ref_name, ref=ref, run_id=987, token="synthetic",
                                  event=SimpleNamespace(pull_request=SimpleNamespace(number=42, label_names=labels, draft=draft))),
        "inputs": SimpleNamespace(quality=quality),
        "vars": defaultdict(str, variables),
        "needs": defaultdict(lambda: results),
        "format": lambda text, *values: text.format(*values),
        "startsWith": lambda text, prefix: text.lower().startswith(prefix.lower()),
        "contains": lambda items, item: item.lower() in [name.lower() for name in items],
        "cancelled": lambda: False,
        "always": lambda: True,
    }
    body = re.sub(r"^\$\{\{ | \}\}$", "", expression.strip()).replace("&&", " and ").replace("||", " or ")
    body = body.replace("labels.*.name", "label_names")
    body = re.sub(r"\b(vars|needs)\.([\w-]+)", r"\1['\2']", body)
    return eval(re.sub(r"!(?!=)", " not ", body), {"__builtins__": {}}, context)


def concurrency(event, ref_name, quality=None):
    """Evaluate ci.yml's concurrency block for one run."""
    block = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["concurrency"]
    return tuple(evaluate(block[key], event, ref_name, quality) for key in ("group", "cancel-in-progress"))


@pytest.mark.parametrize("event,ref_name,quality,group,cancels", [
    ("pull_request", "42/merge", None, "ci-pr-42", True),
    ("push", "main", None, "ci-push-main", False),
    ("push", "release/v0.1.2", None, "ci-push-release/v0.1.2", False),
    ("schedule", "main", None, "ci-schedule-987", False),
    ("workflow_dispatch", "feat/x", None, "ci-dispatch-feat/x-none", True),
    ("workflow_dispatch", "feat/x", "", "ci-dispatch-feat/x-none", True),
    ("workflow_dispatch", "feat/x", "none", "ci-dispatch-feat/x-none", True),
    ("workflow_dispatch", "feat/x", "daily", "ci-dispatch-feat/x-daily", True),
    ("workflow_dispatch", "feat/y", "none", "ci-dispatch-feat/y-none", True),
    *(("workflow_dispatch", branch, quality, f"ci-dispatch-{branch}-{quality}", False)
      for branch in ("main", "release/v0.1.2") for quality in ("none", "daily", "weekly")),
])
def test_a_new_run_cancels_only_a_stale_run_of_the_same_pull_request_or_feature_branch(
        event, ref_name, quality, group, cancels):
    assert concurrency(event, ref_name, quality) == (group, cancels)


def test_no_label_starts_or_cancels_a_run():
    """A labeled event would cancel the running checks, and skipping ci-gate for an unrelated label would pass it."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert set(workflow[True]) == {"pull_request", "push", "schedule", "workflow_dispatch"}
    # The default types, and ready_for_review, which replaces a draft's small run.
    assert workflow[True]["pull_request"] == {"types": ["opened", "synchronize", "reopened", "ready_for_review"]}
    assert workflow["jobs"]["ci-gate"]["if"] == "always()"


@pytest.mark.parametrize("labels", [(), ("full-ci",)])
def test_a_draft_is_sized_like_an_ordinary_pull_request(labels):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    limits = [workflow["env"][name] for name in ("CI_MAX_WORKERS", "CI_TARGET_SHARD_SECONDS")]
    assert [evaluate(limit, "pull_request", labels=labels, draft=True) for limit in limits] == ["16", "60"]
    step, = [step for step in workflow["jobs"]["plan"]["steps"] if step.get("id") == "plan"]
    for event, draft, expected in (("pull_request", True, True), ("pull_request", False, False), ("push", True, False),
                                   ("schedule", True, False), ("workflow_dispatch", True, False)):
        assert evaluate(step["env"]["PR_DRAFT"], event, draft=draft) is expected


def test_a_draft_never_reports_the_required_check():
    """The result of an earlier run counts until the new run reports, so auto-merge could use a draft's small run."""
    name = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["ci-gate"]["name"]
    assert evaluate(name, "pull_request", draft=True) == "ci-gate (draft)"
    for event in ("pull_request", "push", "schedule", "workflow_dispatch"):
        assert evaluate(name, event) == "ci-gate"


def issue_line_check(body):
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["static"]["steps"]
    step, = [step for step in steps if step.get("name") == "Check that the pull request names its issue"]
    assert step["if"] == "github.event_name == 'pull_request'"
    assert step["env"] == {"PR_BODY": "${{ github.event.pull_request.body }}"} and "${{" not in step["run"]
    return subprocess.run(["bash", "-e", "-c", step["run"]], env={"PATH": os.environ["PATH"], "PR_BODY": body},
                          capture_output=True, text=True)


@pytest.mark.parametrize("body", [
    "Closes #1", "Fixes #2", "Resolves #3", "Refs #4", "No issue: docs cleanup", "closes #1", "REFS #4",
    "NO ISSUE: docs", "## What\r\n\r\nText.\r\n\r\nCloses #12\r\n", "<!-- hint -->\nRefs #4, refs #5"])
def test_a_pull_request_that_names_its_issue_passes(body):
    result = issue_line_check(body)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("body", [
    "", "  \r\n\t ", "No issue:", "No issue:   ", "No issue:\r\n\r\nSomething else", "No issue: <reason>", "#12", "Closes #N",
    "Closes 12", "It discloses #12", "<!-- Closes #1 -->", "<!-- No issue: hidden", "Adds a button.",
    "$(touch pwned) `touch pwned` \"; touch pwned; '"])
def test_a_pull_request_without_an_issue_line_fails_with_one_message(body, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = issue_line_check(body)
    assert result.returncode == 1 and result.stderr == "" and not list(tmp_path.iterdir())
    assert result.stdout.startswith("::error::Add 'Closes #N'") and result.stdout.count("\n") == 1


def test_the_unedited_template_does_not_pass_as_an_issue_line():
    template = (ROOT / ".github/pull_request_template.md").read_text(encoding="utf-8")
    assert issue_line_check(template).returncode == 1
    assert issue_line_check(template.replace("Closes #N", "Closes #12")).returncode == 0


@pytest.mark.parametrize("event,labels,full,workers,seconds", [
    ("pull_request", (), False, "16", "60"),
    ("pull_request", ("needs-review", "not-full-ci", "full-ci-later"), False, "16", "60"),
    ("pull_request", ("needs-review", "full-ci"), True, "120", "90"),
    *((event, (), False, "120", "90") for event in ("push", "schedule", "workflow_dispatch")),
])
def test_the_full_ci_label_sizes_the_plan_like_a_full_run_and_gives_it_no_token(event, labels, full, workers, seconds):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    step, = [step for step in workflow["jobs"]["plan"]["steps"] if step.get("id") == "plan"]
    assert evaluate(step["env"]["FULL_CI"], event, labels=labels) is full
    assert evaluate(step["env"]["GH_TOKEN"], event, labels=labels) == ("" if event == "pull_request" else "synthetic")
    limits = [workflow["env"][name] for name in ("CI_MAX_WORKERS", "CI_TARGET_SHARD_SECONDS")]
    assert [evaluate(limit, event, labels=labels) for limit in limits] == [workers, seconds]
    tuned = {"CI_PR_MAX_WORKERS": "8", "CI_MAIN_MAX_WORKERS": "99", "CI_PR_TARGET_SHARD_SECONDS": "50",
             "CI_MAIN_TARGET_SHARD_SECONDS": "70"}
    assert [evaluate(limit, event, labels=labels, **tuned) for limit in limits] == (
        ["8", "50"] if workers == "16" else ["99", "70"])


@pytest.mark.parametrize("event,full_ci,name", [
    ("pull_request", "false", "Core & changed tests"), ("pull_request", "true", "Full suite"),
    *((event, "true", "Full suite") for event in ("push", "schedule", "workflow_dispatch"))])
def test_the_job_name_says_whether_every_test_runs(event, full_ci, name):
    plan, job = (yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"][key]
                 for key in ("plan", "tests"))
    assert plan["outputs"]["full_ci"] == "${{ steps.plan.outputs.full_ci }}"
    expression, shard = re.findall(r"\$\{\{.*?\}\}", job["name"])[:2]
    assert evaluate(expression, event, full_ci=full_ci) == name and shard == "${{ matrix.shard }}"


@pytest.mark.parametrize("gate", ["success", "failure"])
def test_a_labelled_pull_request_starts_only_the_jobs_of_a_pull_request(gate):
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]

    def started(labels):
        found = set()
        for name, job in jobs.items():
            condition = job.get("if", "always()").replace("needs.ci-gate.result", f"'{gate}'")
            # GitHub skips a job whose needs were skipped, unless its condition says otherwise.
            needs = job.get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            runs_anyway = "always()" in job.get("if", "") or "cancelled()" in condition
            if (runs_anyway or found.issuperset(needs)) and evaluate(condition, "pull_request", "42/merge", labels=labels):
                found.add(name)
        return found

    assert started(("full-ci",)) == started(()) == {"static", "plan", "tests", "browser", "ci-gate"}


def gate_passes(event, *results):
    """Run the real ci-gate script the way GitHub does, with bash -e."""
    step, report = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["ci-gate"]["steps"]
    assert report["continue-on-error"] is True  # Speed never decides the gate.
    names = ("EVENT_NAME", "STATIC_RESULT", "PLAN_RESULT", "TESTS_RESULT", "BROWSER_RESULT", "BROWSER_SHARDS")
    assert set(step["env"]) == set(names) and step["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    return subprocess.run(["bash", "-e", "-c", step["run"]], env=dict(zip(names, (event, *results), strict=True)),
                          capture_output=True).returncode == 0


@pytest.mark.parametrize("event", ["pull_request", "push", "schedule", "workflow_dispatch"])
@pytest.mark.parametrize("results,passes", [
    (("success", "success", "success", "success", '[{"shard":1}]'), True),
    (("success", "success", "success", "skipped", "[]"), "pull_request"),
    (("success", "success", "success", "skipped", '[{"shard":1}]'), False),
    (("success", "success", "success", "success", "[]"), False),
    (("success", "failure", "skipped", "skipped", ""), False),
    (("success", "success", "skipped", "success", '[{"shard":1}]'), False),
    (("success", "success", "failure", "success", '[{"shard":1}]'), False),
    (("failure", "success", "success", "success", '[{"shard":1}]'), False),
    (("success", "success", "success", "failure", '[{"shard":1}]'), False),
    (("success", "success", "success", "cancelled", "[]"), False),
])
def test_gate_accepts_an_empty_browser_plan_only_for_a_pull_request(event, results, passes):
    assert gate_passes(event, *results) == (passes is True or passes == event)


@pytest.mark.parametrize("event", ["pull_request", "push", "schedule", "workflow_dispatch"])
@pytest.mark.parametrize("static", ["failure", "cancelled", "skipped"])
@pytest.mark.parametrize("shards", ['[{"shard":1}]', "[]"])
def test_static_checks_that_did_not_pass_start_no_shard_and_fail_the_gate(event, static, shards):
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    for bucket in ("tests", "browser"):
        assert set(jobs[bucket]["needs"]) == {"static", "plan"}
        # Without a status function in its condition, GitHub skips a job whose needs did not all succeed.
        assert jobs[bucket]["if"] == f"needs.plan.outputs.{bucket} != '[]'"
    assert "needs" not in jobs["static"] and "needs" not in jobs["plan"]
    assert jobs["ci-gate"]["if"] == "always()"
    assert not gate_passes(event, static, "success", "skipped", "skipped", shards)


def test_every_web_shard_uses_the_one_client_that_static_checks_built():
    source = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(source)["jobs"]
    steps = jobs["static"]["steps"]
    build, = [step for step in steps if "npm run build" in step.get("run", "")]
    # The stamp is written straight after the build it describes.
    assert build["run"].splitlines()[-2:] == ["npm run build", "python scripts/compiled_client.py stamp"]
    upload, = [step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert steps.index(upload) > steps.index(build) and "if" not in upload
    # Without the hidden .run folder the artifact would hold no compiled modules.
    assert upload["with"] == {"name": "web-client", "path": f"apps/web/dist\n{COMPILED}\n", "include-hidden-files": True,
                              "if-no-files-found": "error", "retention-days": 1, "overwrite": True}
    for bucket in ("tests", "browser"):
        steps = jobs[bucket]["steps"]
        download, = [step for step in steps if step.get("with", {}).get("name") == "web-client"]
        check, = [step for step in steps if "compiled_client.py" in step.get("run", "")]
        run, = [step for step in steps if step.get("name") == "Run shard"]
        # No path: the files go back to where they were built. Neither step may fail quietly.
        assert download["uses"].startswith("actions/download-artifact@") and download["with"] == {"name": "web-client"}
        assert check["run"].splitlines() == ["npm ci --ignore-scripts", "python scripts/compiled_client.py"]
        assert steps.index(download) < steps.index(check) < steps.index(run)
        assert not {"continue-on-error"} & (download.keys() | check.keys())
        assert not [step for step in steps if "build_web.py" in step.get("run", "")]
    # The red main guard also tests another commit, and the quality lane runs beside Static checks: both build their own.
    own = {name for name, job in jobs.items() for step in job.get("steps", []) if "build_web.py" in step.get("run", "")}
    assert own == {"red-main-guard", *(name for name in jobs if name.startswith("quality"))} - {"quality-plan", "quality-report"}


@pytest.mark.parametrize("name", ["test_web_tdz_guard.py", "test_build_web_incremental.py", "test_compiled_client.py"])
def test_a_test_that_runs_the_pinned_compiler_always_gets_a_web_shard(name):
    assert ci_select_tests.WEB_REQUIRED.search((ROOT / "tests" / name).read_text(encoding="utf-8"))
    recorded = {"files": {f"tests/{name}": {"web": False, "signature": Repository().signature(f"tests/{name}")}}}
    assert Repository().needs(recorded)(f"tests/{name}")[1] is True


def test_a_markdown_only_plan_passes_the_gate_only_for_a_pull_request(tmp_path):
    output = tmp_path / "output"
    subprocess.run([sys.executable, "-m", "scripts.ci_select_tests", "--changed", "DELIVERY.md",
                    "--history", str(tmp_path / "history.json"), "--plan", str(tmp_path / "plan.json")],
                   cwd=ROOT, env={**os.environ, "EVENT_NAME": "pull_request", "GITHUB_OUTPUT": str(output)}, check=True)
    planned = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert planned["full_ci"] == "false" and planned["browser"] == "[]" and planned["tests"] != "[]"
    for event in ("pull_request", "push", "schedule", "workflow_dispatch"):
        passed = gate_passes(event, "success", "success", "success", "skipped", planned["browser"])
        assert passed == (event == "pull_request"), event


def test_red_main_guard_runs_only_after_the_gate_fails_on_main():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    guard = jobs["red-main-guard"]
    # A cancelled run also fails ci-gate, so the guard uses !cancelled() rather than always().
    assert guard["if"] == ("${{ !cancelled() && github.event_name == 'push' && github.ref == 'refs/heads/main' "
                           "&& needs.ci-gate.result == 'failure' }}")
    assert set(guard["needs"]) == {"plan", "static", "tests", "browser", "ci-gate"}
    assert not [name for name, job in jobs.items() if "red-main-guard" in job.get("needs", [])]
    assert guard["permissions"] == {
        "actions": "read", "contents": "write", "pull-requests": "write", "issues": "write"}
    assert not [name for name, job in jobs.items() if "permissions" in job and name not in (
        "plan", "ci-gate", "red-main-guard", "red-main-cleanup", "release", "quality-plan", "quality-report")]
    # The write token reaches only the steps that call GitHub, never the retried tests.
    assert guard["steps"][0]["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert [step["name"] for step in guard["steps"] if "GH_TOKEN" in step.get("env", {})] == [
        "Fetch current main", "List open pull requests and issues", "Open the revert pull request or the alert"]


def test_workflow_scripts_never_interpolate_expressions():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    scripts = [step["run"] for job in jobs.values() for step in job.get("steps", []) if "run" in step]
    assert scripts and not [script for script in scripts if "${{" in script]


@pytest.mark.parametrize("job", ["tests", "browser"])
def test_only_failed_main_shards_upload_their_failed_tests(job):
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"][job]["steps"]
    main_push = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    run, = [step for step in steps if step.get("name") == "Run shard"]
    assert run["env"]["CI_FAILED_NODEIDS"] == (
        "${{ " + main_push + " && format('{0}/failed-nodeids-{1}-{2}.txt', "
        "runner.temp, github.job, matrix.shard) || '' }}")
    note, upload = steps[steps.index(run) + 1:][:2]
    assert note["if"] == upload["if"] == f"failure() && {main_push}"
    assert upload["with"]["name"] == "failed-nodeids-${{ github.job }}-${{ matrix.shard }}"
    # The guard tells the shards apart by the file names, because a single artifact gets no folder of its own.
    assert upload["with"]["path"] == "${{ runner.temp }}/failed-nodeids-${{ github.job }}-${{ matrix.shard }}.txt"
    assert note["run"] == 'touch "$RUNNER_TEMP/failed-nodeids-$GITHUB_JOB-$SHARD.txt"'
    assert upload["with"]["retention-days"] == 3

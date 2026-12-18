"""Keep CI shard setup conservative against the live test inventory."""

import ast
import base64
import gzip
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from scripts import affected_tests
from tests.test_postgres_markers import COLLECTION_AUDIT


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/shard_features.py"
SPEC = spec_from_file_location("shard_features", SCRIPT)
features = module_from_spec(SPEC)
SPEC.loader.exec_module(features)
SHA = "a" * 40
TEST_FILE = "tests/test_example.py"
PURE_TEST = "def test_example():\n    assert True\n"


@pytest.fixture
def candidate(tmp_path):
    root = tmp_path / "candidate"
    (root / "tests").mkdir(parents=True)
    (root / "tests/conftest.py").write_text("", encoding="utf-8")
    (root / TEST_FILE).write_text(PURE_TEST, encoding="utf-8")
    return root


def plan(files, sha=SHA):
    return {"sha": sha, "suites": {"unit": {"shards": [{"files": files}]}}}


def encode(raw, *, compresslevel=9):
    return base64.b64encode(gzip.compress(raw, compresslevel=compresslevel)).decode("ascii")


def encoded_plan(document):
    return encode(json.dumps(document).encode("utf-8"))


def detect(candidate, **overrides):
    arguments = {"suite": "unit", "shard": 1, "candidate_root": candidate, "candidate_sha": SHA,
                 "plan_encoded": encoded_plan(plan([TEST_FILE]))}
    return features.requirements(**(arguments | overrides))


@pytest.mark.parametrize("overrides", [
    pytest.param({"suite": "browser"}, id="browser"),
    pytest.param({"plan_encoded": ""}, id="missing-plan"),
    pytest.param({"plan_encoded": "!!!"}, id="bad-base64"),
    pytest.param({"plan_encoded": "YWJj"}, id="bad-gzip"),
    pytest.param({"plan_encoded": encode(b"invalid JSON")}, id="bad-json"),
    pytest.param({"plan_encoded": encoded_plan(plan([TEST_FILE], "b" * 40))}, id="wrong-sha"),
    pytest.param({"candidate_sha": "other"}, id="invalid-sha"),
    pytest.param({"plan_encoded": encoded_plan({"sha": SHA})}, id="missing-suites"),
    pytest.param({"plan_encoded": encoded_plan({"sha": SHA, "suites": {"unit": {}}})}, id="missing-shards"),
    pytest.param({"shard": 0}, id="zero-shard"),
    pytest.param({"shard": 2}, id="missing-shard"),
])
def test_uncertain_plan_requires_both_features(candidate, overrides):
    assert detect(candidate, **overrides) == (True, True)


def test_oversized_encoded_and_inflated_plans_require_both_features(candidate):
    raw = json.dumps(plan([TEST_FILE])).encode("utf-8")
    encoded = encode(raw.ljust(features.MAX_ENCODED_PLAN), compresslevel=0)
    inflated = encode(raw.ljust(features.MAX_PLAN + 1))
    assert len(encoded) > features.MAX_ENCODED_PLAN > len(inflated)
    assert detect(candidate, plan_encoded=encoded) == (True, True)
    assert detect(candidate, plan_encoded=inflated) == (True, True)


@pytest.mark.parametrize("files", [[], TEST_FILE, [None], [""], ["../test_outside.py"], ["tests/test_missing.py"]])
def test_invalid_file_list_requires_both_features(candidate, files):
    (candidate.parent / "test_outside.py").write_text(PURE_TEST, encoding="utf-8")
    assert detect(candidate, plan_encoded=encoded_plan(plan(files))) == (True, True)


def test_symlink_escape_requires_both_features(candidate):
    outside = candidate.parent / "test_outside.py"
    outside.write_text(PURE_TEST, encoding="utf-8")
    (candidate / TEST_FILE).unlink()
    (candidate / TEST_FILE).symlink_to(outside)
    assert detect(candidate) == (True, True)


def test_unreadable_source_requires_both_features(candidate):
    (candidate / TEST_FILE).write_bytes(b"\xff")
    assert detect(candidate) == (True, True)


def test_invalid_planned_source_requires_both_features(candidate):
    (candidate / TEST_FILE).write_text("def invalid(", encoding="utf-8")
    assert detect(candidate) == (True, True)


@pytest.mark.parametrize("source", [None, "def invalid("])
def test_invalid_conftest_requires_both_features(candidate, source):
    conftest = candidate / "tests/conftest.py"
    if source is None:
        conftest.unlink()
    else:
        conftest.write_text(source, encoding="utf-8")
    assert detect(candidate) == (True, True)


def test_plan_file_precedence_and_missing_file_fallback(candidate, tmp_path):
    plan_file = tmp_path / "shard-plan.json"
    assert detect(candidate, plan_file=plan_file) == (False, False)
    assert detect(candidate, plan_file=plan_file, plan_encoded=None) == (True, True)
    plan_file.write_text(json.dumps(plan([TEST_FILE])), encoding="utf-8")
    assert detect(candidate, plan_file=plan_file, plan_encoded="malformed") == (False, False)
    plan_file.write_text("malformed", encoding="utf-8")
    assert detect(candidate, plan_file=plan_file) == (True, True)


def test_cli_writes_isolated_outputs(candidate, tmp_path, monkeypatch):
    command = [sys.executable, "-I", str(SCRIPT), "--suite", "unit", "--shard", "1",
               "--candidate-root", str(candidate), "--candidate-sha", SHA,
               "--plan-file", "", "--plan-encoded", encoded_plan(plan([TEST_FILE]))]
    expected = "needs_postgres=false\nneeds_web_build=false\nweb_scan_version=2\n"
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert subprocess.check_output(command, text=True) == expected
    default = tmp_path / "github-output"
    override = tmp_path / "explicit-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(default))
    assert subprocess.check_output(command, text=True) == ""
    assert subprocess.check_output([*command, "--github-output", str(override)], text=True) == ""
    assert default.read_text() == override.read_text() == expected


@pytest.mark.parametrize("source", [
    "@pytest.mark.postgres\n" + PURE_TEST,
    "DATABASE = 'PoStGrEsQl'\n" + PURE_TEST,
    "def test_example(pg):\n    assert pg\n",
])
def test_database_markers_and_fixture(candidate, source):
    (candidate / TEST_FILE).write_text(source, encoding="utf-8")
    assert detect(candidate) == (True, False)


def test_generation_hook_and_transitive_database_fixtures(candidate):
    (candidate / "tests/conftest.py").write_text('''
import pytest

@pytest.fixture
def h(request):
    if getattr(request, "param", "sqlite") == "postgresql":
        return request.getfixturevalue("pg")
    return "sqlite"

def pytest_generate_tests(metafunc):
    if "score_check_enabled" in metafunc.fixturenames:
        metafunc.parametrize("h", ["sqlite", "postgresql"], indirect=True)

@pytest.fixture(name="first")
def get_database(request):
    return request.getfixturevalue("pg")

@pytest.fixture
def second(first):
    return first

@pytest.fixture
def third(second):
    return second
''', encoding="utf-8")
    for fixture in ("score_check_enabled", "first", "second", "third"):
        (candidate / TEST_FILE).write_text(f"def test_example({fixture}): pass\n", encoding="utf-8")
        assert detect(candidate) == (True, False), fixture
    (candidate / TEST_FILE).write_text("def test_example(h, third_party, pg_hint): pass\n", encoding="utf-8")
    assert detect(candidate) == (False, False)


@pytest.mark.parametrize("autouse", [True, False])
def test_database_fixture_requires_setup_without_explicit_use_only_if_autouse(candidate, autouse):
    (candidate / "tests/conftest.py").write_text(f'''
import pytest

@pytest.fixture
def database(pg):
    return pg

@pytest.fixture(name="prepare", autouse={autouse})
def prepare_database(database):
    return database
''', encoding="utf-8")
    assert detect(candidate) == (autouse, False)


@pytest.mark.parametrize("helper_import", [
    "from tests.db_support import prepare", "from tests import db_support", "import tests.db_support as support",
    "from .db_support import prepare", "from . import db_support", "import db_support",
])
def test_database_and_web_terms_in_two_hops_of_test_helpers(candidate, helper_import):
    (candidate / TEST_FILE).write_text(helper_import + "\n" + PURE_TEST, encoding="utf-8")
    (candidate / "tests/db_support.py").write_text("from .client_support import prepare\n", encoding="utf-8")
    (candidate / "tests/client_support.py").write_text(
        "from . import db_support\n\ndef prepare(pg):\n    return 'compiled_client'\n", encoding="utf-8",
    )
    assert detect(candidate) == (True, True)


def test_imported_test_module_only_contributes_selected_definitions(candidate):
    (candidate / "tests/test_provider.py").write_text('''
import pytest

BACKENDS = ["sqlite", pytest.param("pg", marks=pytest.mark.postgres)]

@pytest.fixture(params=BACKENDS)
def backend(request):
    return request.getfixturevalue(request.param)

def sqlite_helper():
    return "sqlite"
''', encoding="utf-8")
    (candidate / TEST_FILE).write_text("from .test_provider import backend\n" + PURE_TEST, encoding="utf-8")
    assert detect(candidate) == (True, False)
    (candidate / TEST_FILE).write_text("from .test_provider import sqlite_helper\n" + PURE_TEST, encoding="utf-8")
    assert detect(candidate) == (False, False)


@pytest.mark.parametrize("module", ["conftest", "shared_helpers"])
def test_named_local_import_only_follows_referenced_web_helpers(candidate, module):
    (candidate / "tests" / (module + ".py")).write_text('''
def plain():
    return "sqlite"

def asset_path():
    return "apps/web/dist"

def render():
    return asset_path()
''', encoding="utf-8")
    (candidate / TEST_FILE).write_text(f"from .{module} import plain\n" + PURE_TEST, encoding="utf-8")
    assert detect(candidate) == (False, False)
    (candidate / TEST_FILE).write_text(f"from .{module} import render as preview\n" + PURE_TEST, encoding="utf-8")
    assert detect(candidate) == (False, True)


def test_named_local_import_keeps_web_dependencies_run_at_import_time(candidate):
    (candidate / "tests/shared_helpers.py").write_text('''
def asset_path():
    return "apps/web/dist"

def load_asset(asset=asset_path()):
    return asset

def plain():
    return "sqlite"
''', encoding="utf-8")
    (candidate / TEST_FILE).write_text("from .shared_helpers import plain\n" + PURE_TEST, encoding="utf-8")
    assert detect(candidate) == (False, True)


@pytest.mark.parametrize(("name", "source"), [
    ("test_web_example.py", "def test_x(client_modules):\n    assert client_modules\n"),
    ("test_client_example.py", "from scripts import compiled_client\n" + PURE_TEST),
    ("test_example.py", "from scripts import compiled_client\n" + PURE_TEST),
    ("test_example.py", "DIST = 'apps/web/dist'\n" + PURE_TEST),
    ("test_example.py", "from packages import web_assets\n" + PURE_TEST),
    ("test_example.py", "from packages.web_assets import asset_url\n" + PURE_TEST),
    ("test_example.py", "url = '/sw.js'\n" + PURE_TEST),
    ("test_example.py", "url = '/assets/print.css'\n" + PURE_TEST),
    ("test_example.py", "url = '/api/branding'\n" + PURE_TEST),
    ("test_example.py", "url = '/api/admin/branding'\n" + PURE_TEST),
    ("test_example.py", "command = 'branding.update'\n" + PURE_TEST),
    ("test_example.py", "command = 'branding.undo'\n" + PURE_TEST),
    ("test_example.py", "document = branding.public(organisation)\n" + PURE_TEST),
    ("test_example.py", "url = '/api/reports/coverage?format=print'\n" + PURE_TEST),
    ("test_example.py", "params = {'format': 'print'}\n" + PURE_TEST),
    ("test_example.py", 'params = {"format": "print"}\n' + PURE_TEST),
])
def test_web_build_inputs(candidate, name, source):
    path = Path("tests", name)
    (candidate / path).write_text(source, encoding="utf-8")
    assert detect(candidate, plan_encoded=encoded_plan(plan([path.as_posix()]))) == (False, True)


def test_pure_python_file_needs_neither_feature(candidate):
    assert detect(candidate) == (False, False)


@pytest.mark.parametrize(("name", "source"), [
    ("test_web_static.py", "SRC = 'apps/web/src/app.ts'\n" + PURE_TEST),
    ("test_client_static.py", "SRC = 'apps/web/src/app.ts'\n" + PURE_TEST),
    ("test_web_css.py", "CSS = 'apps/web/public/assets/app.css'\n" + PURE_TEST),
    ("test_client_css.py", "CSS = 'public/assets/app.css'\n" + PURE_TEST),
    ("test_example.py", "CSS = 'apps/web/public/assets/app.css'\nAPI = 'releases/assets/81'\n" + PURE_TEST),
    ("test_example.py", "LAYERS = [('component', ['client_modules'])]\n" + PURE_TEST),
    ("test_example.py", "CMD = 'python scripts/build_web.py --skip-contracts && python scripts/compiled_client.py stamp'\n" + PURE_TEST),
])
def test_static_web_sources_and_non_code_literals_do_not_require_web_build(candidate, name, source):
    path = Path("tests", name)
    (candidate / path).write_text(source, encoding="utf-8")
    assert detect(candidate, plan_encoded=encoded_plan(plan([path.as_posix()]))) == (False, False)


@pytest.mark.parametrize("source", [
    "url = '/assets/print.css'\n" + PURE_TEST,
    "url = '/assets/app.js'\n" + PURE_TEST,
    "url = 'https://rota.test/assets/fonts/font.woff2'\n" + PURE_TEST,
    "CSS = 'apps/web/public/assets/app.css'\nURL = '/assets/app.js'\n" + PURE_TEST,
    "import pytest\n@pytest.mark.usefixtures('client_modules')\n" + PURE_TEST,
    "def test_example(request):\n    assert request.getfixturevalue('client_modules')\n",
    "from scripts import build_web\n" + PURE_TEST,
])
def test_built_asset_urls_and_code_web_references_require_web_build(candidate, source):
    (candidate / TEST_FILE).write_text(source, encoding="utf-8")
    assert detect(candidate) == (False, True)


def test_module_helper_import_narrows_to_accessed_attributes(candidate):
    (candidate / "tests/conftest.py").write_text('''
def plain():
    return "sqlite"

def client_modules():
    from scripts import compiled_client
    return compiled_client
''', encoding="utf-8")
    (candidate / TEST_FILE).write_text(
        "from . import conftest\n\ndef test_example():\n    assert conftest.plain() == 'sqlite'\n",
        encoding="utf-8",
    )
    assert detect(candidate) == (False, False)
    (candidate / TEST_FILE).write_text(
        "from . import conftest\n\ndef test_example():\n    assert conftest.client_modules()\n",
        encoding="utf-8",
    )
    assert detect(candidate) == (False, True)


_LIVE_UNIT_CACHE = {}


def _live_unit_paths():
    if "paths" not in _LIVE_UNIT_CACHE:
        _LIVE_UNIT_CACHE["paths"] = [
            Path(file) for file in affected_tests.test_files(ROOT) if affected_tests.suite(file) == "unit"
        ]
    return _LIVE_UNIT_CACHE["paths"]


def _live_unit_sources():
    if "sources" not in _LIVE_UNIT_CACHE:
        _LIVE_UNIT_CACHE["sources"] = features.shard_sources(ROOT, _live_unit_paths())
    return _LIVE_UNIT_CACHE["sources"]


def test_live_unit_inventory_has_no_database_false_negatives(tmp_path):
    unit_paths = _live_unit_paths()
    report = tmp_path / "unit-files.json"
    oracle = COLLECTION_AUDIT.split("class Audit:", 1)[0] + '''
class CollectUnitFiles:
    def pytest_collection_finish(self, session):
        files = {}
        for item in session.items:
            if selector.suite(item.path) == 'unit':
                path = item.path.relative_to(session.config.rootpath).as_posix()
                files[path] = files.get(path, False) or needs_postgres(item) or any(
                    item.get_closest_marker(mark) is not None for mark in ('postgres', 'postgresql')
                )
        Path(sys.argv[1]).write_text(json.dumps(files), encoding='utf-8')

raise SystemExit(pytest.main(['--collect-only', '--assert=plain', '-qq', *sys.argv[2:], '-p', 'no:cacheprovider', '-p', 'no:cov', '-p', 'no:xdist'],
                             plugins=[CollectUnitFiles()]))
'''
    proc = subprocess.Popen([sys.executable, "-c", oracle, str(report), *(path.as_posix() for path in unit_paths)],
                            cwd=ROOT, env={**os.environ, "PYTEST_ADDOPTS": ""},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        sources = _live_unit_sources()
        stdout, stderr = proc.communicate(timeout=300)
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    assert proc.returncode == 0, stdout + stderr
    files = json.loads(report.read_text(encoding="utf-8"))
    required = {path for path, needs_database in files.items() if needs_database}
    assert required, "The collection oracle must find PostgreSQL-dependent unit files"
    fixtures = features.postgres_fixture_requirements((ROOT / "tests/conftest.py").read_text(encoding="utf-8"))
    paths = [Path(path) for path in files]
    detected = {path.as_posix() for path in paths if features.needs_postgres(fixtures, sources(path))}
    missed = sorted(required - detected)
    database_free = len(files) - len(detected)
    print(f"PostgreSQL false negatives: {len(missed)}/{len(required)}. "
          f"Unit files classified PostgreSQL-free: {database_free}/{len(files)} ({database_free / len(files):.2%}).")
    assert not missed, f"PostgreSQL-dependent files missed: {missed}"
    assert database_free > len(files) / 2


def test_live_unit_inventory_has_no_web_build_false_negatives():
    # Branding representations, printable reports and compiled-client fixtures require the built web inputs.
    asset_routes = re.compile(
        r"(?:https?://[^/\s'\"`]+|(?<![A-Za-z0-9_.-]))/(?:api/(?:admin/)?branding(?:/|$)|assets/|sw\.js$)|[?&]format=print(?:&|$)"
    )
    branding_commands = {"branding.update", "branding.undo", "branding.public"}
    paths = _live_unit_paths()
    sources = _live_unit_sources()
    required = set()
    for path in paths:
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.arg) and node.arg == "client_modules"
                    or isinstance(node, ast.ImportFrom) and node.module == "packages.web_assets"
                    or isinstance(node, ast.alias) and node.name in {"packages.web_assets", "web_assets", "asset_url"}
                    or isinstance(node, ast.Attribute) and node.attr == "asset_url"
                    or isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and (node.value in branding_commands or node.value == "print" or asset_routes.search(node.value))):
                required.add(path)
                break

    detected = {path for path in paths if features.needs_web_build(path, sources(path))}
    missed = sorted(required - detected)
    web_free = len(paths) - len(detected)
    print(f"Web build false negatives: {len(missed)}/{len(required)}. "
          f"Unit files classified web-build-free: {web_free}/{len(paths)} ({web_free / len(paths):.2%}).")
    assert required, "The inventory oracle must find branding, print and asset consumers"
    assert not missed, f"Web-dependent files missed: {missed}"
    assert web_free / len(paths) >= 0.8


@pytest.fixture
def shard_steps():
    workflow = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    return workflow["jobs"]["tests"]["steps"]


def test_shard_workflow_uses_protected_features_before_database(shard_steps, tmp_path):
    inputs, detector, postgres = (next(step for step in shard_steps if step.get("id") == step_id)
                                  for step_id in ("shard-inputs", "shard-features", "postgres"))
    assert shard_steps.index(detector) == shard_steps.index(inputs) + 1
    assert shard_steps.index(postgres) == shard_steps.index(detector) + 1
    assert postgres["if"] == "inputs.suite == 'browser' || steps.shard-features.outputs.needs_postgres == 'true'"
    assert detector["working-directory"] == "."
    assert detector["env"] == {
        "SUITE": "${{ inputs.suite }}", "SHARD_INDEX": "${{ inputs.shard }}",
        "CANDIDATE_SHA": "${{ steps.event-candidate.outputs.candidate }}",
        "PLAN_FILE": "${{ steps.shard-inputs.outputs.plan }}", "SHARD_PLAN": "${{ inputs.shard_plan }}",
    }
    assert "python3 -I .trusted-controls/.github/scripts/shard_features.py" in detector["run"]
    output = tmp_path / "github-output"
    subprocess.run(["bash", "-e", "-c", detector["run"]], cwd=tmp_path,
                   env={**os.environ, "GITHUB_OUTPUT": str(output)}, check=True)
    assert output.read_text().splitlines() == ["needs_postgres=true", "needs_web_build=true"]


def test_shard_workflow_passes_option_like_plan_values(shard_steps, candidate, tmp_path):
    detector = next(step for step in shard_steps if step.get("id") == "shard-features")
    trusted_script = tmp_path / ".trusted-controls" / SCRIPT.relative_to(ROOT)
    trusted_script.parent.mkdir(parents=True)
    trusted_script.write_bytes(SCRIPT.read_bytes())
    output = tmp_path / "github-output"
    env = {**os.environ, "SUITE": "unit", "SHARD_INDEX": "1", "CANDIDATE_SHA": SHA,
           "PLAN_FILE": "--missing-plan", "SHARD_PLAN": "--bad-base64", "GITHUB_OUTPUT": str(output)}
    subprocess.run(["bash", "-e", "-c", detector["run"]], cwd=candidate.parent, env=env, check=True)
    assert output.read_text().splitlines() == ["needs_postgres=true", "needs_web_build=true", "web_scan_version=2"]


@pytest.mark.parametrize("required", ["true", "false"])
def test_setup_evidence_when_database_url_is_unset(shard_steps, tmp_path, required):
    postgres = next(step for step in shard_steps if step.get("id") == "postgres")
    setup = next(step for step in shard_steps if step.get("name") == "Check Postgres and retain runner/setup evidence")
    assert setup["env"]["NEEDS_POSTGRES"] == "${{ " + postgres["if"] + " }}"
    probe = setup["run"].split("\nPY\n", 1)[0] + "\nPY\n"
    env = {**os.environ, "HOSTED_KIND": "github-hosted", "NEEDS_POSTGRES": required}
    env.pop("TEST_POSTGRES_URL", None)
    result = subprocess.run(["bash", "-e", "-c", probe], cwd=tmp_path, env=env, capture_output=True, text=True)
    report = tmp_path / ".run/reports/setup.json"
    if required == "true":
        assert result.returncode != 0
        assert "Postgres was required for this shard but TEST_POSTGRES_URL is unset" in result.stderr
        assert not report.exists()
    else:
        assert result.returncode == 0, result.stderr
        evidence = json.loads(report.read_text(encoding="utf-8"))
        assert set(evidence) == {"runner_environment", "cpu", "platform", "meminfo", "postgres_skipped"}
        assert evidence["postgres_skipped"] is True

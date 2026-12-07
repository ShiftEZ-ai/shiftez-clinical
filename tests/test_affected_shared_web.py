from scripts import affected_tests as selector


def browser_files():
    return {test for test in selector.test_files() if selector.suite(test) == "browser"}


def test_a_shared_ui_module_selects_every_browser_test():
    tests = set(selector.test_files())
    for path in sorted(selector.SHARED_WEB_SOURCES | selector.WEB_ENTRY_SOURCES):
        owners = selector.direct_test_owners([path], tests)
        assert owners is not None and browser_files() <= owners, path
    # The collection toolbar tests never name table_view.ts; the shared rule still selects them.
    assert "tests/test_browser_collection_toolbars.py" in selector.direct_test_owners(
        ["apps/web/src/table_view.ts"], tests)


def test_a_shared_ui_module_does_not_widen_the_unit_selection():
    tests = set(selector.test_files())
    owners = selector.direct_test_owners(["apps/web/src/table_view.ts"], tests)
    unit = {test for test in tests if selector.suite(test) == "unit"}
    assert not unit <= owners


def test_a_page_module_keeps_its_direct_owners():
    tests = set(selector.test_files())
    owners = selector.direct_test_owners(["apps/web/src/planner_week.ts"], tests)
    assert owners is not None and not browser_files() <= owners


def test_a_client_source_selects_the_unit_tests_that_read_its_compiled_module():
    # An app.ts change passed its pull-request run without these, then failed them in the merge group.
    tests = set(selector.test_files())
    owners = selector.direct_test_owners(["apps/web/src/app.ts"], tests)
    assert owners is not None
    assert {"tests/test_client_app_fragments.py", "tests/test_perf_frontend_audit.py"} <= owners
    assert selector.compiled_web_tests(["apps/web/src/app.ts"]) <= owners


# Backend changes whose merge groups failed browser tests that their pull-request runs had not selected.
MISSED_BACKEND_CHANGES = [
    (["apps/api/services/bulk.py"], "tests/test_browser_perf.py"),
    (["apps/api/services/read_projection_warming.py", "apps/api/services/read_projections.py"],
     "tests/test_browser_improvements.py"),
    (["apps/api/services/departments.py", "apps/api/services/display_settings.py", "apps/api/settings.py",
      "packages/contracts/schemas.py"], "tests/test_browser_resolve_issues.py"),
    (["apps/api/commands.py", "apps/api/services/planning.py", "apps/api/snapshots.py",
      "packages/domain/rota_summary.py"], "tests/test_browser_attachments.py"),
]


def test_a_browser_driven_service_change_selects_every_browser_test():
    tests = set(selector.test_files())
    for changed, failed in MISSED_BACKEND_CHANGES:
        owners = selector.direct_test_owners(changed, tests)
        assert owners is not None and failed in owners and browser_files() <= owners, changed
    for path in ("apps/api/commands.py", "apps/api/snapshots.py", "apps/api/services/planning.py"):
        owners = selector.direct_test_owners([path], tests)
        assert owners == tests, path


def test_policy_service_selects_indirect_api_approval_coverage():
    tests = set(selector.test_files())
    owners = selector.direct_test_owners(["apps/api/services/policies.py"], tests)
    assert "tests/test_policy_transition_approvals.py" in owners


def test_other_backend_paths_keep_their_direct_owners():
    tests = set(selector.test_files())
    owners = selector.direct_test_owners(["packages/domain/conditions.py"], tests)
    assert owners is not None and not browser_files() <= owners


def test_direct_pr_ownership_uses_source_references_without_shared_fanout(tmp_path, monkeypatch):
    api = "apps/api/services/read_sample.py"
    web = "apps/web/src/app.ts"
    direct_api = "tests/test_sample.py"
    direct_browser = "tests/test_browser_client.py"
    sources = {
        api: "value = 1\n",
        web: "export const value = 1;\n",
        "apps/api/commands.py": "from apps.api.services.read_sample import value\n",
        direct_api: "from apps.api.services.read_sample import value\n",
        direct_browser: 'ASSET = "/assets/app.js"\n',
        "tests/test_browser_other.py": "from apps.api.commands import value\n",
    }
    for name, source in sources.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(selector, "ROOT", tmp_path)
    monkeypatch.setattr(selector, "TESTS", tmp_path / "tests")
    inventory = set(selector.test_files())
    assert selector.direct_test_owners([api], inventory, direct_only=True) == {direct_api}
    assert selector.direct_test_owners([web], inventory, direct_only=True) == {direct_browser}
    assert selector.direct_test_owners([api, "apps/api/unknown.py"], inventory, direct_only=True) is None


def test_shared_fixture_helpers_require_the_full_affected_suite(tmp_path, monkeypatch, capsys):
    helper = "tests/browser_cases/helper.py"
    browser_owner = "tests/browser_cases/test_browser_owner.py"
    browser_other = "tests/test_browser_other.py"
    sources = {
        helper: "value = 1\n",
        "tests/browser_cases/conftest.py": "from tests.browser_cases.helper import value\n",
        browser_owner: "def test_owner(): pass\n",
        browser_other: "def test_other(): pass\n",
        "tests/test_unit.py": "def test_unit(): pass\n",
    }
    for name, source in sources.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(selector, "ROOT", tmp_path)
    monkeypatch.setattr(selector, "TESTS", tmp_path / "tests")
    inventory = set(selector.test_files())
    owners = selector.direct_test_owners([helper], inventory, direct_only=True)
    assert owners == {browser_owner, browser_other}
    assert "FULL browser (shared test fixture)" in capsys.readouterr().out

    (tmp_path / "tests/conftest.py").write_text(sources["tests/browser_cases/conftest.py"], encoding="utf-8")
    assert selector.direct_test_owners([helper], inventory, direct_only=True) is None
    assert "FULL browser, unit (shared test fixture)" in capsys.readouterr().out


def test_compiled_readers_follow_the_python_graph_signature(tmp_path, monkeypatch):
    app = "apps/web/src/app.ts"
    page = "apps/web/src/page.ts"
    helper = "tests/compiled_reader.py"
    owner = "tests/test_compiled_owner.py"
    added = "tests/test_added.py"

    def write(path, source):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source, encoding="utf-8")

    write(app, "export const app = 1;")
    write(page, "export const page = 1;")
    write(helper, 'value = (assets / "app.js").read_text()')
    write("tests/conftest.py", 'from tests.compiled_reader import value\nurl = (assets / "page.js").as_uri()')
    write(owner, "from tests.compiled_reader import value")
    write("tests/test_unrelated.py", "def test_unrelated(): pass")

    def readers(source):
        return selector.compiled_web_tests([source], root=tmp_path)

    assert readers(app) == {owner}

    def unexpected_walk(_tree):
        raise AssertionError("A second compiled-module query should reuse the Python graph's reader index")

    with monkeypatch.context() as patch:
        patch.setattr(selector.ast, "walk", unexpected_walk)
        assert readers(page) == set()
        assert readers(app) == {owner}

    write(helper, 'value = (assets / "page.js").read_bytes()')
    assert readers(app) == set()
    assert readers(page) == {owner}
    write(added, 'url = (assets / "app.js").as_uri()')
    assert readers(app) == {added}
    (tmp_path / added).unlink()
    assert readers(app) == set()

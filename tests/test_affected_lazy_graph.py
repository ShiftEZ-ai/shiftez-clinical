"""The lazy selector graph parses fewer files, but must answer exactly like the eager graph."""
from functools import lru_cache

from scripts import affected_tests as selector


def write(root, sources):
    for name, source in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")


def test_lazy_readers_equal_the_eager_graph_for_every_repository_target(monkeypatch):
    # The checkout does not change during the test, so each graph query can skip re-reading file metadata.
    monkeypatch.setattr(selector, "_signature", lru_cache(selector._signature))
    root = selector.ROOT
    reverse, _, _, compiled = selector.graph(root)
    test_readers = {target: {source for source in sources if source.startswith("tests/")}
                    for target, sources in reverse.items()}
    test_readers = {target: sources for target, sources in test_readers.items() if sources}
    assert selector.graph(root, test_readers_only=True)[0] == test_readers

    # Lazy sources are a subset of eager ones with the same per-file edges, so eager targets cover every difference.
    lazy = selector.lazy_graph(root, test_readers_only=True)
    assert {target: lazy.get(target, set()) for target in test_readers} == test_readers

    full = selector.lazy_graph(root)
    modules = {path.with_suffix(".js").name for path in (root / "apps/web/src").rglob("*.ts")} | compiled.keys()
    assert {module: full.compiled_readers(module) for module in modules} == {
        module: compiled.get(module, set()) for module in modules}
    # Closures are unions over modules and start from the readers proven equal above, so equal answers for each
    # module with a reader prove every TypeScript change.
    for module in sorted(compiled):
        assert selector.compiled_module_tests({module}, lazy=True) == selector.compiled_module_tests({module})


def test_lazy_readers_parse_only_sources_that_can_name_the_target(tmp_path, monkeypatch):
    target = "apps/api/target_mod.py"
    sources = {
        "apps/__init__.py": "", "apps/api/__init__.py": "", target: "value = 1\n",
        "tests/__init__.py": "", "tests/sub/__init__.py": "", "tests/sub/helper.py": "value = 1\n",
        "tests/sub/conftest.py": "", "tests/test_plain.py": "import apps.api.target_mod\n",
        # Loader and plugin strings may hide the module name, so these always parse.
        "tests/test_escaped.py": 'import importlib\nimportlib.import_module("apps.api.target_\\x6dod")\n',
        "tests/test_joined.py": 'pytest_plugins = ["apps.api.target_" "mod"]\n',
        # The parser applies NFKC to identifiers.
        "tests/test_nfkc.py": "from apps.api import \uff54arget_mod\n",
        "tests/sub/test_relative.py": "from . import helper\n",
        "tests/test_unrelated.py": "def test_unrelated():\n    pass\n",
    }
    write(tmp_path, sources)
    parsed = []
    original = selector.parsed
    monkeypatch.setattr(selector, "parsed", lambda text: parsed.append(text) or original(text))

    eager = selector.graph(tmp_path, test_readers_only=True)[0]
    parsed.clear()
    lazy = selector.lazy_graph(tmp_path, test_readers_only=True)
    assert lazy.get(target) == {"tests/test_plain.py", "tests/test_escaped.py", "tests/test_joined.py",
                                "tests/test_nfkc.py"}
    assert sources["tests/test_unrelated.py"] not in parsed
    for path in {*eager, *sources}:
        assert lazy.get(path, set()) == eager.get(path, set()), path
    assert lazy.get("tests/sub/__init__.py") >= {"tests/sub/test_relative.py", "tests/sub/helper.py"}
    assert lazy.get("tests/sub/conftest.py") == {"tests/sub/__init__.py", "tests/sub/helper.py",
                                                 "tests/sub/test_relative.py"}


def test_direct_owners_parse_every_test_when_the_lazy_graph_fails(tmp_path, monkeypatch, capsys):
    write(tmp_path, {"apps/api/example.py": "value = 1\n", "tests/test_example.py": "import apps.api.example\n",
                     "tests/test_other.py": "def test_other():\n    pass\n"})
    monkeypatch.setattr(selector, "ROOT", tmp_path)
    monkeypatch.setattr(selector, "TESTS", tmp_path / "tests")
    inventory = set(selector.test_files())
    assert selector.direct_test_owners(["apps/api/example.py"], inventory, direct_only=True) == {
        "tests/test_example.py"}

    def broken(*args, **kwargs):
        raise RuntimeError("lazy graph")

    monkeypatch.setattr(selector, "lazy_graph", broken)
    assert selector.direct_test_owners(["apps/api/example.py"], inventory, direct_only=True) == {
        "tests/test_example.py"}
    assert "lazy test reader graph failed (RuntimeError); parsing every test" in capsys.readouterr().out


def test_unowned_typescript_uses_compiled_bundle_readers_before_the_full_suite(tmp_path, monkeypatch, capsys):
    write(tmp_path, {
        "apps/web/src/app.ts": 'import { page } from "./page";\nexport const app = page;\n',
        "apps/web/src/page.ts": "export const page = 1;\n",
        "apps/web/src/orphan.ts": "export const orphan = 1;\n",
        "apps/api/unowned.py": "value = 1\n",
        "tests/bundle.py": 'source = (dist / "app.js").read_text()\n',
        "tests/test_bundle.py": "from tests.bundle import source\n",
        "tests/test_other.py": "def test_other():\n    pass\n",
    })
    monkeypatch.setattr(selector, "ROOT", tmp_path)
    monkeypatch.setattr(selector, "TESTS", tmp_path / "tests")
    inventory = set(selector.test_files())
    for lazy in (True, False):
        assert selector.compiled_web_tests(["apps/web/src/page.ts"], root=tmp_path, lazy=lazy) == {
            "tests/test_bundle.py"}

    assert selector.direct_test_owners(["apps/web/src/page.ts"], inventory, direct_only=True) == {
        "tests/test_bundle.py"}
    assert selector.direct_test_owners(["apps/web/src/orphan.ts"], inventory, direct_only=True) is None
    assert "FULL (no direct test owner: apps/web/src/orphan.ts)" in capsys.readouterr().out
    # Product Python reaches the whole suite through the app, so it stays unowned.
    assert selector.direct_test_owners(["apps/api/unowned.py"], inventory, direct_only=True) is None
    assert "FULL (no direct test owner: apps/api/unowned.py)" in capsys.readouterr().out

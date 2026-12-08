import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("skip", [False, True])
def test_build_web_runs_the_contract_check_unless_ci_skips_it(tmp_path, skip):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts/build_web.py", scripts)
    (scripts / "preload_web.py").write_text(
        "def add_preloads(dist):\n    (dist / 'preloaded').write_text('yes')\n", encoding="utf-8")
    (scripts / "generate_contracts.py").write_text(
        "import sys\nfrom pathlib import Path\nassert sys.argv[1:] == ['--check']\nPath('contracts-checked').touch()\n",
        encoding="utf-8")
    (tmp_path / "package-lock.json").write_text(
        json.dumps({"packages": {"node_modules/typescript": {"version": "9.9.9"}}}), encoding="utf-8")
    compiler = tmp_path / "node_modules/typescript/bin/tsc"
    compiler.parent.mkdir(parents=True)
    compiler.write_text("", encoding="utf-8")
    (tmp_path / "apps/web/public").mkdir(parents=True)
    (tmp_path / "apps/web/public/index.html").write_text("<!doctype html>\n", encoding="utf-8")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    node = stubs / "node"
    # A stand-in compiler: report the pinned version, then emit apps/web/dist for -p.
    node.write_text('#!/bin/sh\nif [ "$2" = --version ]; then echo "Version 9.9.9"; else mkdir -p apps/web/dist; fi\n',
                    encoding="utf-8")
    node.chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run([sys.executable, "scripts/build_web.py", *(["--skip-contracts"] if skip else [])],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "contracts-checked").exists() is not skip
    assert (tmp_path / "apps/web/dist/index.html").read_text(encoding="utf-8") == "<!doctype html>\n"
    assert (tmp_path / "apps/web/dist/preloaded").exists()


def test_build_web_refuses_unknown_options(tmp_path):
    result = subprocess.run([sys.executable, str(ROOT / "scripts/build_web.py"), "--no-such-option"],
                            cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 2 and "unrecognized arguments" in result.stderr

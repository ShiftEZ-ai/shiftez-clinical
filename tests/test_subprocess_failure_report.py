"""JUnit retains the captured output of a failing test subprocess."""
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET


def test_node_failure_reports_captured_output(tmp_path):
    (tmp_path / "conftest.py").write_text("from tests.conftest import pytest_runtest_makereport\n", encoding="utf-8")
    (tmp_path / "test_probe.py").write_text('''import subprocess

def test_probe():
    subprocess.run(['node', '-e', "console.log('synthetic stdout'); throw new Error('synthetic Node failure')"],
                   capture_output=True, text=True, check=True, timeout=15)
''', encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1]), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "--confcutdir=.", "--junitxml=junit.xml",
                             "test_probe.py"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1, result.stdout + result.stderr
    failure = ET.parse(tmp_path / "junit.xml").find(".//testcase/failure")
    assert failure is not None and "CalledProcessError" in failure.get("message", "")
    text = failure.text or ""
    assert "Exit code: 1" in text
    assert "Error: synthetic Node failure" in text
    assert "stdout tail:\n  synthetic stdout" in text

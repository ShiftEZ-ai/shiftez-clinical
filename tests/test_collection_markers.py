"""Browser files must survive pytest's browser marker selection."""
import os
from pathlib import Path
import subprocess
import sys


COLLECT_BROWSER = """
from pathlib import Path
import pytest

deselected = []

class BrowserSelection:
    def pytest_deselected(self, items):
        deselected.extend(item.nodeid for item in items)

paths = sorted(str(path) for path in Path('tests').rglob('test_browser*.py'))
assert paths, 'The audit must collect real browser files'
status = pytest.main(['--collect-only', '-q', '-p', 'no:cacheprovider', '-m', 'browser', *paths],
                     plugins=[BrowserSelection()])
assert not deselected, 'Browser tests missing their marker:\\n' + '\\n'.join(deselected)
raise SystemExit(status)
"""


def test_browser_files_are_selectable_by_browser_marker():
    collected = subprocess.run([sys.executable, '-c', COLLECT_BROWSER], cwd=Path(__file__).resolve().parents[1],
                               env={**os.environ, 'PYTEST_ADDOPTS': ''}, capture_output=True, text=True)
    assert collected.returncode == 0, collected.stdout + collected.stderr

"""Run the verification command's journeys in the hosted browser shards."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from packages.domain.time import now
from .governance_support import identity
from .test_browser import browser, live_server  # noqa: F401
from .test_browser_cp_sat import cp_server  # noqa: F401
from .verify_journeys import JOURNEYS, THEMES, WIDTHS, run_journey

pytestmark = pytest.mark.browser


@pytest.fixture
def verification_worker(cp_server, browser, monkeypatch, tmp_path):
    """Run the same worker as the verifier against this test's PostgreSQL database."""
    monkeypatch.setattr(browser._browser, "live_worker", True)
    env = {**os.environ, "ROTA_SOLVER_WORKERS": "1",
           "ROTA_WORKER_ALIVE_FILE": str(tmp_path / "worker.alive")}
    entry = """
import sys
from packages.domain.time import pin_clock

pin_clock(sys.argv.pop())
from apps.worker.main import main

main()
"""
    worker = subprocess.Popen([sys.executable, "-c", entry, now().isoformat()], env=env,
                              cwd=Path(__file__).resolve().parents[1])
    try:
        yield
    finally:
        worker.terminate()
        try:
            worker.wait(timeout=10)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait()


@pytest.mark.parametrize("h", [pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("journey", JOURNEYS, ids=lambda journey: journey.id)
@pytest.mark.parametrize(("width", "theme"), tuple(zip(WIDTHS, THEMES)))
def test_verification_journey(browser, cp_server, h, tmp_path, journey, width, theme, request):
    if journey.id == "schedule-publish":
        request.getfixturevalue("verification_worker")
    identity(h, "staff_peer", ["staff"], h.seed["people"][1])
    out = Path(os.environ["PW_SCREENSHOT_DIR"]) if "PW_SCREENSHOT_DIR" in os.environ else tmp_path
    steps = run_journey(journey, browser, cp_server, h, width, theme, out)
    assert [step["name"] for step in steps] == [step.name for step in journey.steps]
    for step in steps:
        assert step["status"] == "pass", f"{step['name']}: {step['error']}"
        assert Path(step["screenshot"]).is_file()

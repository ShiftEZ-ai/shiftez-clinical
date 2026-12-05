"""Run the verification command's journeys in the hosted browser shards."""
import os
from pathlib import Path
import shutil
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
def verification_server(journey, h, request, monkeypatch, tmp_path):
    """Run the verifier's worker alongside the test server when the journey schedules jobs."""
    if journey.id != "schedule-publish":
        yield request.getfixturevalue("cp_server")
        return

    monkeypatch.setattr(h, "live_worker", True, raising=False)
    origin = request.getfixturevalue("cp_server")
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
        yield origin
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
def test_verification_journey(browser, verification_server, h, tmp_path, journey, width, theme):
    identity(h, "staff_peer", ["staff"], h.seed["people"][1])
    steps = run_journey(journey, browser, verification_server, h, width, theme, tmp_path)
    assert [step["name"] for step in steps] == [step.name for step in journey.steps]
    for step in steps:
        if step["status"] == "fail" and step["screenshot"] and (folder := os.getenv("PW_SCREENSHOT_DIR")):
            try:
                destination = Path(folder)
                destination.mkdir(parents=True, exist_ok=True)
                screenshot = Path(step["screenshot"])
                shutil.copyfile(screenshot, destination / screenshot.name)
            except OSError as exc:
                print(f"Failure screenshot not retained ({type(exc).__name__})")
        assert step["status"] == "pass", f"{step['name']}: {step['error']}"
        assert Path(step["screenshot"]).is_file()

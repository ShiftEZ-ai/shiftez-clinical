"""Run the verification command's journeys in the hosted browser shards."""
import os
from pathlib import Path

import pytest

from .governance_support import identity
from .test_browser import browser, live_server  # noqa: F401
from .test_browser_cp_sat import cp_server  # noqa: F401
from .verify_journeys import JOURNEYS, THEMES, WIDTHS, run_journey

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("h", [pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("journey", JOURNEYS, ids=lambda journey: journey.id)
@pytest.mark.parametrize(("width", "theme"), zip(WIDTHS, THEMES))
def test_verification_journey(browser, cp_server, h, tmp_path, journey, width, theme):
    identity(h, "staff_peer", ["staff"], h.seed["people"][1])
    out = Path(os.environ["PW_SCREENSHOT_DIR"]) if "PW_SCREENSHOT_DIR" in os.environ else tmp_path
    steps = run_journey(journey, browser, cp_server, h, width, theme, out, process_jobs=h.process_jobs)
    assert [step["name"] for step in steps] == [step.name for step in journey.steps]
    for step in steps:
        assert step["status"] == "pass", step
        assert Path(step["screenshot"]).is_file()

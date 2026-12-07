"""Fast checks for verification output and the committed journey map."""
import json

from scripts import verify
from .verify_journeys import MAP_PATH, VerificationError, render_map


def test_committed_json_feature_map_matches_journeys():
    assert MAP_PATH.read_text(encoding="utf-8") == render_map(), "Run python scripts/verify.py --write-map"


def test_cli_reports_setup_failure_as_json(monkeypatch, tmp_path, capsys):
    def unavailable(*_):
        raise VerificationError("The verification target is unavailable")

    monkeypatch.setattr(verify, "pin_clock", lambda _: None)
    monkeypatch.setattr(verify, "synthetic_target", unavailable)
    assert verify.main(["--journey", "staff-phone", "--out", str(tmp_path), "--base-url", "unused"]) == 1
    output = capsys.readouterr()
    assert not output.err
    report = json.loads(output.out)
    assert report["journey"] == "staff-phone"
    assert report["journeys"][0]["steps"] == [{
        "name": "Set up verification", "status": "fail", "ms": 0,
        "screenshot": None, "error": "The verification target is unavailable",
    }]

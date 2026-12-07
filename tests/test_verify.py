"""Fast checks for verification output and the committed journey map."""
from contextlib import ExitStack
from http.cookies import SimpleCookie
import json

import httpx
import pytest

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


@pytest.fixture
def verification_transport(monkeypatch):
    client = httpx.Client

    def install(respond):
        transport = httpx.MockTransport(respond)
        monkeypatch.setattr(verify.httpx, "Client", lambda **options: client(transport=transport, **options))

    return install


@pytest.mark.parametrize("layout", ["local", "production", "both"])
def test_http_harness_proves_csrf_on_a_command(verification_transport, layout):
    secure = layout != "local"
    origin = "https://rota.test" if secure else "http://127.0.0.1"
    session_cookie = "__Host-rota" if secure else "rota_session"
    attributes = "; Path=/; SameSite=lax" + ("; Secure" if secure else "")
    cookies = [("set-cookie", f"{session_cookie}=synthetic-session{attributes}; HttpOnly")]
    csrf_cookie = "__Host-rota_csrf" if secure else "rota_csrf"
    proof = "synthetic=proof" if layout == "both" else "synthetic-proof"
    wire_proof = proof.replace("=", "%3D")
    cookies.append(("set-cookie", f"{csrf_cookie}={wire_proof}{attributes}"))
    if layout == "both":
        cookies.append(("set-cookie", f"rota_csrf=stale{attributes}"))

    def respond(request):
        assert request.method == "POST" and request.headers["origin"] == origin
        if request.url.path == "/auth/login":
            return httpx.Response(200, headers=cookies, json={})
        assert request.url.path == "/api/commands"
        assert request.headers["x-csrf-token"] == proof
        assert SimpleCookie(request.headers["cookie"])[session_cookie].value == "synthetic-session"
        assert json.loads(request.content)["kind"] == "account.end_other_sessions"
        return httpx.Response(200, json={"ended": 1})

    verification_transport(respond)
    with ExitStack() as stack:
        harness = verify.HttpHarness(origin, {"admin": ("admin", "fixture-only")}, stack)
        assert harness.command("admin", "account.end_other_sessions", {"reason": "Verification test"}) == {"ended": 1}


@pytest.mark.parametrize("host_value", [None, "", "%ZZ", "%FF", "value%0A"], ids=[
    "missing", "empty-host-cookie", "bad-percent-escape", "bad-utf8", "newline",
])
def test_http_harness_refuses_missing_or_invalid_csrf(verification_transport, host_value):
    def respond(request):
        assert request.url.path == "/auth/login"
        cookies = [] if host_value is None else [
            ("set-cookie", f"__Host-rota_csrf={host_value}; Path=/; Secure; SameSite=lax"),
            ("set-cookie", "rota_csrf=legacy; Path=/; Secure; SameSite=lax"),
        ]
        return httpx.Response(200, headers=cookies, json={})

    verification_transport(respond)
    with ExitStack() as stack:
        harness = verify.HttpHarness("https://rota.test", {"admin": ("admin", "fixture-only")}, stack)
        with pytest.raises(VerificationError, match="CSRF cookie"):
            harness.client("admin")
        assert not harness.clients

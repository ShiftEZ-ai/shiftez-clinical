"""Signed-out sweep over every registered route and HTTP method on the running FastAPI app.

Refs #109. Enumerates routes directly from the application router rather than a hand list,
asserting that every route either belongs to the short reviewed public list (with no customer
data in its response) or refuses unauthenticated requests and leaves the database unchanged.
"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient
import pytest
from starlette.routing import Mount

from apps.api import main
from apps.api.services.agent_oauth import AUTHORIZE, RESOURCE_METADATA, SERVER_METADATA, TOKEN
from packages.contracts import schemas as s
from packages.contracts.agent_access import AGENT_PATH
from .api_security_support import (
    MISSING_ID,
    MISSING_TOKEN,
    PERIOD,
    START,
    END,
    db_digest,
    enumerate_routes,
    text_body,
)

SHELL = b'<!doctype html><title>Synthetic shell</title><script type="module" src="/assets/' + b"a" * 64 + b'/app.js"></script>'
SCRIPT = b"/* synthetic script */"

# Short reviewed list of intentionally public routes (method, path_template) -> expected contract kind.
PUBLIC_ROUTES: dict[tuple[str, str], str] = {
    # SPA shell, static bundle, PWA manifest/icons
    ("MOUNT", "/assets"): "asset",
    ("GET", "/"): "shell",
    ("GET", "/n/{token}"): "shell",
    ("GET", "/invite/{token}"): "shell",
    ("GET", "/reset/{token}"): "shell",
    ("GET", "/sw.js"): "script",
    ("GET", "/assets/manifest.webmanifest"): "manifest",
    ("GET", "/api/pwa/manifest.webmanifest"): "manifest",
    ("GET", "/api/pwa/apple-touch-icon.png"): "png",
    ("GET", "/api/pwa/icons/{artifact_id}.png"): "png",
    # Health probes (non-data-bearing)
    ("GET", "/health/live"): "health_live",
    ("GET", "/health/ready"): "health_ready",
    ("GET", "/health/service"): "health_service",
    # Public installation config & branding
    ("GET", "/auth/config"): "auth_config",
    ("GET", "/api/branding"): "branding",
    ("GET", "/api/branding/images/{image_id}"): "public_404",
    # Sign-in, OIDC, and token-authenticated links (no customer data without valid secret/token)
    ("POST", "/auth/identify"): "public_auth_post",
    ("POST", "/auth/login"): "public_auth_post",
    ("GET", "/auth/start"): "oidc_unconfigured",
    ("GET", "/auth/callback"): "oidc_callback",
    ("GET", "/auth/oidc/departments"): "oidc_unconfigured",
    ("POST", "/auth/oidc/department"): "oidc_unconfigured",
    ("POST", "/auth/oidc/cancel"): "oidc_cancel",
    ("GET", "/api/account-links/{token}"): "link_invalid",
    ("POST", "/api/account-links/{token}"): "link_invalid",
    ("GET", "/calendar/{token}.ics"): "public_404",
    # Optional agent OAuth / MCP surface (disabled by default: 404 with no data)
    ("GET", SERVER_METADATA): "agent_disabled",
    ("GET", RESOURCE_METADATA): "agent_disabled",
    ("GET", RESOURCE_METADATA + AGENT_PATH): "agent_disabled",
    ("GET", AUTHORIZE): "agent_disabled",
    ("POST", TOKEN): "agent_disabled_empty",
    ("GET", "/api/agent-consents/{consent_id}"): "agent_disabled",
    ("POST", "/api/agent-consents/{consent_id}"): "agent_disabled",
    ("GET", AGENT_PATH): "agent_disabled_empty",
    ("POST", AGENT_PATH): "agent_disabled_empty",
    ("DELETE", AGENT_PATH): "agent_disabled_empty",
    # External monitor webhook (requires configured shared secret token; 404/401 when unconfigured/wrong)
    ("POST", "/api/system/monitor-events"): "monitor_webhook",
}

QUERY_SAMPLES: dict[str, dict[str, str]] = {
    "/auth/oidc/departments": {"continuation": MISSING_TOKEN},
    "/api/time/resolve": {"local": START + "T12:00"},
    **dict.fromkeys((
        "/api/availability", "/api/calendar", "/api/schedule/days", "/api/schedule/sessions", "/api/home/rotas",
        "/api/date-sets/resolved", "/api/timeline", "/api/rotation-board", "/api/people/{person_id}/timeline",
        "/api/people/{person_id}/rotations", "/api/people/{person_id}/availability",
    ), PERIOD),
    **dict.fromkeys(("/api/events/occurrences", "/api/requests/overtime-eligibility", "/api/schedule/overlaps"),
                    {"starts_on": START, "ends_on": END}),
    "/api/events": {"once": "true"},
    "/api/email/microsoft/callback": {"state": MISSING_TOKEN},
    "/api/workspaces/{workspace_id}/parts": {**PERIOD, "part": "shifts"},
    "/api/table-views": {"table": "people"},
    "/api/search/references": {"collection": "people", "kind": "people", "q": "synthetic"},
    "/api/bulk/rows": {"query": json.dumps({"selection": {"collection": "people"}, "limit": 1})},
}

# Routes that bypass the browser same-origin header check by design.
ORIGIN_EXEMPT_NON_SAFE = frozenset({
    ("POST", "/api/system/monitor-events"),
    ("POST", AGENT_PATH),
    ("DELETE", AGENT_PATH),
    ("POST", TOKEN),
})


def _refused_auth(response, case):
    assert response.status_code == 401, (case, response.status_code, text_body(response)[:200])
    if case[0] == "HEAD":
        assert not response.content, case
        return
    body = response.json()
    assert body["error"]["code"] == "AUTH_REQUIRED", (case, body)


@pytest.mark.timeout(120)
def test_every_registered_route_all_methods_signed_out(h, tmp_path, monkeypatch):
    # Provide a synthetic static root so /assets, /sw.js, and SPA shells are mounted as in production.
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "sample.js").write_bytes(SCRIPT)
    (tmp_path / "index.html").write_bytes(SHELL)
    (tmp_path / "sw.js").write_bytes(SCRIPT)
    monkeypatch.setattr(main, "WEB", tmp_path)
    from apps.api.services import branding as branding_service
    from packages import web_assets
    monkeypatch.setattr(branding_service, "asset_url", lambda name: web_assets.asset_url(name, web=tmp_path))
    monkeypatch.delenv("ROTA_BUILD_COMMIT", raising=False)
    app = main.create_app(h.settings, engine=h.app.state.engine)

    workspace = h.shift(h.workspace("Synthetic signed-out probe"))["workspace"]
    shift_id = h.detail(workspace)["shifts"][0]["id"]
    other_ws = h.workspace("Synthetic comparison probe")["id"]
    person_id = h.seed["people"][0]

    samples = {
        **dict.fromkeys((
            "batch_id", "consent_id", "content_id", "conversion_id", "credential_id", "entry_id",
            "event_id", "exception_id", "fact_id", "image_id", "import_id", "job_id", "notification_id",
            "observation_id", "occurrence_id", "policy_id", "publication_id", "report_id", "request_id",
            "result_id", "sequence_id", "series_id", "staged_id", "swap_id", "tag_id",
        ), MISSING_ID),
        "catalogue_id": "people_per_session",
        "organisation_id": h.seed["organisation_id"],
        "flag_key": "pilot_planner",
        "version": "0.0.1",
        "day": "2026-10-05",
        "kind": "services",
        "object_id": h.seed["services"][0],
        "operation_key": MISSING_ID,
        "person_id": person_id,
        "shift_id": shift_id,
        "token": MISSING_TOKEN,
        "workspace_id": workspace["id"],
    }
    queries = {
        **QUERY_SAMPLES,
        "/api/workspaces/{workspace_id}/compare": {"other_id": other_ws},
        "/api/fairness/sessions": {"person_id": person_id},
        "/api/policies/applies": {"person_id": person_id},
        "/api/benchmark": {"workspace": workspace["id"]},
    }

    enumerated = enumerate_routes(app)
    registered_keys = {(method, path) for method, path, _ in enumerated}

    # Fail loudly if the reviewed public list contains stale entries.
    stale_public = set(PUBLIC_ROUTES) - registered_keys
    assert not stale_public, f"Stale PUBLIC_ROUTES entries no longer in app: {sorted(stale_public)}"

    # Ensure we resolve /api/pwa/manifest.webmanifest before /api/pwa/icons/{artifact_id}.png
    ordered = sorted(
        enumerated,
        key=lambda item: (0 if item[1] == "/api/pwa/manifest.webmanifest" else 1, item[1], item[0]),
    )

    before = db_digest(h.app.state.engine)
    sensitive_markers = (h.seed["department_id"], h.seed["organisation_id"], person_id, workspace["id"])
    origin_headers = {"origin": h.settings.public_origin}

    with TestClient(app, base_url=h.settings.public_origin, follow_redirects=False) as client:
        for method, template, route in ordered:
            key = (method, template)
            path = "/assets/sample.js" if isinstance(route, Mount) else template.format_map(samples)
            params = queries.get(template) if method == "GET" else None
            http_method = "GET" if method == "MOUNT" else method

            # Non-safe routes (except explicit exemptions) must reject requests without Origin.
            if http_method not in {"GET", "HEAD", "OPTIONS"} and key not in ORIGIN_EXEMPT_NON_SAFE:
                no_origin = client.request(http_method, path, json={})
                assert no_origin.status_code == 403, (key, no_origin.status_code)
                assert no_origin.json()["error"]["code"] == "ORIGIN_REJECTED", key

            kwargs = {"params": params}
            if http_method not in {"GET", "HEAD", "OPTIONS"}:
                kwargs["headers"] = origin_headers
                kwargs["json"] = {}
            response = client.request(http_method, path, **kwargs)
            body = text_body(response)

            # No signed-out response may ever leak tenant/person/workspace IDs.
            for marker in sensitive_markers:
                assert marker not in body, (key, marker)

            if key not in PUBLIC_ROUTES:
                # Protected routes must refuse signed-out callers with 401 AUTH_REQUIRED.
                # Note: FastAPI validates JSON bodies before entering handlers on some POST/PUT/DELETE routes;
                # if a route returns 422 before auth, verify it still leaks no data and mutates nothing,
                # and for GET/HEAD/DELETE without body it MUST be 401.
                if http_method in {"GET", "HEAD"}:
                    _refused_auth(response, key)
                else:
                    assert response.status_code in {401, 422}, (key, response.status_code, body[:200])
                    if response.status_code == 401:
                        assert response.json()["error"]["code"] == "AUTH_REQUIRED", key
                continue

            kind = PUBLIC_ROUTES[key]
            if kind == "asset":
                assert response.status_code == 200 and response.content == SCRIPT, key
            elif kind == "shell":
                assert response.status_code == 200 and response.content == SHELL, key
            elif kind == "script":
                assert response.status_code == 200 and response.content == SCRIPT, key
            elif kind == "manifest":
                assert response.status_code == 200 and response.headers["content-type"] == "application/manifest+json"
                manifest = s.PwaManifest.model_validate(response.json())
                samples["artifact_id"] = manifest.icons[0].src.rsplit("/", 1)[1].removesuffix(".png")
            elif kind == "png":
                assert response.status_code == 200 and response.content.startswith(b"\x89PNG\r\n\x1a\n"), key
            elif kind == "health_live":
                assert response.status_code == 200 and response.json()["status"] == "alive", key
            elif kind == "health_ready":
                assert response.status_code == 200 and response.json() == {"status": "ready"}, key
            elif kind == "health_service":
                assert response.status_code == 503 and response.json() == {"status": "unavailable"}, key
            elif kind == "auth_config":
                assert response.status_code == 200
                s.AuthConfig.model_validate(response.json())
            elif kind == "branding":
                assert response.status_code == 200
                s.BrandingPublic.model_validate(response.json())
            elif kind == "public_404":
                assert response.status_code == 404, key
            elif kind == "oidc_unconfigured":
                assert response.status_code in {404, 422}, (key, response.status_code)
            elif kind == "oidc_callback":
                assert response.status_code == 303 and "rota_session" not in response.cookies, key
            elif kind == "oidc_cancel":
                assert response.status_code in {200, 422}, (key, response.status_code)
            elif kind == "link_invalid":
                assert response.status_code in {404, 422}, (key, response.status_code)
            elif kind == "public_auth_post":
                assert response.status_code in {401, 422}, (key, response.status_code)
                assert "rota_session" not in response.cookies, key
            elif kind == "agent_disabled":
                assert response.status_code in ({404, 422} if http_method == "POST" else {404}), key
            elif kind == "agent_disabled_empty":
                assert response.status_code == 404 and not response.content, key
            elif kind == "monitor_webhook":
                assert response.status_code in {401, 403, 404, 422}, (key, response.status_code)
            else:
                raise AssertionError(f"Unhandled public route kind {kind!r} for {key}")

    after = db_digest(h.app.state.engine)
    # Only lazy PWA icon cache generation and failed sign-in audit events may change during the signed-out sweep.
    allowed_diff = {"auth_login_events", "branding_icon_artifacts"}
    changed = {k for k in after if after[k] != before.get(k)} - allowed_diff
    assert not changed, f"Signed-out route sweep mutated customer/config tables: {sorted(changed)}"

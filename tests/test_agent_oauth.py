"""Agent authorization, live grants, isolation and revocation through the normal account flows."""
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
from ipaddress import ip_network
import json
from threading import Barrier, Event
from urllib.parse import parse_qs, urlsplit

from fastapi import Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError

from apps.api import auth, models as m, oidc, session_activity
from apps.api.auth import build_agent_actor, digest
from apps.api.db import request_database, transaction
from apps.api.errors import Problem
from apps.api.identity_store import IdentityStoreError
from apps.api.services import agent_clients, agent_oauth as oauth, agent_tokens, leavers
from apps.api.settings import Settings
from apps.worker import main as worker
from packages.contracts import schemas as s
from packages.contracts.agent_access import AGENT_PATH, EMPLOYEE_READ

from .clock_support import freeze_clock
from .governance_support import developer, identity
from .test_accounts import PASSWORD, accepted, anonymous, sign_in, token_of, with_users_file


CLIENT_ID = "https://agent.example.test/client"
REDIRECT = "http://127.0.0.1:32180/callback"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


def enable(h, tmp_path, *, department=True):
    config = tmp_path / "agent-clients.json"
    config.write_text(json.dumps([{"client_id": CLIENT_ID, "client_name": "Synthetic agent",
                                   "redirect_uris": ["http://127.0.0.1/callback"]}]), encoding="utf-8")
    h.app.state.settings = replace(h.settings, agent_access_enabled=True, agent_clients_file=str(config))
    h.app.state.agent_clients = agent_clients.registered_clients(config)
    if department:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed["department_id"]).agent_access_enabled = True


def set_agent_access(h, role, enabled, status=200):
    me = h.get(role, "/api/me")
    org, dept = me["organisation"], me["department"]
    return h.command(role, "department.settings", {
        "department_name": dept["name"], "department_revision": dept["revision"],
        "organisation_name": org["name"], "timezone": org["timezone"], "week_start": org["week_start"],
        "agent_access_enabled": enabled, "reason": "Synthetic agent configuration",
    }, dept["id"], org["revision"], status=status)


def authorization(h, **changes):
    return {"response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
            "resource": oauth.resource_url(h.app.state.settings), "code_challenge": CHALLENGE,
            "code_challenge_method": "S256", **changes}


def browser_start(h, client=None, **changes):
    client = client or h.client("staff")
    response = client.get(oauth.AUTHORIZE, params=authorization(h, **changes), follow_redirects=False)
    assert response.status_code == 303, response.text
    return response.headers["location"]


def consent_path(location):
    consent_id = urlsplit(location).fragment.split("/", 1)[1]
    return "/api/agent-consents/" + consent_id


def code_for(h, client=None, **changes):
    client = client or h.client("staff")
    path = consent_path(browser_start(h, client, **changes))
    details = client.get(path)
    assert details.status_code == 200, details.text
    assert details.json()["scopes"] == [EMPLOYEE_READ]
    response = client.post(path, json={"allow": True})
    assert response.status_code == 200, response.text
    redirect = urlsplit(response.json()["redirect_to"])
    assert redirect.hostname == "127.0.0.1" and redirect.port == 32180
    return {key: values[0] for key, values in parse_qs(redirect.query).items()}


def swap_token(h, *, code=None, refresh=None, client=None, **changes):
    data = {"client_id": CLIENT_ID, "resource": oauth.resource_url(h.app.state.settings)}
    if code:
        data.update(grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=VERIFIER)
    else:
        data.update(grant_type="refresh_token", refresh_token=refresh)
    client = client or TestClient(h.app, base_url=h.settings.public_origin)
    return client.post(oauth.TOKEN, data={**data, **changes})


def tokens_for(h, client=None):
    response = swap_token(h, code=code_for(h, client)["code"])
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store" and response.headers["pragma"] == "no-cache"
    return response.json()


def grant_read(request: Request):
    assert not request.state.database.has_session_cookie
    grant = agent_tokens.authenticate_request(request)
    return {"person_id": grant.actor.person_id, "department_id": grant.actor.department_id, "scopes": sorted(grant.scopes)}


def agent(h, access_token=None, *, headers=None, client=None):
    fields = dict(headers or {})
    if access_token is not None:
        fields["Authorization"] = "Bearer " + access_token
    # Exercise bearer middleware at the real path without leaving a probe on the MCP app.
    probe = APIRoute(AGENT_PATH, grant_read, methods=["POST"], include_in_schema=False)
    h.app.routes.insert(0, probe)
    try:
        client = client or TestClient(h.app, base_url=h.settings.public_origin)
        return client.post(AGENT_PATH, headers=fields)
    finally:
        h.app.routes.remove(probe)


def test_discovery_uses_only_public_metadata_and_is_hidden_when_disabled(h, tmp_path):
    client = TestClient(h.app, base_url=h.settings.public_origin)
    for path in (oauth.SERVER_METADATA, oauth.RESOURCE_METADATA, oauth.RESOURCE_METADATA + AGENT_PATH, oauth.AUTHORIZE, AGENT_PATH):
        assert client.get(path).status_code == 404
    consent = "/api/agent-consents/00000000-0000-4000-8000-000000000000"
    assert client.get(consent).status_code == 404
    assert client.post(consent, headers={"Origin": h.settings.public_origin}, json={"allow": True}).status_code == 404
    assert swap_token(h, code="invalid").status_code == 404
    enable(h, tmp_path)
    authorization_server = client.get(oauth.SERVER_METADATA).json()
    assert authorization_server["issuer"] == h.settings.public_origin
    assert authorization_server["code_challenge_methods_supported"] == ["S256"]
    assert authorization_server["token_endpoint_auth_methods_supported"] == ["none"]
    assert authorization_server["client_id_metadata_document_supported"] is True
    assert authorization_server["authorization_response_iss_parameter_supported"] is True
    protected = client.get(oauth.RESOURCE_METADATA + AGENT_PATH).json()
    assert protected == client.get(oauth.RESOURCE_METADATA).json()
    assert protected == {"resource": oauth.resource_url(h.app.state.settings), "authorization_servers": [h.settings.public_origin],
                         "scopes_supported": [EMPLOYEE_READ], "bearer_methods_supported": ["header"]}
    unauthenticated = agent(h)
    assert unauthenticated.status_code == 401
    assert unauthenticated.json()["error"]["code"] == "AUTH_REQUIRED"


def test_authorize_before_sign_in_does_not_fetch_or_store_parameters(h, tmp_path, monkeypatch):
    enable(h, tmp_path)
    h.app.state.agent_clients = {}
    monkeypatch.setattr(oidc, "public_json", lambda *args, **kwargs: pytest.fail("No metadata fetch before sign-in"))
    client = TestClient(h.app, base_url=h.settings.public_origin)
    query = authorization(h, state="synthetic state")
    location = client.get(oauth.AUTHORIZE, params=query, follow_redirects=False).headers["location"]
    parsed = urlsplit(location)
    assert parsed.fragment == "agent-consent" and not parsed.netloc
    held = parse_qs(parsed.query)[oauth.PREAUTH_QUERY][0]
    assert {key: val[0] for key, val in parse_qs(held).items()} == query
    for field, limit in oauth._AUTHORIZE_LIMITS.items():
        response = client.get(oauth.AUTHORIZE, params={**query, field: "x" * (limit + 1)}, follow_redirects=False)
        assert response.status_code == 400 and response.json()["error"] == "invalid_request"
    response = client.get(oauth.AUTHORIZE, params={**query, "state": "contains\x00null"}, follow_redirects=False)
    assert response.status_code == 400 and response.json()["error"] == "invalid_request"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.AgentConsent)) == 0
        assert db.scalar(select(func.count()).select_from(m.AgentClient)) == 0


def test_consent_is_first_session_bound_and_always_has_an_explicit_decision(h, tmp_path):
    enable(h, tmp_path)
    client = h.client("staff")
    identity(h, "other_consent_reader", ["staff"], h.seed["people"][1])
    path = consent_path(browser_start(h, state="synthetic state"))
    assert client.post(path, json={"allow": True}).status_code == 404
    details = client.get(path).json()
    assert details["client_name"] == "Synthetic agent" and details["redirect_loopback"] is True
    assert h.client("other_consent_reader").get(path).status_code == 404
    denied = client.post(path, json={"allow": False}).json()["redirect_to"]
    assert parse_qs(urlsplit(denied).query) == {"error": ["access_denied"], "state": ["synthetic state"],
                                                "iss": [h.settings.public_origin]}
    assert client.post(path, json={"allow": True}).status_code == 404
    assert code_for(h, state="a & b")["state"] == "a & b"
    assert "state" not in code_for(h)


@pytest.mark.parametrize("backend", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_expired_consent_is_pruned_in_bounded_batches(request, backend, tmp_path, monkeypatch):
    h = request.getfixturevalue(backend)
    moment = freeze_clock(monkeypatch)
    enable(h, tmp_path)
    tokens_for(h)
    paths = [consent_path(browser_start(h)) for _ in range(3)]
    older, expired, live = [path.rsplit("/", 1)[1] for path in paths]
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        used = db.scalar(select(m.AgentConsent).where(m.AgentConsent.used_at.is_not(None)))
        used.expires_at = moment - timedelta(seconds=2)
        db.get(m.AgentConsent, older).expires_at = moment - timedelta(seconds=1)
        db.get(m.AgentConsent, expired).expires_at = moment
        used_id = used.id
        audits = db.scalar(select(func.count()).select_from(m.AuditEvent))
    assert worker.prune_security_state(engine, batch=1) >= 1
    with transaction(engine) as db:
        assert db.get(m.AgentConsent, used_id) is None
        assert set(db.scalars(select(m.AgentConsent.id))) == {older, expired, live}
    fresh = consent_path(browser_start(h)).rsplit("/", 1)[1]
    with transaction(engine) as db:
        assert set(db.scalars(select(m.AgentConsent.id))) == {expired, live, fresh}
    monkeypatch.setattr(worker, "_pruned", {})
    assert worker.prune_security_state(engine, batch=1) >= 1
    with transaction(engine) as db:
        assert set(db.scalars(select(m.AgentConsent.id))) == {live, fresh}
        assert db.scalar(select(func.count()).select_from(m.AuditEvent)) == audits


def test_oauth_ignores_extension_parameters_and_defaults_the_offline_only_scope(h, tmp_path):
    enable(h, tmp_path)
    code = code_for(h, scope="offline_access", login_hint="synthetic")["code"]
    minted = swap_token(h, code=code, extension_field="synthetic")
    assert minted.status_code == 200 and minted.json()["scope"] == EMPLOYEE_READ


def test_an_unrecognised_token_cannot_spend_the_clients_refresh_budget(h, tmp_path, monkeypatch):
    freeze_clock(monkeypatch)
    enable(h, tmp_path)
    refresh = tokens_for(h)["refresh_token"]
    h.app.state.settings = replace(h.app.state.settings, rate_agent_token_client_per_minute=2)
    assert swap_token(h, refresh="x" * 43).json()["error"] == "invalid_grant"
    assert swap_token(h, refresh=refresh).status_code == 200


@pytest.mark.parametrize(("change", "error"), [
    ({"code_challenge": ""}, "invalid_request"),
    ({"code_challenge_method": "plain"}, "invalid_request"),
    ({"resource": "https://example.test/wrong"}, "invalid_target"),
    ({"scope": "planner.write"}, "invalid_scope"),
    ({"response_type": "token"}, "unsupported_response_type"),
])
def test_authorize_refuses_invalid_values_before_consent(h, tmp_path, change, error):
    enable(h, tmp_path)
    result = urlsplit(browser_start(h, **change))
    assert result.hostname == "127.0.0.1"
    assert parse_qs(result.query)["error"] == [error]
    assert urlsplit(browser_start(h, redirect_uri="https://example.test/elsewhere")).fragment == "agent-consent?error=invalid"


def test_pkce_resource_code_reuse_and_live_grant(h, tmp_path):
    enable(h, tmp_path)
    code = code_for(h)["code"]
    assert swap_token(h, code=code, code_verifier="a" * 43).json()["error"] == "invalid_grant"
    assert swap_token(h, code=code, resource="https://example.test/wrong").json()["error"] == "invalid_target"
    minted = swap_token(h, code=code).json()
    assert minted["token_type"] == "Bearer" and minted["scope"] == EMPLOYEE_READ
    access = minted["access_token"]
    listed = agent(h, access)
    assert listed.status_code == 200
    assert listed.json() == {"person_id": h.seed["people"][0], "department_id": h.seed["department_id"],
                             "scopes": [EMPLOYEE_READ]}
    with transaction(h.app.state.engine) as db:
        token = db.get(m.AgentToken, digest(access))
        assert token is not None and db.get(m.AgentToken, access) is None
        assert db.get(m.AgentGrant, token.grant_id).last_used_at is not None
    assert swap_token(h, code=code).json()["error"] == "invalid_grant"
    refused = agent(h, access)
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "INVALID_TOKEN"


def test_rotation_reuse_ends_the_grant_and_logs_the_cause(h, tmp_path):
    enable(h, tmp_path)
    first = tokens_for(h)
    second = swap_token(h, refresh=first["refresh_token"]).json()
    assert second["refresh_token"] != first["refresh_token"]
    assert agent(h, second["access_token"]).status_code == 200
    assert swap_token(h, refresh=first["refresh_token"]).json()["error"] == "invalid_grant"
    assert agent(h, second["access_token"]).status_code == 401
    with transaction(h.app.state.engine) as db:
        grant = db.scalar(select(m.AgentGrant))
        events = list(db.scalars(select(m.AuditEvent.action).where(m.AuditEvent.target_id == grant.id)))
        assert sorted(events) == ["agent_grant.create", "agent_grant.refresh", "agent_grant.reuse"]


def test_refresh_rejects_ungranted_scope_without_consuming_the_token(h, tmp_path):
    enable(h, tmp_path)
    refresh = tokens_for(h)["refresh_token"]
    for scope in ("", "offline_access", f"{EMPLOYEE_READ} unavailable"):
        response = swap_token(h, refresh=refresh, scope=scope)
        assert response.status_code == 400 and response.json() == {"error": "invalid_scope"}
    rotated = swap_token(h, refresh=refresh, scope=EMPLOYEE_READ)
    assert rotated.status_code == 200 and rotated.json()["scope"] == EMPLOYEE_READ
    assert swap_token(h, refresh=refresh, scope="unavailable").json() == {"error": "invalid_grant"}
    assert agent(h, rotated.json()["access_token"]).status_code == 401


@pytest.mark.postgres
def test_concurrent_refresh_consumes_once_and_the_loser_revokes(pg, tmp_path):
    enable(pg, tmp_path)
    refresh = tokens_for(pg)["refresh_token"]
    start = Barrier(2)

    def rotate():
        start.wait(timeout=10)
        return swap_token(pg, refresh=refresh)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(rotate), pool.submit(rotate)
        results = [first.result(timeout=20), second.result(timeout=20)]
    assert sorted(result.status_code for result in results) == [200, 400]
    winner = next(result for result in results if result.status_code == 200)
    assert agent(pg, winner.json()["access_token"]).status_code == 401
    with transaction(pg.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.AuditEvent).where(m.AuditEvent.action == "agent_grant.reuse")) == 1


@pytest.mark.postgres
@pytest.mark.parametrize("action,expected_status", [
    ("account.end_sessions", 401), ("account.end_other_sessions", 404), ("password_change", 404),
])
def test_in_progress_approval_cannot_outlast_credential_revocation(pg, tmp_path, monkeypatch, action, expected_status):
    account_identity = pg.seed["identities"]["staff"]
    if action == "password_change":
        pg = with_users_file(pg, tmp_path)
        account_identity = accepted(pg)
        with transaction(pg.app.state.engine, write=True) as db:
            db.get(m.Identity, account_identity).person_id = pg.seed["people"][0]
        browser, status = sign_in(pg, "new.person", PASSWORD)
        assert status == 200
    else:
        browser = pg.client("staff")
    enable(pg, tmp_path)
    path = consent_path(browser_start(pg, browser))
    assert browser.get(path).status_code == 200
    entered, released = Event(), Event()
    limit = oauth._limit

    def pause_before_approval(*args):
        limit(*args)
        entered.set()
        assert released.wait(timeout=10)

    monkeypatch.setattr(oauth, "_limit", pause_before_approval)
    with ThreadPoolExecutor(max_workers=1) as pool:
        approval = pool.submit(browser.post, path, json={"allow": True})
        try:
            assert entered.wait(timeout=10)
            if action == "password_change":
                changed = browser.post("/api/account/password", json={
                    "current_password": PASSWORD, "new_password": "A separate synthetic password 53"})
                assert changed.status_code == 200
            elif action == "account.end_other_sessions":
                pg.command("staff", action, {"reason": "Synthetic session termination"})
            else:
                pg.command("admin", action, {"reason": "Synthetic session termination"}, account_identity)
        finally:
            released.set()
        assert approval.result(timeout=10).status_code == expected_status
    with transaction(pg.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.AgentGrant)) == 0
    if expected_status == 404:
        assert browser.get("/api/me").status_code == 200
        monkeypatch.setattr(oauth, "_limit", limit)
        assert tokens_for(pg, browser)["scope"] == EMPLOYEE_READ


@pytest.mark.postgres
def test_grant_creation_holds_the_credential_lock_through_issuance(pg, tmp_path, monkeypatch):
    enable(pg, tmp_path)
    issue_code = agent_tokens.issue_code

    def check_lock(db, identity, *args, **kwargs):
        with pytest.raises(OperationalError) as busy, transaction(pg.app.state.engine) as other:
            other.scalar(select(m.Identity.id).where(m.Identity.id == identity.id)
                         .with_for_update(key_share=True, nowait=True))
        assert busy.value.orig.sqlstate == "55P03"  # lock_not_available
        return issue_code(db, identity, *args, **kwargs)

    monkeypatch.setattr(agent_tokens, "issue_code", check_lock)
    code = code_for(pg)["code"]
    pg.command("staff", "account.end_other_sessions", {"reason": "End synthetic connections"})
    assert swap_token(pg, code=code).json() == {"error": "invalid_grant"}


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_consent_uses_session_activity_before_it_folds(request, database, tmp_path, monkeypatch):
    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    enable(h, tmp_path)
    browser = h.client("staff")
    path = consent_path(browser_start(h, browser))
    key = digest(browser.cookies["rota_session"])
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        session.expires_at = start + timedelta(minutes=5)
        session_id = session.id

    monkeypatch.setattr(auth, "_fold_session_activity", lambda *args: None)
    clock[0] = start + timedelta(minutes=4)
    assert browser.get(path).status_code == 200
    clock[0] = start + timedelta(minutes=6)
    with transaction(engine) as db:
        assert not auth.session_active(db.get(m.Session, session_id), clock[0])
        assert session_activity.load(db.connection(), session_id) is not None
    assert browser.post(path, json={"allow": True}).status_code == 200


@pytest.mark.parametrize("mutation", ["expired", "resource", "unlinked", "disabled", "inactive", "roles", "off"])
def test_next_use_rechecks_live_grant_identity_and_department(h, tmp_path, mutation):
    enable(h, tmp_path)
    token = tokens_for(h)["access_token"]
    with transaction(h.app.state.engine, write=True) as db:
        grant = db.scalar(select(m.AgentGrant))
        if mutation == "expired":
            db.get(m.AgentToken, digest(token)).expires_at = m.now() - timedelta(seconds=1)
        elif mutation == "resource":
            grant.resource = "https://example.test/other"
        elif mutation == "unlinked":
            db.get(m.Identity, grant.identity_id).person_id = None
        elif mutation == "disabled":
            db.get(m.Identity, grant.identity_id).disabled = True
        elif mutation == "inactive":
            db.get(m.Person, grant.person_id).active = False
        elif mutation == "roles":
            for row in db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == grant.identity_id)):
                row.revoked = True
        else:
            db.get(m.Department, grant.department_id).agent_access_enabled = False
    refused = agent(h, token)
    assert refused.status_code == (403 if mutation in {"off", "roles"} else 401)
    if mutation == "off":
        assert refused.json()["error"]["code"] == "AGENT_ACCESS_OFF"
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed["department_id"]).agent_access_enabled = True
        assert agent(h, token).status_code == 200
    if mutation == "unlinked":
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(m.AgentGrant.revoked_at)) is not None


def test_actor_strips_system_roles_and_explicit_roles_from_other_departments(h, tmp_path):
    enable(h, tmp_path)
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        foreign = m.Department(organisation_id=department.organisation_id, name="Synthetic separate department")
        db.add(foreign)
        db.flush()
        staff = db.get(m.Identity, h.seed["identities"]["staff"])
        for role in ("auditor", "installation_admin"):
            db.add(m.RoleBinding(identity_id=staff.id, department_id=foreign.id, role=role, starts_on=date(2020, 1, 1)))
        db.add(m.RoleBinding(identity_id=staff.id, department_id=department.id, role="operator", starts_on=date(2020, 1, 1)))
        db.flush()
        grant_actor = build_agent_actor(db, staff, department, m.now(), "test")
        assert grant_actor.roles == frozenset({"staff"})


def test_bearer_endpoints_ignore_browser_session_cookies(h, tmp_path, monkeypatch):
    enable(h, tmp_path)
    browser = h.client("staff")
    exchange = oauth._exchange

    def exchange_without_cookie(*args):
        assert not request_database.get().has_session_cookie
        return exchange(*args)

    monkeypatch.setattr(oauth, "_exchange", exchange_without_cookie)
    response = swap_token(h, code=code_for(h, browser)["code"], client=browser)
    assert response.status_code == 200, response.text
    assert agent(h, response.json()["access_token"], client=browser).status_code == 200
    assert agent(h, client=browser).json()["error"]["code"] == "AUTH_REQUIRED"


@pytest.mark.parametrize("role", [*s.SYSTEM_ROLES, s.INSTALLATION_ADMIN_ROLE])
def test_accounts_with_only_a_system_role_cannot_consent(h, tmp_path, role):
    enable(h, tmp_path)
    identity(h, "system_viewer", [role], h.seed["people"][1])
    location = browser_start(h, h.client("system_viewer"))
    assert location == "/#agent-consent?error=account"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.AgentConsent)) == 0


def test_origin_exemption_is_exact_and_rejects_foreign_and_null_values(h, tmp_path):
    enable(h, tmp_path)
    token = tokens_for(h)["access_token"]
    assert agent(h, token).status_code == 200
    for origin in ("null", "https://example.test"):
        assert agent(h, token, headers={"Origin": origin}).json()["error"]["code"] == "ORIGIN_REJECTED"
        client = TestClient(h.app, base_url=h.settings.public_origin)
        refused = client.post(oauth.TOKEN, data={}, headers={"Origin": origin})
        assert refused.status_code == 403 and refused.json()["error"]["code"] == "ORIGIN_REJECTED"
    assert client.post(oauth.TOKEN + "/", data={}, follow_redirects=False).status_code == 403
    assert client.post("/api/commands", json={}).status_code == 403


def test_token_rejects_an_oversize_request_before_exchange(h, tmp_path, monkeypatch):
    enable(h, tmp_path)
    monkeypatch.setattr(oauth, "_exchange", lambda *args: pytest.fail("Oversize request reached exchange"))
    client = TestClient(h.app, base_url=h.settings.public_origin)
    response = client.post(oauth.TOKEN, headers={"Content-Type": "application/x-www-form-urlencoded"},
                           content=b"client_id=" + b"x" * oauth._REQUEST_BYTES)
    assert response.status_code == 400 and response.json() == {"error": "invalid_request"}


@pytest.mark.parametrize("role", s.ROLE_NAMES)
def test_grant_reads_show_department_or_person_scope_and_admin_revoke(h, tmp_path, role):
    enable(h, tmp_path)
    access = tokens_for(h)["access_token"]
    person, other, _ = h.seed["people"]
    other_identity = identity(h, "other_grant_holder", ["staff"], other)
    with transaction(h.app.state.engine, write=True) as db:
        original = db.scalar(select(m.AgentGrant))
        foreign = m.Department(organisation_id=original.organisation_id, name="Synthetic separate department")
        db.add(foreign)
        db.flush()
        common = {"organisation_id": original.organisation_id, "client_id": original.client_id,
                  "resource": original.resource, "scopes": original.scopes, "last_refresh_at": m.now()}
        peer = m.AgentGrant(**common, department_id=original.department_id, identity_id=other_identity, person_id=other)
        foreign_grant = m.AgentGrant(**common, department_id=foreign.id,
                                     identity_id=original.identity_id, person_id=person)
        db.add_all((peer, foreign_grant))
        db.flush()
        peer_id = peer.id
    if role not in h.seed["identities"]:
        identity(h, role, [role], other)
    reader = h.client(role)
    dept = reader.get("/api/agent-grants")
    own = reader.get(f"/api/people/{person}/agent-grants")
    assert dept.status_code == (200 if role == "admin" else 403)
    assert own.status_code == (200 if role in {"admin", "staff"} else 403)
    if role in {"admin", "staff"}:
        grant, = own.json()["grants"]
        assert grant["person_id"] == person and grant["client_host"] == "agent.example.test"
        assert "client_id" not in grant and grant["can_revoke"]
    if role == "admin":
        assert {row["id"] for row in dept.json()["grants"]} == {grant["id"], peer_id}
        h.command("admin", "agent_grant.revoke", {"reason": "Synthetic operator revocation"}, grant["id"], grant["revision"])
        assert agent(h, access).status_code == 401
        assert h.get("admin", f"/api/people/{person}/agent-grants")["grants"] == []
        assert [row["id"] for row in h.get("admin", "/api/agent-grants")["grants"]] == [peer_id]


def test_staff_can_revoke_only_their_own_grant(h, tmp_path):
    enable(h, tmp_path)
    holder, peer, _ = h.seed["people"]
    identity(h, "separate_grant_holder", ["staff"], peer)
    own_access = tokens_for(h)["access_token"]
    peer_access = tokens_for(h, h.client("separate_grant_holder"))["access_token"]
    own, = h.get("staff", f"/api/people/{holder}/agent-grants")["grants"]
    other, = h.get("admin", f"/api/people/{peer}/agent-grants")["grants"]
    reason = {"reason": "Synthetic self revocation"}
    h.command("staff", "agent_grant.revoke", reason, other["id"], other["revision"], status=403)
    h.command("staff", "agent_grant.revoke", reason, own["id"], own["revision"])
    assert agent(h, own_access).status_code == 401
    assert agent(h, peer_access).status_code == 200


@pytest.mark.parametrize("operation", ["authorize", "token", "metadata"])
@pytest.mark.parametrize("subject", ["peer", "deployment"])
def test_open_endpoints_enforce_both_shared_limits(h, tmp_path, monkeypatch, operation, subject):
    freeze_clock(monkeypatch)
    enable(h, tmp_path)
    field = f"rate_agent_{operation}_{subject}_per_minute"
    h.app.state.settings = replace(h.app.state.settings, **{field: 1})
    if operation == "authorize":
        client = TestClient(h.app, base_url=h.settings.public_origin)
        first = client.get(oauth.AUTHORIZE, params=authorization(h), follow_redirects=False)
        second = client.get(oauth.AUTHORIZE, params=authorization(h), follow_redirects=False)
        assert (first.status_code, second.status_code) == (303, 429)
    elif operation == "token":
        first = swap_token(h, code="invalid")
        second = swap_token(h, code="invalid")
        assert (first.status_code, second.status_code) == (400, 429)
        assert int(second.headers["retry-after"]) > 0
    else:
        h.app.state.agent_clients = {}
        monkeypatch.setattr(oidc, "public_json", lambda *args, **kwargs: ({
            "client_id": CLIENT_ID, "client_name": "Synthetic metadata", "redirect_uris": [REDIRECT],
        }, ""))
        assert agent_clients.resolve_client(h.app, CLIENT_ID, "synthetic-peer").id == CLIENT_ID
        with pytest.raises(Problem) as refused:
            agent_clients.resolve_client(h.app, CLIENT_ID, "synthetic-peer")
        assert refused.value.status == 429 and refused.value.code == "RATE_LIMITED"


@pytest.mark.parametrize("action", ["account.end_sessions", "account.end_other_sessions", "password_change", "password_reset"])
def test_ending_sessions_in_each_existing_flow_revokes_agent_grants(h, tmp_path, monkeypatch, action):
    freeze_clock(monkeypatch)
    enable(h, tmp_path)
    account_identity = h.seed["identities"]["staff"]
    browser = h.client("staff")
    if action.startswith("password_"):
        # The real managed account path accepts a one-time link before enabling its session.
        h = with_users_file(h, tmp_path)
        h.clients.clear()
        enable(h, tmp_path)
        account_identity = accepted(h)
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Identity, account_identity).person_id = h.seed["people"][0]
        browser, status = sign_in(h, "new.person", PASSWORD)
        assert status == 200
    token = tokens_for(h, browser)["access_token"]
    if action == "account.end_sessions":
        with transaction(h.app.state.engine, write=True) as db:
            expired = m.Session(identity_id=account_identity, department_id=h.seed["department_id"],
                                token_hash=digest(m.uid()), csrf_hash=digest(m.uid()),
                                expires_at=m.now() - timedelta(minutes=1))
            db.add(expired)
            db.flush()
            expired_id = expired.id
        result = h.command("admin", action, {"reason": "Synthetic end sessions"}, account_identity)
        assert result["ended"] == 1
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Session, expired_id).revoked
            assert db.scalar(select(func.count()).select_from(m.AuditEvent).where(
                m.AuditEvent.action == "auth.session_revoke", m.AuditEvent.target_id == expired_id)) == 0
    elif action == "account.end_other_sessions":
        h.command("staff", action, {"reason": "Synthetic end other sessions"})
    elif action == "password_change":
        assert browser.post("/api/account/password", json={
            "current_password": PASSWORD, "new_password": "A separate synthetic password 53"}).status_code == 200
    else:
        link = h.command("admin", "account.reset_link", {"reason": "Synthetic reset"}, account_identity)
        assert anonymous(h).post(f"/api/account-links/{token_of(link)}", json={
            "password": "A separate synthetic password 53"}).status_code == 200
    assert agent(h, token).status_code == 401
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.AuditEvent).where(m.AuditEvent.action == "agent_grant.revoke")) == 1


@pytest.mark.parametrize("backend", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_leaver_revokes_and_audits_grants_in_the_anonymisation_transaction(request, backend, tmp_path, monkeypatch):
    moment = freeze_clock(monkeypatch)
    h = with_users_file(request.getfixturevalue(backend), tmp_path)
    enable(h, tmp_path)
    identity_id = accepted(h)
    person_id = h.seed["people"][0]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, identity_id).person_id = person_id
    browser, status = sign_in(h, "new.person", PASSWORD)
    assert status == 200
    leaver_token = tokens_for(h, browser)["access_token"]
    identity(h, "other_agent_staff", ["staff"], h.seed["people"][1])
    other_token = tokens_for(h, h.client("other_agent_staff"))["access_token"]
    person = next(row for row in h.get("admin", "/api/catalogues")["people"] if row["id"] == person_id)
    person = h.configure("people", {"display_name": person["display_name"], "active": False},
                         person_id, person["revision"])["record"]
    command = ("admin", "person.anonymise", {"reason": "Remove synthetic leaver details"}, person_id, person["revision"])
    grant_id = next(row["id"] for row in h.get("admin", "/api/agent-grants")["grants"] if row["person_id"] == person_id)
    revocations = select(m.AuditEvent).where(m.AuditEvent.action == "agent_grant.revoke",
                                             m.AuditEvent.target_id == grant_id)

    def fail_remove(self, username):
        raise IdentityStoreError("Synthetic account removal failure")

    with monkeypatch.context() as patch:
        patch.setattr(type(leavers.store_for(h.settings)), "remove", fail_remove)
        h.command(*command, status=503)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.AgentGrant, grant_id).revoked_at is None
        assert db.scalar(revocations) is None
    result = h.command(*command)
    assert result["scrubbed"]["agent_grants"] == 1
    assert grant_id not in {row["id"] for row in h.get("admin", "/api/agent-grants")["grants"]}
    assert agent(h, leaver_token).status_code == 401 and agent(h, other_token).status_code == 200
    with transaction(h.app.state.engine) as db:
        assert db.get(m.AgentGrant, grant_id).revoked_at.replace(tzinfo=moment.tzinfo) == moment
        event = db.scalars(revocations).one()
        assert event.actor_id == h.seed["identities"]["admin"] and event.department_id == h.seed["department_id"]


def test_temporary_identity_disable_blocks_agent_tokens_until_undone(h, tmp_path):
    enable(h, tmp_path)
    issued = tokens_for(h)
    identity_id = h.seed["identities"]["staff"]
    revision = next(row["revision"] for row in h.get("admin", "/api/access")["identities"] if row["id"] == identity_id)
    disabled = h.command("admin", "identity.disable", {"reason": "Suspend synthetic access"},
                         identity_id, revision)["record"]
    assert h.client("staff").get("/api/me").status_code == 401
    assert agent(h, issued["access_token"]).status_code == 401
    assert swap_token(h, refresh=issued["refresh_token"]).json() == {"error": "invalid_grant"}
    h.command("admin", "identity.enable", {"reason": "Undo"}, identity_id, disabled["revision"])
    assert h.client("staff").get("/api/me").status_code == 200
    assert agent(h, issued["access_token"]).status_code == 200
    assert swap_token(h, refresh=issued["refresh_token"]).status_code == 200


def test_only_system_role_can_enable_and_deployment_session_limits_keep_inheritance(h, tmp_path):
    enable(h, tmp_path)
    operator = developer(h)
    set_agent_access(h, "admin", False)
    set_agent_access(h, "admin", True, 403)
    set_agent_access(h, operator, True)
    dept = h.get("admin", "/api/me")["department"]
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Department, dept["id"])
        browser_limits = {"idle_minutes": row.session_idle_minutes, "max_hours": row.session_max_hours,
                          "idle_unlimited": row.session_idle_unlimited, "max_unlimited": row.session_max_unlimited}
        policy = session_activity.current_policy(db, row.id)
        inputs = db.get(m.Organisation, row.organisation_id).input_revision
    result = h.command("admin", "department.sessions", {**browser_limits,
                       "agent_idle_days": 21, "agent_max_days": 95}, dept["id"], dept["revision"])
    assert (result["sessions"]["agent_idle_days"], result["sessions"]["agent_max_days"]) == (21, 95)
    with transaction(h.app.state.engine) as db:
        assert session_activity.current_policy(db, dept["id"]) == policy
        row = db.get(m.Department, dept["id"])
        assert db.get(m.Organisation, row.organisation_id).input_revision == inputs
        assert db.scalar(select(m.DefinitionHistory.id).where(
            m.DefinitionHistory.kind == "department_agent_sessions", m.DefinitionHistory.object_id == dept["id"]))
    kept = h.command("admin", "department.sessions", browser_limits,
                     dept["id"], result["department"]["revision"])
    assert kept["sessions"]["agent_idle_days"] == 21
    h.command("admin", "department.sessions", {**browser_limits, "agent_idle_days": 100},
              dept["id"], kept["department"]["revision"], status=422)


@pytest.mark.parametrize("variable,value", [
    ("ROTA_AGENT_IDLE_DAYS", "0"), ("ROTA_AGENT_MAX_DAYS", str(s.AGENT_GRANT_LIMITS["max"] + 1)),
])
def test_invalid_agent_settings_name_the_environment_variable(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    with pytest.raises(RuntimeError, match=f"^{variable}:"):
        Settings.from_env().check()


def test_department_defaults_off_and_undo_blocks_agent_tokens(h, tmp_path):
    enable(h, tmp_path, department=False)
    assert urlsplit(browser_start(h)).fragment == "agent-consent?error=off"
    operator = developer(h)
    changed = set_agent_access(h, operator, True)
    assert changed["previous"]["agent_access_enabled"] is False
    issued = tokens_for(h)
    assert agent(h, issued["access_token"]).status_code == 200
    identity(h, "pending_agent_staff", ["staff"], h.seed["people"][1])
    code = code_for(h, h.client("pending_agent_staff"))["code"]

    dept, org = changed["department"], changed["organisation"]
    undone = h.command(operator, "department.settings", {**changed["previous"], "reason": "Undo"},
                       dept["id"], org["revision"])
    assert undone["department"]["agent_access_enabled"] is False
    assert urlsplit(browser_start(h)).fragment == "agent-consent?error=off"
    for exchange in (swap_token(h, code=code), swap_token(h, refresh=issued["refresh_token"])):
        assert exchange.status_code == 400
        assert exchange.json() == {"error": "invalid_grant"}
    denied = agent(h, issued["access_token"])
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "AGENT_ACCESS_OFF"
    with transaction(h.app.state.engine) as db:
        reasons = db.scalars(select(m.AuditEvent.reason).where(
            m.AuditEvent.department_id == dept["id"], m.AuditEvent.action == "department.settings",
            m.AuditEvent.actor_id == h.seed["identities"][operator],
        ).order_by(m.AuditEvent.seq)).all()
    assert reasons == ["Synthetic agent configuration", "Undo"]


def test_existing_grants_stay_manageable_while_agent_access_is_disabled_in_deployment(h, tmp_path):
    enable(h, tmp_path)
    tokens_for(h)
    listed = h.get("admin", "/api/agent-grants")
    assert listed["enabled"] is True
    h.app.state.settings = replace(h.app.state.settings, agent_access_enabled=False)
    assert h.get("admin", "/api/agent-grants") == {**listed, "enabled": False}
    grant, = listed["grants"]
    h.command("admin", "agent_grant.revoke", {"reason": "End synthetic connection"}, grant["id"], grant["revision"])
    assert h.get("admin", "/api/agent-grants") == {"enabled": False, "grants": []}


@pytest.mark.parametrize("interruption", ["session", "department"])
def test_authorize_recheck_after_client_resolution_uses_browser_redirect(h, tmp_path, monkeypatch, interruption):
    enable(h, tmp_path)
    browser = h.client("staff")
    resolve = agent_clients.resolve_client

    def resolve_with_change(*args):
        with transaction(h.app.state.engine, write=True) as db:
            if interruption == "session":
                token_hash = digest(browser.cookies["rota_session"])
                session = db.scalar(select(m.Session).where(m.Session.token_hash == token_hash))
                auth.revoke_session(session)
            else:
                db.get(m.Department, h.seed["department_id"]).agent_access_enabled = False
        return resolve(*args)

    monkeypatch.setattr(agent_clients, "resolve_client", resolve_with_change)
    location = urlsplit(browser_start(h, browser))
    if interruption == "session":
        assert location.fragment == "agent-consent" and oauth.PREAUTH_QUERY in parse_qs(location.query)
    else:
        assert location.fragment == "agent-consent?error=off"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.AgentConsent)) == 0


@pytest.mark.parametrize("backend", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
@pytest.mark.parametrize("idle,maximum", [(0, None), (None, s.AGENT_GRANT_LIMITS["max"] + 1), (31, 30)])
def test_database_refuses_invalid_department_grant_lifetimes(request, backend, idle, maximum):
    harness = request.getfixturevalue(backend)
    with pytest.raises(IntegrityError, match="ck_departments_agent"), transaction(harness.app.state.engine, write=True) as db:
        department = db.get(m.Department, harness.seed["department_id"])
        department.agent_idle_days, department.agent_max_days = idle, maximum
        db.flush()


def test_client_metadata_checks_exact_id_and_caches_only_valid_documents(h, tmp_path, monkeypatch):
    enable(h, tmp_path)
    h.app.state.agent_clients = {}
    attempts = []
    value = {"client_id": CLIENT_ID, "client_name": "Synthetic remote agent", "redirect_uris": [REDIRECT]}

    def fetch(method, url, **options):
        attempts.append(url)
        return value, "public, max-age=3600"

    monkeypatch.setattr(oidc, "public_json", fetch)
    for bad in ({"client_id": CLIENT_ID + "-other"}, {"client_secret": None}, {"token_endpoint_auth_method": "client_secret_basic"}):
        with monkeypatch.context() as patch:
            patch.setattr(oidc, "public_json", lambda *args, **kwargs: ({**value, **bad}, "max-age=86400"))
            assert urlsplit(browser_start(h)).fragment == "agent-consent?error=invalid"
        with transaction(h.app.state.engine) as db:
            assert db.get(m.AgentClient, CLIENT_ID) is None
    assert consent_path(browser_start(h))
    assert consent_path(browser_start(h))
    assert attempts == [CLIENT_ID]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.AgentClient, CLIENT_ID).expires_at = m.now() - timedelta(seconds=1)
    assert consent_path(browser_start(h))
    assert attempts == [CLIENT_ID, CLIENT_ID]


@pytest.mark.parametrize(("cache_control", "seconds"), [
    ("max-age=30", 300), ('max-age="900"', 900), ("max-age=172800", 86400),
    ("max-age=unknown", 3600), ("no-store, max-age=3600", None), ("no-cache", None),
])
def test_client_cache_lifetime_uses_bounded_metadata_directives(cache_control, seconds):
    moment = m.now()
    assert agent_clients._metadata_expiry(cache_control, moment) == (
        None if seconds is None else moment + timedelta(seconds=seconds))


@pytest.mark.parametrize("client_id", [
    "http://agent.example.test/client", "https://agent.example.test/", "https://agent.example.test/a/../client",
    "https://agent.example.test/a/%2e%2e/client", "https://agent.example.test/client#id", "https://user@agent.example.test/client",
])
def test_invalid_client_id_never_reaches_metadata_fetch(h, tmp_path, monkeypatch, client_id):
    enable(h, tmp_path)
    monkeypatch.setattr(oidc, "public_json", lambda *args, **kwargs: pytest.fail("Unexpected metadata fetch"))
    assert urlsplit(browser_start(h, client_id=client_id)).fragment == "agent-consent?error=invalid"


def test_redirect_matching_only_relaxes_loopback_port():
    assert agent_clients.redirect_matches("http://127.0.0.1:8123/callback?fixed=1", ["http://127.0.0.1/callback?fixed=1"])
    assert agent_clients.redirect_matches("http://[::1]:8123/callback", ["http://[::1]/callback"])
    assert not agent_clients.redirect_matches("http://localhost:8123/callback", ["http://127.0.0.1/callback"])
    assert not agent_clients.redirect_matches("http://127.0.0.1:8123/callback?fixed=0", ["http://127.0.0.1/callback?fixed=1"])
    assert not agent_clients.redirect_matches("https://agent.example.test:8123/callback", ["https://agent.example.test/callback"])


@pytest.mark.parametrize("address", ["::ffff:127.0.0.1", "64:ff9b::7f00:1", "64:ff9b:1::1",
                                    "2002:7f00:1::1", str(ip_network("192.0.0.9/32").network_address)])
def test_public_json_rejects_special_use_addresses_before_http(monkeypatch, address):
    from .test_signin_oidc_security import dns_addresses
    dns_addresses(monkeypatch, [address])
    monkeypatch.setattr(oidc.httpx, "Client", lambda **_: pytest.fail("An unsafe address reached HTTP"))
    with pytest.raises(Problem, match="public network addresses"):
        oidc.public_json("get", CLIENT_ID, max_bytes=agent_clients.MAX_METADATA_BYTES)


@pytest.mark.parametrize(("status", "mime", "body"), [
    (302, "application/json", b"{}"),
    (200, "text/plain", b"{}"),
    (200, "application/json", b" " * 5000 + b"{}"),
])
def test_public_json_rejects_redirects_wrong_mime_and_oversize(monkeypatch, status, mime, body):
    from .test_signin_oidc_security import dns_addresses
    dns_addresses(monkeypatch, ["93.184.216.34"])
    client = httpx.Client
    requests = []

    def wire(request):
        requests.append(request)
        return httpx.Response(status, content=body, headers={"location": "/other", "content-type": mime})

    monkeypatch.setattr(oidc.httpx, "Client", lambda **options: client(transport=httpx.MockTransport(wire), **options))
    with pytest.raises((Problem, httpx.HTTPStatusError)):
        oidc.public_json("get", CLIENT_ID, max_bytes=agent_clients.MAX_METADATA_BYTES)
    assert len(requests) == 1 and requests[0].headers["host"] == "agent.example.test"


def test_current_grant_scopes_are_returned_for_tool_authorization(h, tmp_path):
    enable(h, tmp_path)
    access = tokens_for(h)["access_token"]
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.AgentGrant)).scopes = []
    current = agent(h, access)
    assert current.status_code == 200 and current.json()["scopes"] == []


def test_department_switch_hides_consent_before_fetching_client_metadata(h, tmp_path, monkeypatch):
    enable(h, tmp_path)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).agent_access_enabled = False
    h.app.state.agent_clients = {}
    monkeypatch.setattr(oidc, "public_json", lambda *args, **kwargs: pytest.fail("Unexpected metadata fetch"))
    assert urlsplit(browser_start(h)).fragment == "agent-consent?error=off"

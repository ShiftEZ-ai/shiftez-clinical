"""Managed accounts: invitation, acceptance, one-time links, password change and reset, sessions, session limits."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from threading import Event
import uuid
from datetime import date, datetime, timedelta
from argon2 import PasswordHasher, Type
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, update
from .clock_support import freeze_clock
from .conftest import LISTED_PASSWORD, TEST_PASSWORD
from apps.api import models as m
from apps.api.auth import keep_alive, digest, login_keys, SESSION_COOKIE_MAX_AGE_SECONDS
from apps.api.db import transaction
from apps.api.identity_store import HASHER, hash_password
from apps.api.main import create_app
from apps.api.settings import Settings
from packages.contracts import schemas as s
from packages.domain.time import aware

PASSWORD = "correct horse battery 12"


@pytest.fixture
def acc(h, tmp_path):
    """The standard harness with a sign-in users file the API manages."""
    return with_users_file(h, tmp_path)


@pytest.fixture
def maintenance_connections(monkeypatch):
    """Observe real connections owned by the standalone command runner, and clean up on test failure."""
    from apps.api import db
    make_engine = db.make_engine
    engines, opened, closed = [], [], []

    def tracked_engine(*args, **kwargs):
        engine = make_engine(*args, **kwargs)
        engines.append(engine)
        event.listen(engine, "connect", lambda connection, _: opened.append(connection))
        event.listen(engine, "close", lambda connection, _: closed.append(connection))
        return engine

    monkeypatch.setattr(db, "make_engine", tracked_engine)
    try:
        yield opened, closed
    finally:
        for engine in engines:
            engine.dispose()


def with_users_file(h, tmp_path):
    users = tmp_path / "users.yml"
    users.write_text(json.dumps({"users": {}}), encoding="utf-8")
    h.app.state.engine.dispose()
    h.settings = Settings(environment="test", database_url=h.settings.database_url, identity_users_file=str(users))
    h.app = create_app(h.settings)
    h.users = users
    return h


def anonymous(h):
    client = TestClient(h.app, base_url=h.settings.public_origin)
    client.headers["origin"] = h.settings.public_origin
    return client


def invite(h, username="new.person", roles=("staff",), status=200):
    return h.command("admin", "account.invite", {"display_name": "New Person (test)", "email": f"{username}@example.test",
                                                 "username": username, "roles": list(roles), "reason": "Synthetic account invitation"}, status=status)


def test_admin_can_set_and_clear_test_account_status(acc):
    invited = invite(acc)["record"]
    target, revision = invited["id"], invited["revision"]
    reason = "Classify synthetic account"
    kind = "account.test_classification"
    assert invited["display_name"].endswith("(test)") and invited["is_test"] is False

    def change(role, value, version, status=200):
        return acc.command(role, kind, {"is_test": value, "reason": reason},
                           target, version, status=status)

    assert change("coordinator", True, revision, 403)["error"]["code"] == "FORBIDDEN"
    change("admin", "true", revision, 422)
    marked = change("admin", True, revision)["record"]
    assert marked["is_test"] is True
    with transaction(acc.app.state.engine) as db:
        assert db.scalar(select(m.TestClassification.id).where(m.TestClassification.identity_id == target)) is not None
    assert change("admin", False, revision, 409)["error"]["code"] == "STALE_REVISION"
    cleared = change("admin", False, marked["revision"])["record"]
    visible = next(row for row in acc.get("admin", "/api/access")["identities"] if row["id"] == target)
    assert visible["is_test"] is cleared["is_test"] is False

    with transaction(acc.app.state.engine) as db:
        assert db.scalar(select(m.TestClassification.id).where(m.TestClassification.identity_id == target)) is None
        audit = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == kind,
            m.AuditEvent.target_id == target).order_by(m.AuditEvent.seq)))
        assert [(row.detail["previous_is_test"], row.detail["is_test"]) for row in audit] == [
            (False, True), (True, False)]
        assert all(row.actor_id == acc.seed["identities"]["admin"] and row.reason == reason for row in audit)


def token_of(result):
    return result["one_time_link"].rsplit("/", 1)[1]


def sign_in(h, username, password):
    client = anonymous(h)
    response = client.post("/auth/login", json={"username": username, "password": password})
    if response.status_code == 200:
        client.headers["x-csrf-token"] = client.cookies["rota_csrf"]
    return client, response.status_code


def users_file(h):
    return json.loads(h.users.read_text(encoding="utf-8"))["users"]


def send(h, role, kind, payload, target=None, revision=None):
    """The raw command reply, so a race assertion can name the write, its status and its error code."""
    return h.client(role).post("/api/commands", headers={"idempotency-key": str(uuid.uuid4())},
                               json={"kind": kind, "payload": payload, "target_id": target, "expected_revision": revision})


def outcome(write, order, response):
    error = response.json().get("error") or {}
    return f"{write} ({order} write) got HTTP {response.status_code} {error.get('code')}: {error.get('message')}"


def race_account_writes(monkeypatch, first, second):
    """Start the competing write only after the first has taken the shared account lock."""
    from apps.api.services import accounts

    locked, competing = Event(), Event()
    lock = accounts.lock_link_account

    def coordinate(db, identity_id):
        if locked.is_set():
            competing.set()
            return lock(db, identity_id)
        account = lock(db, identity_id)
        locked.set()
        assert competing.wait(10)
        return account

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(accounts, "lock_link_account", coordinate)
        earlier = pool.submit(first)
        assert locked.wait(10)
        later = pool.submit(second)
    return earlier, later


def race_link_acceptance(monkeypatch, *, acceptance_first, accept, write):
    if acceptance_first:
        return race_account_writes(monkeypatch, accept, write)
    earlier, later = race_account_writes(monkeypatch, write, accept)
    return later, earlier


def test_invite_links_a_unique_shared_person_only_when_sharing_is_enabled(acc):
    from .test_people_picker import other_department_people

    with transaction(acc.app.state.engine, write=True) as db:
        org_id = acc.seed['organisation_id']
        _, shared, ambiguous, _ = other_department_people(
            db, org_id, 'Synthetic Shared Profile', 'Synthetic Same Profile', 'Synthetic  Same Profile')
        foreign = m.Organisation(name='Synthetic other organisation')
        db.add(foreign)
        db.flush()
        _, unrelated = other_department_people(db, foreign.id, 'Synthetic Foreign Profile')

    def invite_person(person_id, status, username='shared.profile'):
        return acc.command('admin', 'account.invite', {
            'display_name': 'Synthetic Invite', 'email': f'{username}@example.test', 'username': username,
            'person_id': person_id, 'roles': ['staff'], 'reason': 'Synthetic invitation'}, status=status)

    assert invite_person(shared, 404)['error']['code'] == 'NOT_FOUND'
    with transaction(acc.app.state.engine, write=True) as db:
        db.get(m.Organisation, org_id).share_people_between_departments = True
    assert invite_person(ambiguous, 404)['error']['code'] == 'NOT_FOUND'
    assert invite_person(unrelated, 404)['error']['code'] == 'NOT_FOUND'
    assert invite_person(shared, 200)['record']['person_id'] == shared
    assert acc.get('admin', f'/api/people/{shared}/card')['person']['id'] == shared
    before = linked_account_state(acc)
    assert invite_person(shared, 409, 'second.profile')['error']['code'] == 'PERSON_LINKED'
    assert linked_account_state(acc) == before


def linked_account_state(h):
    with transaction(h.app.state.engine) as db:
        counts = tuple(db.scalar(select(func.count()).select_from(model)) for model in
                       (m.Identity, m.RoleBinding, m.Account, m.AccountLink))
    return counts, users_file(h)


def test_invite_cannot_duplicate_another_departments_working_sign_in(acc):
    from .governance_support import identity
    from .test_people_picker import other_department_people

    with transaction(acc.app.state.engine, write=True) as db:
        org_id = acc.seed['organisation_id']
        other, shared = other_department_people(db, org_id, 'Synthetic Linked Profile')
        db.get(m.Organisation, org_id).share_people_between_departments = True
    identity(acc, 'existing.staff', ['staff'], person=shared, department=other)
    assert acc.get('admin', '/api/people-picker?q=Linked')['people'] == [
        {'id': shared, 'name': 'Synthetic Linked Profile', 'ambiguous': False}]
    before = linked_account_state(acc)
    refused = acc.command('admin', 'account.invite', {
        'display_name': 'Synthetic Invite', 'email': 'duplicate@example.test', 'username': 'duplicate.profile',
        'person_id': shared, 'roles': ['staff'], 'reason': 'Synthetic invitation'}, status=409)
    assert refused['error']['code'] == 'PERSON_LINKED'
    assert 'already linked to another sign-in' in refused['error']['message']
    assert linked_account_state(acc) == before
    acc.get('admin', f'/api/people/{shared}/card', status=404)


def test_invite_accept_and_sign_in(acc, monkeypatch):
    result = invite(acc)
    link = result["one_time_link"]
    assert link.startswith(acc.settings.public_origin + "/invite/") and len(token_of(result)) >= 43
    token = token_of(result)
    # The token exists only in the response: never in the receipt, the audit log or the link record.
    with transaction(acc.app.state.engine) as db:
        stored = json.dumps([r.result for r in db.scalars(select(m.CommandReceipt))]) + \
            json.dumps([e.detail for e in db.scalars(select(m.AuditEvent))])
        assert token not in stored
        assert db.scalar(select(m.AccountLink)).token_hash == digest(token)
    assert users_file(acc)["new.person"]["disabled"] is True
    access = acc.get("admin", "/api/access")
    identity = result["record"]["id"]
    assert access["accounts"][identity]["invite_open"] and access["accounts"][identity]["accepted_at"] is None
    assert access["accounts_enabled"] is True
    assert {b["role"] for b in access["bindings"] if b["identity_id"] == identity} == {"staff"}
    invite_audit = next(e for e in acc.get("auditor", "/api/audit")["events"] if e["action"] == "account.invite")
    assert invite_audit["detail"]["roles"] == ["staff"]
    assert invite_audit["reason"] == "Synthetic account invitation"
    assert "Staff" in invite_audit["summary"]
    moment = freeze_clock(monkeypatch)
    monkeypatch.setattr('apps.api.auth.now', lambda: moment)
    assert sign_in(acc, "new.person", PASSWORD)[1] == 401  # not accepted yet

    public = anonymous(acc)
    info = public.get(f"/api/account-links/{token}").json()
    assert info == {"purpose": "invite", "display_name": "New Person (test)", "username": "new.person", "expires_at": info["expires_at"]}
    assert public.post(f"/api/account-links/{token}", json={"password": "short"}).status_code == 422
    weak = public.post(f"/api/account-links/{token}", json={"password": "new.person@example.test"})
    assert weak.status_code == 422 and weak.json()["error"]["code"] == "PASSWORD_WEAK"
    no_origin = TestClient(acc.app, base_url=acc.settings.public_origin)
    assert no_origin.post(f"/api/account-links/{token}", json={"password": PASSWORD}).status_code == 403
    accepted = public.post(f"/api/account-links/{token}", json={"password": PASSWORD})
    assert accepted.status_code == 200, accepted.text
    assert users_file(acc)["new.person"]["disabled"] is False
    assert public.post(f"/api/account-links/{token}", json={"password": PASSWORD + "x"}).status_code == 404  # single use
    assert public.get(f"/api/account-links/{token}").status_code == 404

    with transaction(acc.app.state.engine) as db:
        deadline = aware(db.get(m.RateLimit, digest("login-delay:" + login_keys("new.person", "testclient", acc.settings)[2])).expires_at)
    freeze_clock(monkeypatch, deadline)
    monkeypatch.setattr('apps.api.auth.now', lambda: deadline)
    client, status = sign_in(acc, "new.person", PASSWORD)
    assert status == 200
    me = client.get("/api/me").json()
    assert me["account"] == {"username": "new.person"} and me["roles"] == ["staff"]
    with transaction(acc.app.state.engine) as db:
        actions = [e.action for e in db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == identity))]
        assert "account.invite_accepted" in actions
        assert db.get(m.Identity, identity).last_sign_in_at is not None


def test_link_acceptance_keeps_its_reply_local_to_the_route(acc, monkeypatch):
    from apps.api import main

    token = token_of(invite(acc))
    write = main.liveness_write
    results = []

    def observe_write(*args, **kwargs):
        result = write(*args, **kwargs)
        if kwargs.get("context", {}).get("route") == "auth.account_link":
            results.append(result)
        return result

    monkeypatch.setattr(main, "liveness_write", observe_write)
    response = anonymous(acc).post(f"/api/account-links/{token}", json={"password": PASSWORD})
    assert response.status_code == 200, outcome("link acceptance", "only", response)
    assert response.json() == {"accepted": True, "sign_in": "/"}
    assert results == [None], "the shared writer must not carry the account-link response"


def test_links_expire_and_resend_or_revoke_replace_them(acc):
    first = invite(acc)
    identity = first["record"]["id"]
    second = acc.command("admin", "account.resend", {"reason": "Lost the message"}, identity)
    public = anonymous(acc)
    assert public.get(f"/api/account-links/{token_of(first)}").status_code == 404
    assert public.get(f"/api/account-links/{token_of(second)}").status_code == 200
    acc.command("admin", "account.revoke_invite", {"reason": "Sent to the wrong person"}, identity)
    assert public.get(f"/api/account-links/{token_of(second)}").status_code == 404
    acc.command("admin", "account.revoke_invite", {"reason": "Again"}, identity, status=409)
    third = acc.command("admin", "account.resend", {"reason": "Right person now"}, identity)
    with transaction(acc.app.state.engine, write=True) as db:
        db.execute(update(m.AccountLink).where(m.AccountLink.token_hash == digest(token_of(third)))
                   .values(expires_at=m.now() - timedelta(minutes=1)))
    assert public.post(f"/api/account-links/{token_of(third)}", json={"password": PASSWORD}).status_code == 404
    assert acc.get("admin", "/api/access")["accounts"][identity]["invite_open"] is False
    assert public.get("/api/account-links/not-a-real-token-but-long-enough").status_code == 404


def accepted(acc, username="new.person"):
    result = invite(acc, username)
    assert anonymous(acc).post(f"/api/account-links/{token_of(result)}", json={"password": PASSWORD}).status_code == 200
    return result["record"]["id"]


@pytest.mark.parametrize("flow", ["invite", "reset", "change"])
def test_setting_a_password_refuses_a_common_password(acc, common_passwords_file, monkeypatch, flow):
    monkeypatch.setenv("ROTA_COMMON_PASSWORDS_FILE", str(common_passwords_file))
    acc.settings = replace(Settings.from_env(), environment="test", database_url=acc.settings.database_url,
                           identity_users_file=acc.settings.identity_users_file)
    acc.app = create_app(acc.settings, acc.app.state.engine)
    if flow == "change":
        accepted(acc)
        client, status = sign_in(acc, "new.person", PASSWORD)
        assert status == 200
        url, field = "/api/account/password", "new_password"
        extra = {"current_password": PASSWORD}
    else:
        if flow == "invite":
            link = invite(acc)
        else:
            identity = accepted(acc)
            link = acc.command("admin", "account.reset_link", {"reason": "Forgot password"}, identity)
        client = anonymous(acc)
        url, field = f"/api/account-links/{token_of(link)}", "password"
        extra = {}

    refused = client.post(url, json={field: LISTED_PASSWORD.upper(), **extra})
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "PASSWORD_WEAK"
    assert refused.json()["error"]["message"] == "Choose a different password. This password is too common"

    new_password = LISTED_PASSWORD.upper() + " different"
    assert client.post(url, json={field: new_password, **extra}).status_code == 200
    assert sign_in(acc, "new.person", new_password)[1] == 200


def test_reset_link_sets_a_new_password_and_ends_sessions(acc, monkeypatch):
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    assert client.get("/api/me").status_code == 200
    reset = acc.command("admin", "account.reset_link", {"reason": "Forgot password"}, identity)
    assert "/reset/" in reset["one_time_link"]
    public = anonymous(acc)
    assert public.get(f"/api/account-links/{token_of(reset)}").json()["purpose"] == "reset"
    assert public.post(f"/api/account-links/{token_of(reset)}", json={"password": "another passphrase 34"}).status_code == 200
    assert client.get("/api/me").status_code == 401  # the old session ended
    with transaction(acc.app.state.engine) as db:
        revoked = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "auth.session_revoke",
                                                       m.AuditEvent.detail["identity_id"].as_string() == identity)).one()
        assert revoked.actor_id == identity and revoked.reason == "Session revoked"
    assert sign_in(acc, "new.person", PASSWORD)[1] == 401
    with transaction(acc.app.state.engine) as db:
        deadline = aware(db.get(m.RateLimit, digest("login-delay:" + login_keys("new.person", "testclient", acc.settings)[2])).expires_at)
    freeze_clock(monkeypatch, deadline)
    monkeypatch.setattr('apps.api.auth.now', lambda: deadline)
    assert sign_in(acc, "new.person", "another passphrase 34")[1] == 200
    # An invitation not accepted yet cannot get a reset link; an accepted one cannot be re-sent.
    pending = invite(acc, "pending.person")["record"]["id"]
    acc.command("admin", "account.reset_link", {"reason": "Try"}, pending, status=409)
    acc.command("admin", "account.resend", {"reason": "Try"}, identity, status=409)


def test_change_own_password(acc, monkeypatch):
    freeze_clock(monkeypatch)
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    other, _ = sign_in(acc, "new.person", PASSWORD)
    wrong = client.post("/api/account/password", json={"current_password": "not the password", "new_password": "fresh passphrase 56"})
    assert wrong.status_code == 403 and wrong.json()["error"]["code"] == "PASSWORD_INCORRECT"
    same = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": PASSWORD})
    assert same.status_code == 422
    changed = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": "fresh passphrase 56"})
    assert changed.status_code == 200
    assert changed.json() == {"changed": True, "sessions_ended": 1}
    assert client.get("/api/me").status_code == 200  # this session stays
    assert other.get("/api/me").status_code == 401  # the other one ended
    with transaction(acc.app.state.engine) as db:
        revoked = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "auth.session_revoke",
                                                       m.AuditEvent.detail["identity_id"].as_string() == identity)).one()
        password_change = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "account.password_change")).one()
        assert revoked.actor_id == identity and revoked.correlation_id == password_change.correlation_id
    assert sign_in(acc, "new.person", "fresh passphrase 56")[1] == 200
    # A sign-in the app does not manage is told where to change it; attempts are rate limited.
    admin = acc.client("admin")
    assert admin.post("/api/account/password", json={"current_password": "x", "new_password": "fresh passphrase 56"}).json()["error"]["code"] == "ACCOUNT_NOT_MANAGED"
    for _ in range(4):
        client.post("/api/account/password", json={"current_password": "wrong", "new_password": "fresh passphrase 78"})
    assert client.post("/api/account/password", json={"current_password": "wrong", "new_password": "fresh passphrase 78"}).status_code == 429


@pytest.mark.postgres
@pytest.mark.parametrize("mutation", ["disable", "reset"])
@pytest.mark.parametrize("change_first", [False, True])
def test_password_change_serializes_with_managed_account_writes(pg, tmp_path, monkeypatch, mutation, change_first):
    acc = with_users_file(pg, tmp_path)
    identity = accepted(acc)
    client, status = sign_in(acc, "new.person", PASSWORD)
    assert status == 200
    fresh, reset_password = "fresh passphrase 56", "reset passphrase 78"
    reset_path = None
    acc.client("admin")
    with transaction(acc.app.state.engine) as db:
        revision = db.get(m.Identity, identity).revision
    if mutation == "reset":
        link = acc.command("admin", "account.reset_link", {"reason": "Replace password"}, identity)
        reset_path = f"/api/account-links/{token_of(link)}"

    def change():
        return client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": fresh})

    def mutate():
        if reset_path is None:
            acc.command("admin", "identity.disable", {"reason": "Disable sign-in"}, identity, revision)
        else:
            result = anonymous(acc).post(reset_path, json={"password": reset_password})
            assert result.status_code == 200

    first, second = (change, mutate) if change_first else (mutate, change)
    earlier, later = race_account_writes(monkeypatch, first, second)
    changed, mutated = (earlier, later) if change_first else (later, earlier)
    mutated.result()
    response = changed.result()
    if change_first:
        assert response.status_code == 200
    else:
        assert response.status_code == 401
        assert response.json()["error"]["code"] == ("ACCESS_REVOKED" if mutation == "disable" else "SESSION_EXPIRED")

    with transaction(acc.app.state.engine) as db:
        assert db.get(m.Identity, identity).disabled == (mutation == "disable")
        change_audit = db.scalar(select(m.AuditEvent.id).where(
            m.AuditEvent.action == "account.password_change", m.AuditEvent.target_id == identity))
        assert (change_audit is not None) == change_first
    assert users_file(acc)["new.person"]["disabled"] == (mutation == "disable")
    if mutation == "reset":
        assert sign_in(acc, "new.person", reset_password)[1] == 200


def test_permissions_duplicates_and_unconfigured_environment(acc, h):
    invite(acc)
    invite(acc, status=409)  # username taken
    acc.command("coordinator", "account.invite", {"display_name": "X", "email": "x@example.test", "username": "xx", "reason": "Unauthorised invite"}, status=403)
    acc.command("admin", "account.invite", {"display_name": "X", "email": "not-an-email", "username": "xx", "reason": "Invalid invite input"}, status=422)
    acc.command("admin", "account.invite", {"display_name": "X", "email": "x@example.test", "username": "Not Valid", "reason": "Invalid invite input"}, status=422)


def test_account_invite_requires_an_audit_reason(h):
    refused = h.command("admin", "account.invite", {"display_name": "Missing reason (test)",
        "email": "missing.reason@example.test", "username": "missing.reason", "roles": ["staff"]}, status=422)
    assert refused["error"]["code"] == "SCHEMA_INVALID"


def test_server_invite_admin_prints_a_one_time_link(acc, monkeypatch, maintenance_connections):
    """The public maintenance helper returns an audited, one-time admin invitation."""
    from apps.api.errors import Problem
    from scripts import system_command

    for key, value in {"ROTA_ENV": "test", "DATABASE_URL": acc.settings.database_url, "PUBLIC_ORIGIN": acc.settings.public_origin,
                       "ROTA_IDENTITY_USERS_FILE": str(acc.users)}.items():
        monkeypatch.setenv(key, value)
    payload = {"username": "first.admin", "display_name": "First Admin (test)", "email": "first.admin@example.test",
               "roles": ["admin"], "reason": "Second admin for the go-live (test)"}
    with pytest.raises(Problem, match="already taken") as refused:  # the harness has this sign-in
        system_command.run([{"kind": "account.invite", "payload": {**payload, "username": "admin"}}],
                           "test-maintenance-admin-refused")
    assert refused.value.code == "USERNAME_TAKEN"
    opened, closed = maintenance_connections
    assert opened and closed == opened, "A refused invitation must close its owned database connections"
    [result] = system_command.run([{"kind": "account.invite", "payload": payload}], "test-maintenance-admin")
    assert closed == opened, "A successful invitation must close its owned database connections"
    assert result["account"]["username"] == "first.admin" and result["record"]["display_name"] == "First Admin (test)"
    assert acc.settings.public_origin + "/invite/" in result["one_time_link"]
    assert users_file(acc)["first.admin"]["disabled"] is True
    with transaction(acc.app.state.engine) as db:
        assert list(db.scalars(select(m.RoleBinding.role).where(m.RoleBinding.identity_id == result["record"]["id"]))) == ["admin"]
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "account.invite")).one()
        assert event.reason == "Second admin for the go-live (test)" and event.detail["maintenance"] is True


def test_accounts_need_the_users_file(h):
    result = h.command("admin", "account.invite", {"display_name": "X", "email": "x@example.test", "username": "xx",
        "reason": "Accounts service availability check"}, status=409)
    assert result["error"]["code"] == "ACCOUNTS_UNAVAILABLE"
    assert h.get("admin", "/api/access")["accounts_enabled"] is False


def test_swap_automation_is_hidden_from_accounts_and_pickers(acc):
    from apps.api.services.swaps import system_actor
    with transaction(acc.app.state.engine, write=True) as db:
        department_id = db.scalar(select(m.Department.id))
        automation = db.get(m.Identity, system_actor(db, department_id).identity_id)
        # Even a misconfigured automation principal is never offered as a human account.
        automation.disabled, automation.person_id = False, acc.seed["people"][0]
        db.add(m.Account(identity_id=automation.id, username="swap.automation", email="swap@example.test"))
        db.add(m.RoleBinding(identity_id=automation.id, department_id=department_id,
                             role="approver", starts_on=date(2020, 1, 1)))
        db.add(m.AuditEvent(department_id=department_id, actor_id=automation.id, action="workspace.publish",
                            reason="Synthetic automatic publication", detail={}, correlation_id="test"))
        identity_id = automation.id
    access = acc.get("admin", "/api/access")
    assert acc.seed["identities"]["admin"] in {row["id"] for row in access["identities"]}
    assert identity_id not in {row["id"] for row in access["identities"]}
    assert identity_id not in {row["identity_id"] for row in access["bindings"]}
    assert identity_id not in access["accounts"]
    accounts = acc.get("admin", f"/api/people/{acc.seed['people'][0]}/accounts")["accounts"]
    assert accounts and identity_id not in {row["identity_id"] for row in accounts}
    reviewers = acc.get("admin", "/api/review-delegations")["reviewers"]
    assert reviewers and identity_id not in {row["id"] for row in reviewers}
    audit = acc.get("operator", "/api/audit")
    assert identity_id not in {row["id"] for row in audit["people"]}
    assert any(row["actor_id"] == identity_id for row in audit["events"])


@pytest.mark.parametrize("disabled", (True, False))
def test_swap_automation_cannot_be_enabled_given_password_linked_or_granted_role(acc, disabled):
    from apps.api.services.swaps import system_actor
    token = uuid.uuid4().hex
    with transaction(acc.app.state.engine, write=True) as db:
        department_id = db.scalar(select(m.Department.id))
        automation = db.get(m.Identity, system_actor(db, department_id).identity_id)
        automation.disabled = disabled
        identity_id, revision, issuer, subject = automation.id, automation.revision, automation.issuer, automation.subject
        db.add(m.Account(identity_id=identity_id, username="swap.automation", email="swap@example.test", accepted_at=m.now()))
        db.add(m.AccountLink(identity_id=identity_id, department_id=department_id, purpose="reset", token_hash=digest(token),
                             created_by=acc.seed["identities"]["admin"], expires_at=m.now() + timedelta(hours=1)))
    attempts = (
        ("identity.enable", {"reason": "Cannot enable automation"}, identity_id, revision),
        ("role.grant", {"identity_id": identity_id, "role": "staff", "starts_on": "2020-01-01",
                        "reason": "Cannot grant automation access"}, None, None),
        ("identity.bind", {"issuer": issuer, "subject": subject, "display_name": "Automation",
                           "person_id": acc.seed["people"][0], "reason": "Cannot link automation to a person"}, None, None),
        ("account.reset_link", {"reason": "Cannot set automation password"}, identity_id, None),
    )
    for kind, payload, target, expected_revision in attempts:
        result = acc.command("admin", kind, payload, target, expected_revision, status=409)
        assert result["error"]["code"] == "AUTOMATION_IDENTITY"
    response = anonymous(acc).post(f"/api/account-links/{token}", json={"password": PASSWORD})
    assert response.status_code == 409 and response.json()["error"]["code"] == "AUTOMATION_IDENTITY"
    with transaction(acc.app.state.engine) as db:
        identity = db.get(m.Identity, identity_id)
        assert identity.disabled == disabled and identity.revision == revision
        assert identity.person_id is None and identity.password_hash is None
        assert db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == identity_id)) is None
        assert db.scalar(select(m.AccountLink).where(m.AccountLink.identity_id == identity_id)).used_at is None
    assert users_file(acc) == {}


def test_disable_follows_in_the_sign_in_service_and_end_sessions(acc):
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    record = acc.get("admin", "/api/access")["identities"]
    revision = next(i for i in record if i["id"] == identity)["revision"]
    disabled = acc.command("admin", "identity.disable", {"reason": "Left the department"}, identity, revision)["record"]
    assert users_file(acc)["new.person"]["disabled"] is True
    assert client.get("/api/me").status_code == 401
    acc.command("admin", "identity.enable", {"reason": "Back"}, identity, disabled["revision"])
    assert users_file(acc)["new.person"]["disabled"] is False
    client, _ = sign_in(acc, "new.person", PASSWORD)
    ended = acc.command("admin", "account.end_sessions", {"reason": "Lost phone"}, identity)
    assert ended["ended"] == 2 and client.get("/api/me").status_code == 401  # both sessions (disable keeps them for Undo)
    with transaction(acc.app.state.engine) as db:
        revoked = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "auth.session_revoke",
                                                            m.AuditEvent.detail["identity_id"].as_string() == identity)))
        assert len(revoked) == 2 and all(e.actor_id == acc.seed["identities"]["admin"] for e in revoked)
    acc.command("admin", "account.end_sessions", {"reason": "Mine"}, acc.seed["identities"]["admin"], status=409)
    acc.command("staff", "account.end_sessions", {"reason": "Not allowed"}, identity, status=403)


def test_access_history_reports_the_sign_in_state_for_each_grant(acc):
    enabled_id = accepted(acc)
    pending_id = invite(acc, username="staff.pending")["record"]["id"]
    access = acc.get("admin", "/api/access")
    enabled = next(row for row in access["identities"] if row["id"] == enabled_id)
    states = {row["identity_id"]: row["history_state"] for row in access["bindings"] if row["role"] == "staff"}
    assert states[enabled_id] == "current"
    assert states[pending_id] == "pending"

    acc.command("admin", "identity.disable", {"reason": "Disable the test sign-in"}, enabled_id, enabled["revision"])
    access = acc.get("admin", "/api/access")
    disabled = next(row for row in access["identities"] if row["id"] == enabled_id)
    grant = next(row for row in access["bindings"] if row["identity_id"] == disabled["id"])
    assert disabled["disabled"] is True
    assert grant["identity_id"] == enabled_id
    assert grant["history_state"] == "disabled"


def test_session_settings(acc):
    department = acc.get("admin", "/api/me")["department"]
    sessions = acc.get("admin", "/api/access")["sessions"]
    agent_defaults = {"agent_idle_days": s.AGENT_GRANT_DEFAULTS["idle_days"],
                      "agent_max_days": s.AGENT_GRANT_DEFAULTS["max_days"]}
    inherited_agent_limits = dict.fromkeys(agent_defaults, True)
    stored_agent_limits = dict.fromkeys(agent_defaults)
    assert sessions == {"idle_minutes": 480, "max_hours": 24, "idle_unlimited": False, "max_unlimited": False,
                        **agent_defaults, "agent_limits": s.AGENT_GRANT_LIMITS,
                        "inherited": {"idle_minutes": False, "max_hours": False, **inherited_agent_limits},
                        "defaults": {"idle_minutes": 480, "max_hours": 24, **agent_defaults}, "limits": s.SESSION_LIMITS}
    assert sessions["limits"]["idle_minutes"]["min"] == 5 and sessions["limits"]["max_hours"]["min"] == 1
    for bad in ({"idle_minutes": 4, "max_hours": 8}, {"idle_minutes": 60, "max_hours": 0},
                {"idle_minutes": 120, "max_hours": 1},
                {"idle_minutes": s.SESSION_LIMITS["idle_minutes"]["max"] + 1, "max_hours": s.SESSION_DURATION_MAX_HOURS},
                {"idle_minutes": 60, "max_hours": s.SESSION_DURATION_MAX_HOURS + 1}):
        acc.command("admin", "department.sessions", {**bad, "reason": "Out of bounds"}, department["id"], department["revision"], status=422)
    acc.command("coordinator", "department.sessions", {"idle_minutes": 30, "max_hours": 4}, department["id"], department["revision"], status=403)
    result = acc.command("admin", "department.sessions", {"idle_minutes": 5, "max_hours": 2, "reason": "Shared computers"},
                         department["id"], department["revision"])
    assert result["sessions"]["idle_minutes"] == 5 and result["previous"] == {
        "idle_minutes": 480, "max_hours": 24, "idle_unlimited": False, "max_unlimited": False, **stored_agent_limits}
    # New sessions use the new limits; policy changes immediately reconcile open sessions.
    client, _ = sign_in(acc, "coordinator", TEST_PASSWORD)
    with transaction(acc.app.state.engine) as db:
        newest = db.scalars(select(m.Session).order_by(m.Session.created_at.desc())).first()
        assert newest.expires_at.replace(tzinfo=None) <= (m.now() + timedelta(minutes=5, seconds=5)).replace(tzinfo=None)
    admin_token = acc.client("admin").cookies["rota_session"]
    keep_alive(acc.app.state.engine, admin_token, acc.settings)
    with transaction(acc.app.state.engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(admin_token)))
        assert session.expires_at.replace(tzinfo=None) <= (m.now() + timedelta(minutes=5, seconds=5)).replace(tzinfo=None)
        assert db.scalar(select(m.DefinitionHistory).where(m.DefinitionHistory.kind == "department_sessions")) is not None


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
@pytest.mark.parametrize("idle", [1, 2, 3, 4])
def test_inherited_legacy_sessions_read_save_and_undo_without_lengthening(request, database, idle, monkeypatch):
    from dataclasses import replace
    from apps.api import auth
    from apps.api.settings import new_department_session_limits
    h = request.getfixturevalue(database)
    monkeypatch.setenv("ROTA_SESSION_IDLE_MINUTES", str(idle))
    monkeypatch.setenv("ROTA_SESSION_HOURS", "4")
    h.settings = replace(h.settings, session_idle_minutes=idle, session_hours=4)
    engine = h.app.state.engine
    h.app = create_app(h.settings, engine=engine)
    h.clients = {}
    with transaction(engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.session_idle_minutes = department.session_max_hours = None
        new = m.Department(organisation_id=department.organisation_id, name="Legacy deployment new department",
                           **new_department_session_limits())
        explicit = m.Department(organisation_id=department.organisation_id, name="Explicit inheritance",
                                session_idle_minutes=None, session_max_hours=None)
        db.add_all([new, explicit])
        db.flush()
        assert new.session_idle_minutes is None and new.session_max_hours == 4
        assert explicit.session_idle_minutes is None and explicit.session_max_hours is None
        assert auth.session_limits(new, h.settings) == auth.session_limits(explicit, h.settings) == (idle, 4)
    department = h.get("admin", "/api/me")["department"]
    view = h.get("admin", "/api/access")["sessions"]
    assert view["idle_minutes"] == idle and view["max_hours"] == 4
    assert view["defaults"] == {"idle_minutes": idle, "max_hours": 4,
                                "agent_idle_days": h.settings.agent_idle_days, "agent_max_days": h.settings.agent_max_days}
    assert view["inherited"] == {"idle_minutes": True, "max_hours": True,
                                 "agent_idle_days": True, "agent_max_days": True}
    inherited = {"idle_minutes": None, "max_hours": None}
    same = h.command("admin", "department.sessions", inherited, department["id"], department["revision"])
    assert same["department"]["revision"] == department["revision"]
    changed = h.command("admin", "department.sessions", {"idle_minutes": None, "max_hours": 2},
                         department["id"], same["department"]["revision"])
    assert changed["sessions"]["idle_minutes"] == idle
    assert changed["previous"] == {**inherited, "idle_unlimited": False, "max_unlimited": False,
                                   "agent_idle_days": None, "agent_max_days": None}
    restored = h.command("admin", "department.sessions", {**changed["previous"], "reason": "Undo"},
                          department["id"], changed["department"]["revision"])
    new_limit = h.command("admin", "department.sessions", {"idle_minutes": 5, "max_hours": None},
                           department["id"], restored["department"]["revision"])
    restored = h.command("admin", "department.sessions", {**new_limit["previous"], "reason": "Undo"},
                          department["id"], new_limit["department"]["revision"])
    assert restored["sessions"]["idle_minutes"] == idle and restored["sessions"]["inherited"]["idle_minutes"]
    for new_idle in (1, 2, 3, 4):
        h.command("admin", "department.sessions", {"idle_minutes": new_idle, "max_hours": None},
                  department["id"], restored["department"]["revision"], status=422)
    h.command("coordinator", "department.sessions", inherited, department["id"],
              restored["department"]["revision"], status=403)
    staff = h.client("staff")
    with transaction(engine) as db:
        department = db.get(m.Department, department["id"])
        assert department.session_idle_minutes is None and department.session_max_hours is None
        session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(staff.cookies["rota_session"])))
        deadline = aware(session.created_at) + timedelta(minutes=idle)
        assert aware(session.expires_at) == deadline and not session.expiry_unlimited
    monkeypatch.setattr(auth, "now", lambda: deadline + timedelta(seconds=1))
    assert staff.get("/api/pulse").status_code == 401


def test_inherited_session_values_still_validate_the_resolved_finite_pair(h):
    from dataclasses import replace
    h.settings = replace(h.settings, session_idle_minutes=120)
    h.app = create_app(h.settings, engine=h.app.state.engine)
    h.clients = {}
    department = h.get("admin", "/api/me")["department"]
    h.command("admin", "department.sessions", {"idle_minutes": None, "max_hours": 1},
              department["id"], department["revision"], status=422)
    result = h.command("admin", "department.sessions", {"idle_minutes": None, "max_hours": None},
                       department["id"], department["revision"])
    assert result["sessions"]["idle_minutes"] == 120 and result["sessions"]["max_hours"] == 8


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
@pytest.mark.parametrize("idle,hours", [(1440, 720),
                                       (s.SESSION_LIMITS["idle_minutes"]["max"], s.SESSION_DURATION_MAX_HOURS)])
def test_large_session_limits_are_saved_and_enforced(request, database, idle, hours, monkeypatch):
    from apps.api import auth
    h = request.getfixturevalue(database)
    department = h.get("admin", "/api/me")["department"]
    saved = h.command("admin", "department.sessions", {"idle_minutes": idle, "max_hours": hours},
                      department["id"], department["revision"])
    assert saved["sessions"]["idle_minutes"] == idle and saved["sessions"]["max_hours"] == hours
    assert h.get("admin", "/api/access")["sessions"] == saved["sessions"]
    with anonymous(h) as client:
        response = client.post("/auth/login", json={"username": "staff", "password": TEST_PASSWORD})
        assert response.status_code == 200, response.text
        expected_age = min(hours * 3600, SESSION_COOKIE_MAX_AGE_SECONDS)
        from http.cookies import SimpleCookie
        assert all(expected_age - 5 <= int(next(iter(SimpleCookie(cookie).values()))["max-age"]) <= expected_age
                   for cookie in response.headers.get_list("set-cookie"))
        key = digest(client.cookies["rota_session"])
        with transaction(h.app.state.engine) as db:
            session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
            created = aware(session.created_at)
            assert abs(aware(session.expires_at) - (created + timedelta(minutes=idle))) < timedelta(seconds=1)
        # Still signed in beyond the previous 8-hour idle maximum; activity moves the idle deadline.
        moment = created + timedelta(hours=12)
        monkeypatch.setattr(auth, "now", lambda: moment)
        assert client.get("/api/me").status_code == 200
        with transaction(h.app.state.engine, write=True) as db:
            session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
            cap = created + timedelta(hours=hours)
            assert aware(session.expires_at) == min(cap, moment + timedelta(minutes=idle))
            session.expires_at = cap - timedelta(seconds=30)  # simulate continuous activity until near the absolute cap
            session.last_active_at = cap - timedelta(minutes=2)
        moment = cap - timedelta(minutes=1)
        keep_alive(h.app.state.engine, client.cookies["rota_session"], h.settings)
        with transaction(h.app.state.engine) as db:
            assert aware(db.scalar(select(m.Session.expires_at).where(m.Session.token_hash == key))) == cap
        moment = cap + timedelta(seconds=1)
        assert client.get("/api/me").status_code == 401
    # Values beyond the shared technical ceiling fail validation before reaching PostgreSQL integer storage.
    monkeypatch.setattr(auth, "now", m.now)
    for bad in ({"idle_minutes": idle, "max_hours": s.SESSION_DURATION_MAX_HOURS + 1},
                {"idle_minutes": s.SESSION_LIMITS["idle_minutes"]["max"] + 1, "max_hours": hours}):
        h.command("admin", "department.sessions", bad, department["id"], saved["department"]["revision"], status=422)


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_large_session_expiry_stops_at_datetime_max(request, database, monkeypatch):
    from apps.api import auth
    h = request.getfixturevalue(database)
    department = h.get("admin", "/api/me")["department"]
    h.command("admin", "department.sessions",
              {"idle_minutes": s.SESSION_LIMITS["idle_minutes"]["max"], "max_hours": s.SESSION_DURATION_MAX_HOURS},
              department["id"], department["revision"])
    latest = aware(datetime.max)
    moment = latest - timedelta(days=1)
    monkeypatch.setattr(auth, "now", lambda: moment)
    with anonymous(h) as client:
        response = client.post("/auth/login", json={"username": "staff", "password": TEST_PASSWORD})
        assert response.status_code == 200, response.text
        assert aware(response.json()["expires_at"]) == latest
        with transaction(h.app.state.engine, write=True) as db:
            counter = db.get(m.RateLimit, auth.login_account_bucket_keys("staff", h.settings)[0])
            assert counter.hits == 0 and aware(counter.expires_at) == latest
            session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(client.cookies["rota_session"])))
            session.created_at = moment
        moment += timedelta(hours=1)
        keep_alive(h.app.state.engine, client.cookies["rota_session"], h.settings)
        with transaction(h.app.state.engine) as db:
            session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(client.cookies["rota_session"])))
            assert aware(session.expires_at) == latest and aware(session.last_active_at) == moment


BOTH_DATABASES = pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)


def link_state(acc, token, identity_id):
    with transaction(acc.app.state.engine) as db:
        link = db.scalar(select(m.AccountLink).where(m.AccountLink.token_hash == digest(token)))
        account = db.scalar(select(m.Account).where(m.Account.identity_id == identity_id))
        accepted = db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "account.invite_accepted",
                                                           m.AuditEvent.target_id == identity_id))
        return link.used_at, link.revoked_at, account.accepted_at, account.password_changed_at, accepted


@BOTH_DATABASES
def test_access_change_during_the_link_password_hash_is_not_queued(acc, monkeypatch):
    """Issue 3213: Argon2 runs before acceptance takes the account lock, so a role grant made meanwhile commits at
    once instead of timing out behind it, and acceptance then sees the grant's revoked link."""
    from apps.api import identity_store
    result = invite(acc)
    target, token = result["record"]["id"], token_of(result)
    acc.client("operator")  # sign in before the hook runs inside the acceptance request
    granted, real_hash = [], identity_store.hash_password

    def hash_during_grant(password):
        granted.append(send(acc, "operator", "role.grant",
                            {"identity_id": target, "role": "operator", "starts_on": "2020-01-01",
                             "reason": "Synthetic grant during password hashing"}))
        return real_hash(password)

    monkeypatch.setattr(identity_store, "hash_password", hash_during_grant)
    acceptance = anonymous(acc).post(f"/api/account-links/{token}", json={"password": PASSWORD})
    assert len(granted) == 1, "acceptance did not hash the password"
    assert granted[0].status_code == 200, outcome("role grant", "first", granted[0])
    assert acceptance.status_code == 404 and acceptance.json()["error"]["code"] == "LINK_INVALID", \
        outcome("link acceptance", "second", acceptance)
    used, revoked, accepted_at, changed, audited = link_state(acc, token, target)
    assert used is None and revoked is not None and accepted_at is None and changed is None and audited is None
    assert users_file(acc)["new.person"]["disabled"] is True


@BOTH_DATABASES
def test_failed_password_write_leaves_the_link_unused(acc):
    """A failed users-file write rolls the whole acceptance back, and the link still works afterwards."""
    result = invite(acc)
    target, token = result["record"]["id"], token_of(result)
    path = f"/api/account-links/{token}"
    data = json.loads(acc.users.read_text(encoding="utf-8"))
    entry = data["users"].pop("new.person")
    acc.users.write_text(json.dumps(data), encoding="utf-8")
    failed = anonymous(acc).post(path, json={"password": PASSWORD})
    assert failed.status_code == 503 and failed.json()["error"]["code"] == "SIGN_IN_SERVICE_UNAVAILABLE", \
        outcome("link acceptance", "only", failed)
    assert link_state(acc, token, target) == (None, None, None, None, None)

    data["users"]["new.person"] = entry
    acc.users.write_text(json.dumps(data), encoding="utf-8")
    retried = anonymous(acc).post(path, json={"password": PASSWORD})
    assert retried.status_code == 200, outcome("link acceptance", "retried", retried)
    used, revoked, accepted_at, changed, audited = link_state(acc, token, target)
    assert used is not None and revoked is None and accepted_at is not None and changed is not None and audited
    stored = users_file(acc)["new.person"]
    assert stored["disabled"] is False and HASHER.verify(stored["password"], PASSWORD)


@BOTH_DATABASES
def test_late_acceptance_failure_leaves_the_users_file_untouched(acc, monkeypatch):
    """The ready hash is written last: a failure after the database changes rolls them back and never reaches the
    users file, so the person cannot sign in with a password whose link was never used."""
    from apps.api.errors import Problem
    from apps.api.services import accounts
    result = invite(acc)
    target, token = result["record"]["id"], token_of(result)
    before = users_file(acc)["new.person"]

    def fail_late(*args, **kwargs):
        raise Problem(503, "SYNTHETIC_LATE_FAILURE", "Synthetic failure after the database changes")

    monkeypatch.setattr(accounts, "end_sessions", fail_late)
    failed = anonymous(acc).post(f"/api/account-links/{token}", json={"password": PASSWORD})
    assert failed.status_code == 503 and failed.json()["error"]["code"] == "SYNTHETIC_LATE_FAILURE", \
        outcome("link acceptance", "only", failed)
    assert link_state(acc, token, target) == (None, None, None, None, None)
    assert users_file(acc)["new.person"] == before


@BOTH_DATABASES
def test_link_acceptance_is_refused_when_password_work_is_saturated(acc):
    """The new password is hashed within sign-in's password-work budget: when every permit is taken, acceptance is
    refused like a busy sign-in, before any hash is made or stored, and the link stays usable."""
    from apps.api import auth
    result = invite(acc)
    target, token = result["record"]["id"], token_of(result)
    path = f"/api/account-links/{token}"
    before = users_file(acc)["new.person"]
    held = 0
    try:
        while auth.PASSWORD_VERIFICATIONS.acquire(blocking=False):
            held += 1
        assert held == 4, "the password-work budget is not four permits"
        refused = anonymous(acc).post(path, json={"password": PASSWORD})
    finally:
        for _ in range(held):
            auth.PASSWORD_VERIFICATIONS.release()
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "LOGIN_RATE_LIMIT", \
        outcome("link acceptance", "only", refused)
    assert refused.headers.get("retry-after") == "1"
    assert link_state(acc, token, target) == (None, None, None, None, None)
    assert users_file(acc)["new.person"] == before
    accepted_later = anonymous(acc).post(path, json={"password": PASSWORD})
    assert accepted_later.status_code == 200, outcome("link acceptance", "after the budget freed", accepted_later)


def own_account_state(acc, identity_id):
    with transaction(acc.app.state.engine) as db:
        account = db.scalar(select(m.Account).where(m.Account.identity_id == identity_id))
        changed = db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "account.password_change",
                                                          m.AuditEvent.target_id == identity_id))
        return account.password_changed_at, account.revision, changed, users_file(acc)["new.person"]["password"]


def identity_revision(acc, identity_id):
    with transaction(acc.app.state.engine) as db:
        return db.get(m.Identity, identity_id).revision


@BOTH_DATABASES
@pytest.mark.parametrize("conflict", ["password set meanwhile", "password write fails", "new password hash fails"])
def test_refused_own_password_change_leaves_the_account_unchanged(acc, monkeypatch, conflict):
    """Issue 3226: the change hashes the new password before the account lock, verifies the current password under
    it and writes the ready hash last. A password set in between, a failed write, or a failed hash when every check
    passes refuses it and leaves the account as it was. A failed hash surfaces only after the checks under the lock ran.
    """
    from argon2.exceptions import HashingError
    from apps.api import identity_store
    from apps.api.services import accounts
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    other, _ = sign_in(acc, "new.person", PASSWORD)
    fresh, elsewhere, real_hash = "fresh passphrase 56", "set elsewhere passphrase 90", identity_store.hash_password
    steps, real_lock, real_verify = [], accounts.lock_link_account, identity_store.AutheliaUsersFile.verify_credential

    def hash_then_set_elsewhere(password):
        if password == fresh:
            identity_store.store_for(acc.settings).set_password_hash("new.person", real_hash(elsewhere))
        return real_hash(password)

    def fail_write(self, username, digest):
        raise identity_store.IdentityStoreError("Synthetic sign-in service write failure")

    def fail_hash(password):
        if password == fresh:
            steps.append("new password hash failed")
            raise HashingError("Synthetic hash failure")
        return real_hash(password)

    def lock_and_record(*args, **kwargs):
        steps.append("account lock")
        return real_lock(*args, **kwargs)

    def verify_and_record(*args, **kwargs):
        steps.append("current password verified")
        return real_verify(*args, **kwargs)

    before = own_account_state(acc, identity)
    with monkeypatch.context() as patch:
        if conflict == "password set meanwhile":
            patch.setattr(identity_store, "hash_password", hash_then_set_elsewhere)
            status, code, kept = 403, "PASSWORD_INCORRECT", elsewhere
        elif conflict == "password write fails":
            patch.setattr(identity_store.AutheliaUsersFile, "set_password_hash", fail_write)
            status, code, kept = 503, "SIGN_IN_SERVICE_UNAVAILABLE", PASSWORD
        else:
            patch.setattr(identity_store, "hash_password", fail_hash)
            patch.setattr(accounts, "lock_link_account", lock_and_record)
            patch.setattr(identity_store.AutheliaUsersFile, "verify_credential", verify_and_record)
            status, code, kept = 500, "INTERNAL_ERROR", PASSWORD
        refused = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": fresh})
    assert refused.status_code == status and refused.json()["error"]["code"] == code, \
        outcome("password change", "only", refused)
    if conflict == "new password hash fails":
        assert steps == ["new password hash failed", "account lock", "current password verified"], \
            f"the hash failure must surface after the checks under the account lock, but the steps were {steps}"
    after = own_account_state(acc, identity)
    assert after[:3] == before[:3] and after[2] is None
    assert HASHER.verify(after[3], kept) and (conflict == "password set meanwhile" or after[3] == before[3])
    assert other.get("/api/me").status_code == 200  # the other session was not ended
    assert sign_in(acc, "new.person", kept)[1] == 200


@pytest.mark.parametrize("h", [pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("mutation", ["reset", "disable"])
def test_password_change_during_an_uncommitted_reset_or_disable_keeps_its_refusal(acc, monkeypatch, mutation):
    """Issue 3226: a reset or disable writes the users file before its transaction commits. A password change that
    hashes its new password in that gap still gets the reply it got when the whole change ran under the account lock:
    that reply is decided under the lock, after the commit.
    PostgreSQL only: SQLite queues the change's rate-limit write behind the uncommitted write, so it has no gap."""
    from apps.api import identity_store
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    acc.client("admin")
    with transaction(acc.app.state.engine) as db:
        revision = db.get(m.Identity, identity).revision
    reset_password = "reset passphrase 78"
    if mutation == "reset":
        link = acc.command("admin", "account.reset_link", {"reason": "Synthetic password reset"}, identity)
        reset_path = f"/api/account-links/{token_of(link)}"
    fresh, hashing, changes, waited, real_hash = "fresh passphrase 56", Event(), [], [], identity_store.hash_password
    write_name = "set_password_hash" if mutation == "reset" else "set_disabled"
    real_write = getattr(identity_store.AutheliaUsersFile, write_name)

    def hash_then_signal(password):
        if password == fresh:
            hashing.set()
        return real_hash(password)

    def write_then_change(self, *args):
        real_write(self, *args)
        if not changes:
            changes.append(pool.submit(client.post, "/api/account/password",
                                       json={"current_password": PASSWORD, "new_password": fresh}))
            waited.append(hashing.wait(10))

    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        patch.setattr(identity_store, "hash_password", hash_then_signal)
        patch.setattr(identity_store.AutheliaUsersFile, write_name, write_then_change)
        if mutation == "reset":
            mutated = anonymous(acc).post(reset_path, json={"password": reset_password})
        else:
            mutated = send(acc, "admin", "identity.disable", {"reason": "Synthetic disable during a password change"},
                           identity, revision)
        assert len(changes) == 1, f"the {mutation} did not write the users file"
        changed = changes[0].result()
    assert waited == [True], "the password change did not hash its new password before the commit"
    assert mutated.status_code == 200, outcome(mutation, "first", mutated)
    code = "SESSION_EXPIRED" if mutation == "reset" else "ACCESS_REVOKED"
    assert changed.status_code == 401 and changed.json()["error"]["code"] == code, \
        outcome("password change", "second", changed)
    with transaction(acc.app.state.engine) as db:
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "account.password_change",
                                                       m.AuditEvent.target_id == identity)) is None
    stored = users_file(acc)["new.person"]
    assert stored["disabled"] == (mutation == "disable")
    assert HASHER.verify(stored["password"], reset_password if mutation == "reset" else PASSWORD)


OLDER_HASHER = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=4, hash_len=32, salt_len=16, type=Type.ID)


@BOTH_DATABASES
def test_refused_password_change_keeps_an_older_password_hash(acc, monkeypatch):
    """Issue 3226: before the account lock the change only hashes its new password and reads no stored hash, so it
    does not upgrade a hash made with older parameters. A sign-in disabled during that hash refuses the change under
    the lock, before the current password is verified, and the stored hash stays exactly as it was."""
    from apps.api import identity_store
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    acc.client("admin")
    with transaction(acc.app.state.engine) as db:
        revision = db.get(m.Identity, identity).revision
    older = OLDER_HASHER.hash(PASSWORD)
    assert HASHER.check_needs_rehash(older)
    identity_store.store_for(acc.settings).set_password_hash("new.person", older)
    fresh, disabled, real_hash = "fresh passphrase 56", [], identity_store.hash_password

    def hash_during_disable(password):
        if password == fresh:
            disabled.append(send(acc, "admin", "identity.disable", {"reason": "Synthetic disable during the hash"},
                                 identity, revision))
        return real_hash(password)

    with monkeypatch.context() as patch:
        patch.setattr(identity_store, "hash_password", hash_during_disable)
        refused = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": fresh})
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "ACCESS_REVOKED", \
        outcome("password change", "second", refused)
    assert len(disabled) == 1, "the password change did not hash the new password"
    assert disabled[0].status_code == 200, outcome("disable", "first", disabled[0])
    assert users_file(acc)["new.person"]["password"] == older


@BOTH_DATABASES
def test_password_change_verifies_again_after_a_sign_in_upgrades_the_hash(acc, monkeypatch):
    """Issue 3226: a sign-in made during the new password's hash upgrades the stored hash made with older parameters.
    The current password is still right, so the change verifies it again under the lock and succeeds."""
    from apps.api import identity_store
    accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    older = OLDER_HASHER.hash(PASSWORD)
    identity_store.store_for(acc.settings).set_password_hash("new.person", older)
    fresh, signed_in, real_hash = "fresh passphrase 56", [], identity_store.hash_password

    def hash_during_sign_in(password):
        if password == fresh:
            signed_in.append(sign_in(acc, "new.person", PASSWORD)[1])
        return real_hash(password)

    with monkeypatch.context() as patch:
        patch.setattr(identity_store, "hash_password", hash_during_sign_in)
        changed = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": fresh})
    assert signed_in == [200], f"the sign-in during the hash got {signed_in}"
    assert changed.status_code == 200, outcome("password change", "second", changed)
    stored = users_file(acc)["new.person"]["password"]
    assert stored != older and HASHER.verify(stored, fresh)


@BOTH_DATABASES
def test_overlapping_password_change_verifies_the_password_set_meanwhile(acc, monkeypatch):
    """Issue 3226: two changes from one session overlap. The second gives as its current password the one the first
    is about to set, and hashes its new password before the first commits. It verifies the current password only
    under the lock, against the password now stored, and succeeds, as when the whole change ran under the lock."""
    from apps.api import identity_store
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    first_new, second_new = "first passphrase 56", "second passphrase 78"
    second_hashing, first_done, real_hash = Event(), Event(), identity_store.hash_password
    later, waited = [], []
    same_session = anonymous(acc)  # the same session, on its own client for the overlapping request
    same_session.cookies.update(client.cookies)
    same_session.headers["x-csrf-token"] = client.headers["x-csrf-token"]

    def hash_with_overlap(password):
        if password == first_new:  # the first change, before its lock: start the second and let it hash too
            later.append(pool.submit(same_session.post, "/api/account/password",
                                     json={"current_password": first_new, "new_password": second_new}))
            waited.append(second_hashing.wait(10))
        elif password == second_new:  # the second change, before its lock: let the first commit first
            second_hashing.set()
            waited.append(first_done.wait(10))
        return real_hash(password)

    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        patch.setattr(identity_store, "hash_password", hash_with_overlap)
        first = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": first_new})
        first_done.set()
        assert len(later) == 1, "the first change did not hash its new password"
        second = later[0].result()
    assert first.status_code == 200, outcome("first password change", "first", first)
    assert second.status_code == 200, outcome("second password change", "second", second)
    assert waited == [True, True], f"the changes did not overlap as planned: {waited}"
    assert HASHER.verify(users_file(acc)["new.person"]["password"], second_new)
    with transaction(acc.app.state.engine) as db:
        assert len(db.scalars(select(m.AuditEvent.id).where(m.AuditEvent.action == "account.password_change",
                                                            m.AuditEvent.target_id == identity)).all()) == 2


@BOTH_DATABASES
def test_password_change_succeeds_after_a_disable_undone_before_the_lock(acc, monkeypatch):
    """Issue 3226, review finding 1: an admin disables the sign-in after the change's first session check and enables
    it again before the change takes the account lock. Under the lock the sign-in is usable again, so the change
    succeeds, as when it ran wholly under the lock: nothing seen before the lock decides the reply."""
    from apps.api import main
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    acc.client("admin")
    fresh, toggled = "fresh passphrase 56", []
    real_authenticate, real_liveness_write = main.authenticate, main.liveness_write

    def authenticate_then_disable(*args, **kwargs):
        actor = real_authenticate(*args, **kwargs)
        if actor.identity_id == identity and not toggled:  # the change's session check before any of its writes
            toggled.append(send(acc, "admin", "identity.disable", {"reason": "Synthetic disable during a password change"},
                                identity, identity_revision(acc, identity)))
        return actor

    def enable_then_write(engine, operation, *args, **kwargs):
        if kwargs.get("context") == {"route": "auth.password_change"} and len(toggled) == 1:
            toggled.append(send(acc, "admin", "identity.enable", {"reason": "Synthetic enable before the account lock"},
                                identity, identity_revision(acc, identity)))
        return real_liveness_write(engine, operation, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(main, "authenticate", authenticate_then_disable)
        patch.setattr(main, "liveness_write", enable_then_write)
        changed = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": fresh})
    assert len(toggled) == 2, f"the disable and enable did not both run: {len(toggled)} sent"
    assert toggled[0].status_code == 200, outcome("disable", "first", toggled[0])
    assert toggled[1].status_code == 200, outcome("enable", "second", toggled[1])
    assert changed.status_code == 200, outcome("password change", "third", changed)
    stored = users_file(acc)["new.person"]
    assert stored["disabled"] is False and HASHER.verify(stored["password"], fresh)


@BOTH_DATABASES
def test_password_change_verifies_the_current_password_only_under_the_lock(acc, monkeypatch):
    """Issue 3226, review finding 2: the sign-in is disabled in the users file around any check of the current
    password made before the account lock, and enabled again before the lock. The change verifies that password only
    under the lock, where the sign-in is enabled, and succeeds, as when it ran wholly under the lock."""
    from apps.api import identity_store, main
    accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    users = identity_store.store_for(acc.settings)
    fresh, verified, locked = "fresh passphrase 56", [], []
    real_verify, real_liveness_write = identity_store.AutheliaUsersFile.verify_credential, main.liveness_write

    def verify_while_disabled_before_the_lock(self, username, *args, **kwargs):
        verified.append("under the lock" if locked else "before the lock")
        if not locked:
            users.set_disabled(username, True)
        return real_verify(self, username, *args, **kwargs)

    def enable_then_write(engine, operation, *args, **kwargs):
        if kwargs.get("context") == {"route": "auth.password_change"}:
            if "before the lock" in verified:
                users.set_disabled("new.person", False)
            locked.append(True)
        return real_liveness_write(engine, operation, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(identity_store.AutheliaUsersFile, "verify_credential", verify_while_disabled_before_the_lock)
        patch.setattr(main, "liveness_write", enable_then_write)
        changed = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": fresh})
    assert changed.status_code == 200, outcome("password change", "second", changed)
    assert verified == ["under the lock"], f"the current password was verified {verified}"
    stored = users_file(acc)["new.person"]
    assert stored["disabled"] is False and HASHER.verify(stored["password"], fresh)


@BOTH_DATABASES
def test_password_change_verifies_a_hash_a_sign_in_upgrades_under_the_lock(acc, monkeypatch):
    """Issue 3226, review finding 3: when the change takes the account lock the users file holds a hash with older
    parameters, and a sign-in upgrades it right after the change's verifier has checked the older hash. The verifier
    finds the upgrade, verifies the new hash and the change succeeds, as when it ran wholly under the lock."""
    from apps.api import identity_store
    accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    users = identity_store.store_for(acc.settings)
    fresh, older, upgraded = "fresh passphrase 56", OLDER_HASHER.hash(PASSWORD), []
    real_hash, real_hasher = identity_store.hash_password, identity_store.HASHER

    def hash_after_an_older_hash_is_stored(password):
        if password == fresh:  # before the lock: the stored hash becomes one with older parameters
            users.set_password_hash("new.person", older)
        return real_hash(password)

    class SignInUpgradesAfterVerify:
        def __getattr__(self, name):
            return getattr(real_hasher, name)

        def verify(self, digest, password):
            matched = real_hasher.verify(digest, password)
            if digest == older and not upgraded:  # a sign-in's upgrade of the same password lands now
                upgraded.append(real_hasher.hash(password))
                users.set_password_hash("new.person", upgraded[0])
            return matched

    with monkeypatch.context() as patch:
        patch.setattr(identity_store, "hash_password", hash_after_an_older_hash_is_stored)
        patch.setattr(identity_store, "HASHER", SignInUpgradesAfterVerify())
        changed = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": fresh})
    assert len(upgraded) == 1, "the change did not verify the older hash under the lock"
    assert changed.status_code == 200, outcome("password change", "second", changed)
    assert HASHER.verify(users_file(acc)["new.person"]["password"], fresh)


@BOTH_DATABASES
def test_password_change_gets_the_sign_in_service_reply_when_reading_the_password_fails(acc, monkeypatch):
    """Issue 3226, review finding 4: reading the stored password fails once while the change checks the current
    password. The change gets the sign-in service's 503 and leaves the account as it was, as when it ran wholly under
    the lock."""
    from apps.api import identity_store
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    failed, real_verify = [], identity_store.AutheliaUsersFile.verify_credential

    def fail_once(self, *args, **kwargs):
        if not failed:
            failed.append(True)
            raise identity_store.IdentityStoreError("Synthetic sign-in service read failure")
        return real_verify(self, *args, **kwargs)

    before = own_account_state(acc, identity)
    with monkeypatch.context() as patch:
        patch.setattr(identity_store.AutheliaUsersFile, "verify_credential", fail_once)
        refused = client.post("/api/account/password",
                              json={"current_password": PASSWORD, "new_password": "fresh passphrase 56"})
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "SIGN_IN_SERVICE_UNAVAILABLE", \
        outcome("password change", "only", refused)
    assert failed == [True], "the users file was never read"
    assert own_account_state(acc, identity) == before


@BOTH_DATABASES
@pytest.mark.parametrize("refusal", ["current password incorrect", "sign-in disabled during the hash"])
def test_failed_new_password_hash_keeps_the_refusal_decided_under_the_lock(acc, monkeypatch, refusal):
    """Issue 3226, review finding 4: the new password's hash before the account lock fails. The checks under the lock
    still run first, so a refused change gets its own reply, as when it ran wholly under the lock, not the hash
    failure. The account stays as it was."""
    from argon2.exceptions import HashingError
    from apps.api import identity_store
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    acc.client("admin")
    revision = identity_revision(acc, identity)
    fresh, disabled, real_hash = "fresh passphrase 56", [], identity_store.hash_password

    def hash_fails(password):
        if password == fresh:
            if refusal == "sign-in disabled during the hash":
                disabled.append(send(acc, "admin", "identity.disable", {"reason": "Synthetic disable during the hash"},
                                     identity, revision))
            raise HashingError("Synthetic hash failure")
        return real_hash(password)

    current = PASSWORD if refusal == "sign-in disabled during the hash" else "not the passphrase 12"
    status, code = (403, "PASSWORD_INCORRECT") if refusal == "current password incorrect" else (401, "ACCESS_REVOKED")
    before = own_account_state(acc, identity)
    with monkeypatch.context() as patch:
        patch.setattr(identity_store, "hash_password", hash_fails)
        refused = client.post("/api/account/password", json={"current_password": current, "new_password": fresh})
    if disabled:
        assert disabled[0].status_code == 200, outcome("disable", "first", disabled[0])
    assert refused.status_code == status and refused.json()["error"]["code"] == code, \
        outcome("password change", "second" if disabled else "only", refused)
    assert own_account_state(acc, identity) == before


@BOTH_DATABASES
def test_password_change_is_refused_when_password_work_is_saturated(acc):
    """Issue 3226: the new password is hashed within sign-in's password-work budget, reserved before the account lock.
    When every permit is taken the change is refused like a busy sign-in, before any hash is made or stored, and the
    current password still signs in."""
    from apps.api import auth
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    before = own_account_state(acc, identity)
    held = 0
    try:
        while auth.PASSWORD_VERIFICATIONS.acquire(blocking=False):
            held += 1
        assert held == 4, "the password-work budget is not four permits"
        refused = client.post("/api/account/password",
                              json={"current_password": PASSWORD, "new_password": "fresh passphrase 56"})
    finally:
        for _ in range(held):
            auth.PASSWORD_VERIFICATIONS.release()
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "LOGIN_RATE_LIMIT", \
        outcome("password change", "only", refused)
    assert refused.headers.get("retry-after") == "1"
    assert own_account_state(acc, identity) == before
    assert sign_in(acc, "new.person", PASSWORD)[1] == 200


@BOTH_DATABASES
@pytest.mark.parametrize("budget", ["full for an unchanged new password", "filled at the account lock"])
def test_password_change_verifies_the_current_password_within_the_password_work_budget(acc, monkeypatch, budget):
    """Issue 3226, review finding 5: the current password's check under the account lock takes a permit of sign-in's
    password-work budget too. A change that hashes nothing first (its new password is the current one), or whose hash
    finished before every permit was taken, is refused like a busy sign-in before any verification, and the account
    and the stored password stay as they were."""
    from apps.api import auth, identity_store
    from apps.api.services import accounts
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    before = own_account_state(acc, identity)
    verified, held = [], []
    real_lock, real_verify = accounts.lock_link_account, identity_store.AutheliaUsersFile.verify_credential

    def take_every_permit():
        while auth.PASSWORD_VERIFICATIONS.acquire(blocking=False):
            held.append(True)

    def lock_then_take_every_permit(*args, **kwargs):
        account = real_lock(*args, **kwargs)
        take_every_permit()
        return account

    def verify_and_record(*args, **kwargs):
        verified.append(True)
        return real_verify(*args, **kwargs)

    unchanged = budget == "full for an unchanged new password"
    try:
        with monkeypatch.context() as patch:
            patch.setattr(identity_store.AutheliaUsersFile, "verify_credential", verify_and_record)
            if unchanged:
                take_every_permit()
            else:
                patch.setattr(accounts, "lock_link_account", lock_then_take_every_permit)
            refused = client.post("/api/account/password", json={
                "current_password": PASSWORD, "new_password": PASSWORD if unchanged else "fresh passphrase 56"})
    finally:
        for _ in held:
            auth.PASSWORD_VERIFICATIONS.release()
    assert len(held) == 4, f"the password-work budget is not four free permits: {len(held)} taken"
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "LOGIN_RATE_LIMIT", \
        outcome("password change", "only", refused)
    assert refused.headers.get("retry-after") == "1"
    assert verified == [], "the current password was verified while every password-work permit was taken"
    assert own_account_state(acc, identity) == before
    assert sign_in(acc, "new.person", PASSWORD)[1] == 200


@BOTH_DATABASES
@pytest.mark.parametrize("failure", ["new password hash fails", "password write fails"])
def test_failed_password_change_keeps_an_older_password_hash(acc, monkeypatch, failure):
    """Issue 3226, review finding 6: the stored hash has older parameters and the current password is right. The check
    under the account lock does not upgrade that hash, so when the change then fails (its new password's hash or its
    final write) and the database rolls back, the users file still holds exactly the older hash."""
    from argon2.exceptions import HashingError
    from apps.api import identity_store
    identity = accepted(acc)
    client, _ = sign_in(acc, "new.person", PASSWORD)
    older = OLDER_HASHER.hash(PASSWORD)
    identity_store.store_for(acc.settings).set_password_hash("new.person", older)
    fresh, real_hash = "fresh passphrase 56", identity_store.hash_password

    def fail_hash(password):
        if password == fresh:
            raise HashingError("Synthetic hash failure")
        return real_hash(password)

    def fail_write(self, username, digest):
        raise identity_store.IdentityStoreError("Synthetic sign-in service write failure")

    before = own_account_state(acc, identity)
    with monkeypatch.context() as patch:
        if failure == "new password hash fails":
            patch.setattr(identity_store, "hash_password", fail_hash)
            status, code = 500, "INTERNAL_ERROR"
        else:
            patch.setattr(identity_store.AutheliaUsersFile, "set_password_hash", fail_write)
            status, code = 503, "SIGN_IN_SERVICE_UNAVAILABLE"
        refused = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": fresh})
    assert refused.status_code == status and refused.json()["error"]["code"] == code, \
        outcome("password change", "only", refused)
    assert own_account_state(acc, identity) == before
    assert users_file(acc)["new.person"]["password"] == older, "the failed change rewrote the stored password hash"


def test_legacy_first_provider_sign_in_binds_an_old_accepted_invitation(acc):
    from apps.api import oidc
    from apps.api.services import accounts
    acc.settings = Settings(environment="test", database_url=acc.settings.database_url, identity_users_file=str(acc.users),
                            oidc_issuer="https://idp.example.test")
    with transaction(acc.app.state.engine, write=True) as db:
        admin = db.get(m.Identity, acc.seed["identities"]["admin"])
        department = db.scalars(select(m.Department)).first()
        from apps.api.auth import Actor
        actor = Actor(admin.id, department.id, department.organisation_id, admin.display_name, frozenset({"admin"}), None, "test")
        from packages.contracts import schemas as s
        result = accounts.invite(db, actor, s.AccountInvite(display_name="Provider Person (test)", email="pp@example.test",
                                                            username="provider.person", roles=["staff"],
                                                            reason="Synthetic provider invitation"), acc.settings)
        token = db.info.pop("one_time_link").rsplit("/", 1)[1]
        identity_id = result["record"]["id"]
        identity = db.get(m.Identity, identity_id)
        assert identity.issuer == "local-development" and identity.subject == "provider.person"
        # Existing pre-redesign invitations retain their historical binding behavior in the legacy helper.
        identity.issuer, identity.subject = acc.settings.oidc_issuer, "pending:provider.person"
        subject = str(uuid.uuid4())
        with pytest.raises(Exception):  # not accepted yet: no binding, no access
            oidc.finish_flow(db, acc.settings, {"sub": subject, "preferred_username": "provider.person"})
    with transaction(acc.app.state.engine, write=True) as db:
        assert accounts.accept_link(db, token, PASSWORD, acc.settings, "test", password_hash=hash_password(PASSWORD)) == \
            {"accepted": True, "sign_in": "/"}
    with transaction(acc.app.state.engine, write=True) as db:
        with pytest.raises(Exception):  # only the invited username binds
            oidc.finish_flow(db, acc.settings, {"sub": subject, "preferred_username": "someone.else"})
    with transaction(acc.app.state.engine, write=True) as db:
        values = oidc.finish_flow(db, acc.settings, {"sub": subject, "preferred_username": "provider.person"})
        assert values["token"]
        assert db.get(m.Identity, identity_id).subject == subject
    with transaction(acc.app.state.engine, write=True) as db:  # later sign-ins find the bound subject directly
        assert oidc.finish_flow(db, acc.settings, {"sub": subject})["token"]


@pytest.mark.postgres
def test_invitation_and_session_limits_on_postgres(pg, tmp_path):
    acc = with_users_file(pg, tmp_path)
    token = token_of(invite(acc))
    assert anonymous(acc).post(f"/api/account-links/{token}", json={"password": PASSWORD}).status_code == 200
    assert sign_in(acc, "new.person", PASSWORD)[1] == 200
    department = acc.get("admin", "/api/me")["department"]
    acc.command("admin", "department.sessions", {"idle_minutes": 30, "max_hours": 12}, department["id"], department["revision"])
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(IntegrityError), transaction(acc.app.state.engine, write=True) as db:  # the database refuses it too
        db.execute(update(m.Department).values(session_idle_minutes=4))

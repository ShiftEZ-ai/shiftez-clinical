"""Regression tests for restricting first administrator recovery to departments without an in-app resender."""
from contextlib import closing
from datetime import timedelta
import json
import shutil
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor, _session_roles
from apps.api.db import make_engine, transaction
from apps.api.errors import Problem
from apps.api.services import access, accounts
from apps.api.services.independence import today
from apps.api.settings import Settings
from packages.contracts import schemas as s
from scripts import manage


@pytest.fixture(scope="module")
def bootstrapped_template(tmp_path_factory):
    base = tmp_path_factory.mktemp("first-admin-recovery")
    db_path = base / "install.db"
    users_path = base / "users.yml"
    users_path.write_text('{"users": {}}', encoding="utf-8")
    output_dir = base / "bootstrap"
    output_dir.mkdir(mode=0o700)
    output = output_dir / "link"
    settings = Settings(
        environment="test",
        database_url="sqlite:///" + str(db_path),
        public_origin="https://rota.test",
        identity_users_file=str(users_path),
    )
    args = SimpleNamespace(
        organisation="Organisation (test)",
        department="Department (test)",
        timezone="UTC",
        week_start=6,
        weekend=[6, 5],
        output=output,
    )
    invite = s.AccountInvite(
        username="first-admin",
        email="first-admin@example.test",
        display_name="Administrator (test)",
        roles=["admin", s.INSTALLATION_ADMIN_ROLE],
        reason="Initialize test installation",
    )
    manage.init_institution(settings, args, invite, set())
    original_link = output.read_text(encoding="utf-8").strip()
    engine = make_engine(settings.database_url, settings=settings)
    try:
        with transaction(engine) as db:
            assert db.scalar(select(m.Department.weekend_days)) == [5, 6]
            department = db.scalars(select(m.Department)).one()
            account = db.scalars(select(m.Account)).one()
            original = db.scalars(select(m.AccountLink)).one()
            return SimpleNamespace(
                db_path=db_path,
                users_path=users_path,
                original_link=original_link,
                original_link_id=original.id,
                department_id=department.id,
                organisation_id=department.organisation_id,
                first_admin_id=account.identity_id,
            )
    finally:
        engine.dispose()


@pytest.fixture
def installation(tmp_path, bootstrapped_template):
    db_path = tmp_path / "install.db"
    with closing(sqlite3.connect(bootstrapped_template.db_path)) as source, closing(sqlite3.connect(db_path)) as dest:
        source.backup(dest)
    users_path = tmp_path / "users.yml"
    shutil.copy2(bootstrapped_template.users_path, users_path)
    output_dir = tmp_path / "private"
    output_dir.mkdir(mode=0o700)
    settings = Settings(
        environment="test",
        database_url="sqlite:///" + str(db_path),
        public_origin="https://rota.test",
        identity_users_file=str(users_path),
    )
    engine = make_engine(settings.database_url, settings=settings)

    def reissue(filename, reason="Replace unusable setup link"):
        output = output_dir / filename
        manage.reissue_first_admin(settings, reason, output)
        return output

    env = SimpleNamespace(
        settings=settings,
        engine=engine,
        output_dir=output_dir,
        original_link=bootstrapped_template.original_link,
        original_link_id=bootstrapped_template.original_link_id,
        department_id=bootstrapped_template.department_id,
        organisation_id=bootstrapped_template.organisation_id,
        first_admin_id=bootstrapped_template.first_admin_id,
        reissue=reissue,
    )
    try:
        yield env
    finally:
        engine.dispose()


def add_identity(
    db,
    department_id,
    *,
    subject,
    roles=("admin",),
    issuer=accounts.LOCAL_ISSUER,
    disabled=False,
    managed=True,
    accepted=True,
    starts_on=None,
    ends_on=None,
    revoked=False,
    extra_bindings=(),
):
    day = today(db, department_id)
    row = m.Identity(
        issuer=issuer,
        subject=subject,
        display_name=f"{subject} (test)",
        disabled=disabled,
    )
    db.add(row)
    db.flush()
    if managed:
        db.add(m.Account(
            identity_id=row.id,
            username=subject,
            email=f"{subject}@example.test",
            accepted_at=m.now() if accepted else None,
        ))
    for role in roles:
        db.add(m.RoleBinding(
            department_id=department_id,
            identity_id=row.id,
            role=role,
            starts_on=starts_on if starts_on is not None else day,
            ends_on=ends_on,
            revoked=revoked,
        ))
    for binding_kwargs in extra_bindings:
        binding_department_id = binding_kwargs.get("department_id", department_id)
        rest = {key: value for key, value in binding_kwargs.items() if key != "department_id"}
        db.add(m.RoleBinding(department_id=binding_department_id, identity_id=row.id, **rest))
    db.flush()
    return row.id


def actor_for(db, department_id, identity_id):
    identity = db.get(m.Identity, identity_id)
    department = db.get(m.Department, department_id)
    roles = _session_roles(db, identity_id, department_id, m.now())
    return Actor(
        identity.id,
        department.id,
        department.organisation_id,
        identity.display_name,
        roles,
        identity.person_id,
        "test-session",
    )


def in_app_resend(installation, actor_identity_id, reason="Resend invitation in app"):
    command = s.Command(kind="account.resend", target_id=installation.first_admin_id, payload={"reason": reason})
    with transaction(installation.engine, write=True) as db:
        actor = actor_for(db, installation.department_id, actor_identity_id)
        result = accounts.account_command(db, actor, command, installation.settings)
        link_url = db.info.pop("one_time_link")
        return result, link_url


def assert_recovery_unchanged(installation, filename):
    assert not (installation.output_dir / filename).exists()
    assert list(installation.output_dir.iterdir()) == []
    with transaction(installation.engine) as db:
        links = list(db.scalars(select(m.AccountLink).where(m.AccountLink.identity_id == installation.first_admin_id)))
        assert len(links) == 1
        assert links[0].id == installation.original_link_id
        assert links[0].revoked_at is None and links[0].used_at is None
        resends = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "account.resend")))
        assert resends == []


def assert_recovery_recorded(installation, output, reason="Replace unusable setup link"):
    assert output.exists() and not (output.stat().st_mode & 0o077)
    replacement = output.read_text(encoding="utf-8").strip()
    assert replacement.startswith("https://rota.test/invite/")
    assert replacement != installation.original_link
    with transaction(installation.engine) as db:
        links = list(db.scalars(
            select(m.AccountLink)
            .where(m.AccountLink.identity_id == installation.first_admin_id)
            .order_by(m.AccountLink.seq)
        ))
        assert len(links) == 2
        original, latest = links
        assert original.id == installation.original_link_id and original.revoked_at is not None
        assert latest.revoked_at is None and latest.used_at is None
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "account.resend")).one()
        assert event.target_id == installation.first_admin_id
        assert event.reason == reason
        assert event.detail == {"link_id": latest.id, "maintenance": True}
        assert replacement.rsplit("/", 1)[1] not in json.dumps(event.detail)


def assert_in_app_resend_succeeded(installation, result, link_url):
    assert link_url.startswith("https://rota.test/invite/")
    assert link_url != installation.original_link
    with transaction(installation.engine) as db:
        links = list(db.scalars(
            select(m.AccountLink)
            .where(m.AccountLink.identity_id == installation.first_admin_id)
            .order_by(m.AccountLink.seq)
        ))
        assert len(links) == 2
        original, latest = links
        assert original.id == installation.original_link_id and original.revoked_at is not None
        assert latest.id == result["link"]["id"] and latest.revoked_at is None and latest.used_at is None


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("managed_open_ended", id="managed-open-ended-resender"),
        pytest.param("managed_time_bounded", id="managed-time-bounded-live-resender"),
        pytest.param("external_oidc", id="external-oidc-resender"),
        pytest.param("revoked_then_live", id="revoked-plus-live-resender-binding"),
        pytest.param("unprotected_target_plain_admin", id="unprotected-target-plain-admin"),
    ],
)
def test_first_admin_recovery_refuses_when_another_holder_can_resend_in_app(installation, capsys, case):
    system_role = s.PERMISSIONS["access.system_roles"][0]
    with transaction(installation.engine, write=True) as db:
        day = today(db, installation.department_id)
        if case == "managed_open_ended":
            holder_id = add_identity(
                db, installation.department_id, subject="second-admin", roles=("admin", system_role),
                managed=True, accepted=True,
            )
        elif case == "managed_time_bounded":
            holder_id = add_identity(
                db,
                installation.department_id,
                subject="temporary-admin",
                roles=("admin", system_role),
                managed=True,
                accepted=True,
                starts_on=day - timedelta(days=1),
                ends_on=day + timedelta(days=1),
            )
        elif case == "external_oidc":
            holder_id = add_identity(
                db,
                installation.department_id,
                subject="oidc-admin-subject",
                roles=("admin", system_role),
                issuer="https://idp.example.test",
                managed=False,
            )
        elif case == "revoked_then_live":
            holder_id = add_identity(
                db,
                installation.department_id,
                subject="regranted-admin",
                roles=("admin",),
                managed=True,
                accepted=True,
                revoked=True,
                extra_bindings=(
                    {"role": "admin", "starts_on": day, "ends_on": None, "revoked": False},
                    {"role": system_role, "starts_on": day, "ends_on": None, "revoked": False},
                ),
            )
        else:
            for binding in db.scalars(select(m.RoleBinding).where(
                m.RoleBinding.identity_id == installation.first_admin_id,
                m.RoleBinding.role.in_(s.EXPLICIT_ROLES),
            )):
                binding.revoked = True
            holder_id = add_identity(
                db, installation.department_id, subject="plain-admin", roles=("admin",), managed=True, accepted=True,
            )

    with pytest.raises(RuntimeError) as caught:
        installation.reissue("refused")
    message = str(caught.value)
    assert "another accepted, enabled administrator" in message
    assert "resend the invitation in the app" in message
    assert "Access page" in message
    assert capsys.readouterr().out == ""
    assert_recovery_unchanged(installation, "refused")

    # Prove the qualifying holder can actually perform in-app account.resend after CLI refusal.
    result, link_url = in_app_resend(installation, holder_id)
    assert_in_app_resend_succeeded(installation, result, link_url)


def test_plain_department_admin_without_system_roles_does_not_block_protected_first_admin_recovery(installation, capsys):
    with transaction(installation.engine, write=True) as db:
        plain_admin_id = add_identity(
            db, installation.department_id, subject="plain-admin", roles=("admin",), managed=True, accepted=True,
        )

    # Confirm the plain department admin genuinely cannot resend the protected first-admin invitation in-app.
    with pytest.raises(Problem) as forbidden:
        in_app_resend(installation, plain_admin_id)
    assert forbidden.value.status == 403 and forbidden.value.code == "FORBIDDEN"

    output = installation.reissue("recovered-with-plain-admin")
    assert capsys.readouterr().out == ""
    assert_recovery_recorded(installation, output)


@pytest.mark.parametrize("permission_roles,holder_roles,should_refuse", [
    pytest.param(("auditor",), ("admin", "operator"), False, id="changed-permission-excludes-operator"),
    pytest.param(("auditor",), ("admin", "auditor"), True, id="changed-permission-accepts-auditor"),
    pytest.param(("coordinator",), ("admin",), True, id="effective-admin-inherits-non-explicit-permission"),
])
def test_first_admin_recovery_uses_permissions_map_and_effective_roles(
    installation, monkeypatch, permission_roles, holder_roles, should_refuse
):
    monkeypatch.setitem(s.PERMISSIONS, "access.system_roles", permission_roles)
    with transaction(installation.engine, write=True) as db:
        holder_id = add_identity(
            db, installation.department_id, subject="mapped-admin", roles=holder_roles, managed=True, accepted=True,
        )

    if should_refuse:
        with pytest.raises(RuntimeError, match="resend the invitation in the app"):
            installation.reissue("mapped-refused")
        assert_recovery_unchanged(installation, "mapped-refused")
        result, link_url = in_app_resend(installation, holder_id)
        assert_in_app_resend_succeeded(installation, result, link_url)
    else:
        with pytest.raises(Problem) as forbidden:
            in_app_resend(installation, holder_id)
        assert forbidden.value.status == 403
        output = installation.reissue("mapped-recovered")
        assert_recovery_recorded(installation, output)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("sole_pending_first_admin", id="sole-pending-first-admin"),
        pytest.param("other_pending_resender", id="other-pending-resender"),
        pytest.param("other_disabled_resender", id="other-disabled-resender"),
        pytest.param("other_revoked_admin", id="other-revoked-admin"),
        pytest.param("other_future_admin", id="other-future-admin"),
        pytest.param("other_expired_admin", id="other-expired-admin"),
        pytest.param("other_revoked_system_role", id="other-revoked-system-role"),
        pytest.param("other_future_system_role", id="other-future-system-role"),
        pytest.param("other_expired_system_role", id="other-expired-system-role"),
        pytest.param("other_system_role_in_other_department", id="other-system-role-in-other-department"),
        pytest.param("other_non_admin_roles", id="other-non-admin-roles"),
        pytest.param("other_department_resender", id="other-department-resender"),
        pytest.param("system_automation_identity", id="system-automation-identity"),
    ],
)
def test_first_admin_recovery_succeeds_without_another_in_app_resender(installation, capsys, case):
    system_role = s.PERMISSIONS["access.system_roles"][0]
    with transaction(installation.engine, write=True) as db:
        day = today(db, installation.department_id)
        if case == "other_pending_resender":
            add_identity(
                db, installation.department_id, subject="pending-admin", roles=("admin", system_role),
                managed=True, accepted=False,
            )
        elif case == "other_disabled_resender":
            add_identity(
                db, installation.department_id, subject="disabled-admin", roles=("admin", system_role),
                disabled=True, managed=True, accepted=True,
            )
        elif case == "other_revoked_admin":
            add_identity(
                db, installation.department_id, subject="revoked-admin", roles=("admin",), revoked=True,
                managed=True, accepted=True,
                extra_bindings=({"role": system_role, "starts_on": day, "ends_on": None, "revoked": False},),
            )
        elif case == "other_future_admin":
            add_identity(
                db, installation.department_id, subject="future-admin", roles=("admin",),
                starts_on=day + timedelta(days=1), managed=True, accepted=True,
                extra_bindings=({"role": system_role, "starts_on": day, "ends_on": None, "revoked": False},),
            )
        elif case == "other_expired_admin":
            add_identity(
                db, installation.department_id, subject="expired-admin", roles=("admin",),
                starts_on=day - timedelta(days=2), ends_on=day, managed=True, accepted=True,
                extra_bindings=({"role": system_role, "starts_on": day, "ends_on": None, "revoked": False},),
            )
        elif case == "other_revoked_system_role":
            add_identity(
                db, installation.department_id, subject="revoked-sys-admin", roles=("admin",),
                managed=True, accepted=True,
                extra_bindings=({"role": system_role, "starts_on": day, "ends_on": None, "revoked": True},),
            )
        elif case == "other_future_system_role":
            add_identity(
                db, installation.department_id, subject="future-sys-admin", roles=("admin",),
                managed=True, accepted=True,
                extra_bindings=({"role": system_role, "starts_on": day + timedelta(days=1), "ends_on": None, "revoked": False},),
            )
        elif case == "other_expired_system_role":
            add_identity(
                db, installation.department_id, subject="expired-sys-admin", roles=("admin",),
                managed=True, accepted=True,
                extra_bindings=({"role": system_role, "starts_on": day - timedelta(days=2), "ends_on": day, "revoked": False},),
            )
        elif case == "other_system_role_in_other_department":
            other_department = m.Department(organisation_id=installation.organisation_id, name="Other department (test)")
            db.add(other_department)
            db.flush()
            add_identity(
                db, installation.department_id, subject="split-dept-admin", roles=("admin",),
                managed=True, accepted=True,
                extra_bindings=({
                    "department_id": other_department.id,
                    "role": system_role,
                    "starts_on": day,
                    "ends_on": None,
                    "revoked": False,
                },),
            )
        elif case == "other_non_admin_roles":
            non_admin_roles = tuple(role for role in s.ROLE_NAMES if role != "admin")
            add_identity(
                db, installation.department_id, subject="non-admin-holder", roles=non_admin_roles,
                managed=True, accepted=True,
            )
        elif case == "other_department_resender":
            other_department = m.Department(organisation_id=installation.organisation_id, name="Other department (test)")
            db.add(other_department)
            db.flush()
            add_identity(
                db, other_department.id, subject="foreign-dept-admin", roles=("admin", system_role),
                managed=True, accepted=True,
            )
        elif case == "system_automation_identity":
            add_identity(
                db,
                installation.department_id,
                subject="automation-principal",
                roles=("admin", system_role),
                issuer=access.SWAP_AUTOMATION_ISSUER,
                disabled=False,
                managed=False,
            )

    output = installation.reissue("recovered")
    assert capsys.readouterr().out == ""
    assert_recovery_recorded(installation, output)


def test_first_admin_recovery_preserves_unverified_bootstrap_check_before_other_resender_check(installation):
    system_role = s.PERMISSIONS["access.system_roles"][0]
    with transaction(installation.engine, write=True) as db:
        add_identity(
            db, installation.department_id, subject="second-admin", roles=("admin", system_role),
            managed=True, accepted=True,
        )
        account = db.scalar(select(m.Account).where(m.Account.identity_id == installation.first_admin_id))
        account.accepted_at = m.now()

    with pytest.raises(RuntimeError, match="No unique pending first administrator"):
        installation.reissue("already-accepted")
    assert not (installation.output_dir / "already-accepted").exists()


def test_first_admin_recovery_locks_candidate_admin_accounts_against_concurrent_acceptance(installation, monkeypatch):
    system_role = s.PERMISSIONS["access.system_roles"][0]
    with transaction(installation.engine, write=True) as db:
        other_id = add_identity(
            db, installation.department_id, subject="racing-admin", roles=("admin", system_role),
            managed=True, accepted=False,
        )

    locked_ids = []
    real_lock = accounts.lock_link_account

    def lock_with_concurrent_acceptance(db, identity_id):
        locked_ids.append(identity_id)
        if identity_id == other_id:
            # Simulate an overlapping accept_link commit completing just before recovery acquires the account lock.
            other_account = db.scalar(select(m.Account).where(m.Account.identity_id == other_id))
            other_account.accepted_at = m.now()
            db.flush()
        return real_lock(db, identity_id)

    monkeypatch.setattr(accounts, "lock_link_account", lock_with_concurrent_acceptance)
    with pytest.raises(RuntimeError, match="resend the invitation in the app"):
        installation.reissue("raced")
    assert locked_ids == [installation.first_admin_id, other_id]
    assert_recovery_unchanged(installation, "raced")


def test_other_admins_keeps_open_ended_default_for_last_admin_guard(installation):
    with transaction(installation.engine, write=True) as db:
        day = today(db, installation.department_id)
        add_identity(
            db,
            installation.department_id,
            subject="temporary-admin",
            starts_on=day - timedelta(days=1),
            ends_on=day + timedelta(days=1),
            managed=True,
            accepted=True,
        )
        assert access.other_admins(db, installation.department_id, installation.first_admin_id) is False
        assert access.other_admins(db, installation.department_id, installation.first_admin_id, permanent=False) is True

"""Opaque database sessions, explicit identity bindings and per-command authority."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
import hashlib
import hmac
import ipaddress
import logging
import secrets
from threading import BoundedSemaphore
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from argon2.exceptions import VerificationError, InvalidHashError
from sqlalchemy import and_, delete, func, inspect, null, or_, select, text, update
from sqlalchemy.orm import Session as DatabaseSession, aliased
from .models import (Account, AuditEvent, AuthLoginEvent, DefinitionHistory, Department, Identity, Membership,
                     Organisation, Person, RateLimit, RoleBinding, Session, now)
from .errors import Problem, require
from .settings import password_login_enabled
from packages.domain.time import aware
from packages.contracts.schemas import CATALOGUE_READS, EXPLICIT_ROLES, INSTALLATION_ADMIN_ROLE, PERMISSIONS, ROLE_NAMES

from . import identity_store
from .identity_store import HASHER as PASSWORDS, _DUMMY as _DUMMY_HASH
from .db import (DatabaseWriteTimeout, between_read_snapshots, current_request_parent, liveness_write,
                 lock_limit_at_most, log_row_lock_diagnostic, request_database, sqlite_no_busy_wait)
from . import session_activity
# Bound concurrent 64 MiB verification/rehash work within the API's 1 GiB memory budget.
PASSWORD_VERIFICATIONS = BoundedSemaphore(4)


def password_work_busy():
    return Problem(429, "LOGIN_RATE_LIMIT", "Too many attempts; try again later", {"retry_after": 1})


@contextmanager
def password_work():
    """Hold one permit of the shared password-work budget without waiting for it; a full budget is refused the way
    sign-in refuses it."""
    if not PASSWORD_VERIFICATIONS.acquire(blocking=False):
        raise password_work_busy()
    try:
        yield
    finally:
        PASSWORD_VERIFICATIONS.release()


def hash_within_password_budget(password):
    """Hash a new password inside the shared password-work budget, before any account lock is taken."""
    with password_work():
        return identity_store.hash_password(password)

LOGIN_ACCOUNT_BUCKET_COUNT = 1 << 16
_PASSWORD_SESSION_REFUSALS = {
    "DEPARTMENT_REQUIRED": (409, "Select a department for this session"),
    "UNPROVISIONED_IDENTITY": (403, "Your identity needs an active departmental role binding"),
    "FORBIDDEN": (403, "No access to this department"),
}
CATALOGUE_READ_ROLES = PERMISSIONS["catalogue.read"]
log = logging.getLogger("rota.auth")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class Actor:
    identity_id: str
    department_id: str
    organisation_id: str
    display_name: str
    roles: frozenset[str]
    person_id: str | None
    session_id: str
    agent_grant_id: str | None = None
    is_test: bool = False

    def permits(self, *roles: str) -> bool:
        return bool(self.roles.intersection(roles))


def require_role(actor: Actor, *roles: str) -> None:
    require(actor.permits(*roles), "FORBIDDEN", "Your current role does not permit this action", 403)


def require_catalogue_read(actor: Actor, kind: str | None = None) -> None:
    if kind == "rotations" and actor.permits("staff"):
        return
    if kind is None:
        require_permission(actor, 'catalogue.read')
    else:
        require(can_read_catalogue(actor, kind), "FORBIDDEN", "Your current role does not permit this action", 403)


def require_permission(actor: Actor, name: str) -> None:
    require_role(actor, *PERMISSIONS[name])


def can_read_rules(actor: Actor) -> bool:
    return actor.permits(*PERMISSIONS['rules.read'])


def can_read_catalogue(actor: Actor, kind: str) -> bool:
    permission = CATALOGUE_READS[kind]['permission']
    return can_read_rules(actor) if permission == 'rules.read' else actor.permits(*PERMISSIONS[permission])


def _local_today(db, department_id):
    department = db.get(Department, department_id)
    if department is None:
        return None
    organisation = current_request_parent(db, Organisation, department.organisation_id)
    return now().astimezone(ZoneInfo(organisation.timezone)).date()


def _effective(roles):
    # Admin inherits department powers; installation and audit roles require explicit bindings.
    roles = frozenset(roles)
    return roles | (set(ROLE_NAMES) - EXPLICIT_ROLES) if "admin" in roles else roles


effective_roles = _effective  # the same inheritance for a role set that is not one person's bindings


def _live(binding, today):
    return not binding.revoked and binding.starts_on <= today and (binding.ends_on is None or today < binding.ends_on)


def _installation_admin_grants():
    return select(RoleBinding.starts_on, RoleBinding.ends_on, RoleBinding.revoked, Organisation.timezone).join_from(RoleBinding,
        Department, Department.id == RoleBinding.department_id).join(
        Organisation, Organisation.id == Department.organisation_id).join(
        Identity, Identity.id == RoleBinding.identity_id).outerjoin(
        Account, Account.identity_id == Identity.id).where(
        RoleBinding.role == INSTALLATION_ADMIN_ROLE, RoleBinding.revoked.is_(False), Identity.disabled.is_(False),
        or_(Account.id.is_(None), Account.accepted_at.is_not(None)))


def _live_installation_grant(binding, timezone, moment):
    return _live(binding, moment.astimezone(ZoneInfo(timezone)).date())


def has_installation_admin(db, identity_id=None, *, organisation_id=None, excluding_binding_id=None,
                           excluding_identities=(), permanent=False):
    """Check grants on each binding's local day, optionally within one organisation."""
    query = _installation_admin_grants()
    if identity_id is not None:
        query = query.where(RoleBinding.identity_id == identity_id)
    if organisation_id is not None:
        query = query.where(Department.organisation_id == organisation_id)
    if excluding_binding_id is not None:
        query = query.where(RoleBinding.id != excluding_binding_id)
    if excluding_identities:
        query = query.where(RoleBinding.identity_id.not_in(excluding_identities))
    if permanent:
        query = query.where(RoleBinding.ends_on.is_(None))
    moment = now()
    with db.execute(query.execution_options(stream_results=True)) as rows:
        return any(_live_installation_grant(row, row.timezone, moment) for row in rows)


def _department_grants(department_id, identity_id=None):
    query = select(RoleBinding).where(RoleBinding.department_id == department_id)
    return query if identity_id is None else query.where(RoleBinding.identity_id == identity_id)


def role_bindings(db, department_id, identity_id=None):
    """Load dated grants once; a window can evaluate them on several dates."""
    # READ COMMITTED readers must still see a revocation committed after authentication.
    memo = db.info.get('_request_authority')
    key = (RoleBinding, department_id, identity_id)
    query = _department_grants(department_id, identity_id)
    if memo is None or not db.autoflush or db.new or db.dirty or db.deleted:
        return list(db.scalars(query))
    if key not in memo:
        memo[key] = tuple(db.scalars(query))
    return list(memo[key])


def held_roles(db, identity_id: str, department_id: str, *, day=None, bindings=None) -> frozenset[str]:
    """The roles granted on a date, defaulting to today (without administrator inheritance)."""
    day = _local_today(db, department_id) if day is None else day
    if day is None:
        return frozenset()
    bindings = role_bindings(db, department_id, identity_id) if bindings is None else bindings
    return frozenset(b.role for b in bindings if b.department_id == department_id and b.identity_id == identity_id and _live(b, day))


def current_roles(db, identity_id: str, department_id: str) -> frozenset[str]:
    """Granted roles plus an administrator's department powers."""
    return _effective(held_roles(db, identity_id, department_id))


def _session_roles(db, identity_id, department_id, moment):
    # Both reads use the identity index and share one database snapshot.
    department = _department_grants(department_id, identity_id).add_columns(null().label('timezone'))
    installation = _installation_admin_grants().where(RoleBinding.identity_id == identity_id).with_only_columns(
        RoleBinding, Organisation.timezone)
    grants = department.union_all(installation).subquery()
    rows = db.execute(select(aliased(RoleBinding, grants), grants.c.timezone)).all()
    bindings = tuple(binding for binding, zone in rows if zone is None)
    memo = db.info.get('_request_authority')
    if memo is not None and db.autoflush and not (db.new or db.dirty or db.deleted):
        memo[RoleBinding, department_id, identity_id] = bindings
    roles = held_roles(db, identity_id, department_id, bindings=bindings)
    if not roles:
        return roles
    roles -= {INSTALLATION_ADMIN_ROLE}
    if any(_live_installation_grant(binding, zone, moment) for binding, zone in rows if zone is not None):
        roles |= {INSTALLATION_ADMIN_ROLE}
    return _effective(roles)


def agent_roles(db, identity_id, department, moment):
    """Agents use active department roles and their usual inheritance."""
    from packages.contracts.schemas import SYSTEM_ROLES
    day = moment.astimezone(ZoneInfo(db.get(Organisation, department.organisation_id).timezone)).date()
    return _effective(held_roles(db, identity_id, department.id, day=day)) - {*SYSTEM_ROLES, INSTALLATION_ADMIN_ROLE}


def build_agent_actor(db, identity, department, moment, grant_id):
    roles = agent_roles(db, identity.id, department, moment)
    require(bool(roles), "FORBIDDEN", "No active access binding for this department", 403)
    from .services.test_classification import is_test_identity
    actor = Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                  roles, identity.person_id, "", agent_grant_id=grant_id, is_test=is_test_identity(identity, db))
    from .services import workspace_access  # registers the shared graph visibility policy
    from .db import bind_organisation
    bind_organisation(db, actor.organisation_id)
    db.info['workspace_actor'] = actor
    return actor


def department_roles(db, department_id: str, effective: bool = True, *, day=None, bindings=None) -> dict[str, frozenset[str]]:
    """Everyone's roles on a date in one query, defaulting to current department access."""
    day = _local_today(db, department_id) if day is None else day
    if day is None:
        return {}
    held: dict[str, set[str]] = {}
    bindings = role_bindings(db, department_id) if bindings is None else bindings
    for b in bindings:
        if b.department_id == department_id and _live(b, day):
            held.setdefault(b.identity_id, set()).add(b.role)
    return {identity: _effective(roles) if effective else frozenset(roles) for identity, roles in held.items()}


def roles_of(db, department_id: str, identity_ids, *, day=None) -> dict[str, frozenset[str]]:
    """department_roles for named identities only: one indexed read, not the whole department."""
    ids = list(identity_ids)
    if not ids:
        return {}
    bindings = list(db.scalars(_department_grants(department_id).where(RoleBinding.identity_id.in_(ids))))
    return department_roles(db, department_id, day=day, bindings=bindings)


def _session_lookup(db, token_hash):
    marks = session_activity.table(db.connection())
    return (select(Session, Department, Identity, marks.c.policy_revision, marks.c.last_active_at, marks.c.expires_at)
            .join(Department, Department.id == Session.department_id)
            .outerjoin(Identity, Identity.id == Session.identity_id)
            .outerjoin(marks, marks.c.session_id == Session.id).where(Session.token_hash == token_hash)
            .execution_options(populate_existing=True))


SESSION_EXPIRED_MESSAGE = "Your session has expired or was revoked; sign in again"


class SessionExpired(Problem):
    def __init__(self, message):
        super().__init__(401, "SESSION_EXPIRED", message)


class _IdleExpired(SessionExpired):
    def __init__(self, session, message):
        super().__init__(message)
        self.department_id, self.session_id = session.department_id, session.id


def _check_deadline(session, state, limits, moment, message=SESSION_EXPIRED_MESSAGE):
    if session_active(state, moment, limits):
        return
    absolute = session_expiry(aware(session.created_at), moment, None, limits[1])
    if not session.revoked and not session.remember_me and (absolute is None or absolute > moment):
        raise _IdleExpired(session, message)
    raise SessionExpired(message)


def _authorize_session(db, token, csrf, write, settings):
    require(bool(token), "AUTH_REQUIRED", "Sign in to continue", 401)
    result = db.execute(_session_lookup(db, digest(token))).first()
    moment = now()
    require(result is not None and not result.Session.revoked,
            "SESSION_EXPIRED", SESSION_EXPIRED_MESSAGE, 401)
    session, department = result.Session, result.Department
    limits = session_limits(department, settings)
    state = _session_with_activity(db, session, result, department.revision)
    _check_deadline(session, state, limits, moment)
    identity = result.Identity
    require(identity is not None and not identity.disabled, "ACCESS_REVOKED", "Access has been revoked", 401)
    if write:
        require(bool(csrf) and secrets.compare_digest(session.csrf_hash, digest(csrf)),
                "CSRF_FAILED", "Refresh your session before saving", 403)
    roles = _session_roles(db, identity.id, session.department_id, moment)
    require(bool(roles), "FORBIDDEN", "No active access binding for this department", 403)
    from .services.test_classification import is_test_identity
    actor = Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                  roles, identity.person_id, session.id,
                  is_test=settings.publish_test_people_only and is_test_identity(identity, db))
    return actor, department, state, limits


def _lock_idle_check(connection, department_id, session_id):
    # A fixed snapshot may predate a mark that just committed. It cannot establish terminal expiry.
    if connection.dialect.name == 'postgresql' and connection.get_isolation_level() in {'REPEATABLE READ', 'SERIALIZABLE'}:
        raise DatabaseWriteTimeout()
    session_activity.lock_idle_check(connection, department_id, session_id)


def _response_authority(db, token, csrf, write, settings):
    try:
        return _authorize_session(db, token, csrf, write, settings)
    except _IdleExpired as expired:
        department_id, session_id = expired.department_id, expired.session_id
        if not db.info.get('_restart_auth_read'):
            _lock_idle_check(db.connection(), department_id, session_id)
            return _authorize_session(db, token, csrf, write, settings)

        def confirm(connection):
            _lock_idle_check(connection, department_id, session_id)
            with DatabaseSession(bind=connection) as check:
                _authorize_session(check, token, csrf, write, settings)

        between_read_snapshots(db, confirm)
        db.expire_all()
        try:
            return _authorize_session(db, token, csrf, write, settings)
        except _IdleExpired:
            raise DatabaseWriteTimeout() from None


def _admit_activity(connection, expected, token, csrf, write, settings, arrived):
    session_activity.lock_admission(connection, expected.department_id, expected.session_id)
    with DatabaseSession(bind=connection) as db:
        actor, department, state, limits = _authorize_session(db, token, csrf, write, settings)
        require(actor.session_id == expected.session_id and actor.department_id == expected.department_id,
                "SESSION_EXPIRED", SESSION_EXPIRED_MESSAGE, 401)
        policy = session_activity.current_policy(db, department.id, department.revision)
        require(session_active(state, now(), limits),
                "SESSION_EXPIRED", SESSION_EXPIRED_MESSAGE, 401)
        if values := _activity_values(state, arrived, limits):
            session_activity.publish(connection, actor.session_id, policy, arrived,
                                     None if values['expiry_unlimited'] else values['expires_at'])
            return partial(_fold_session_activity, actor.session_id, arrived, policy, settings)
        return None


def authenticate(db, token: str | None, csrf: str | None = None, write: bool = False, *, settings=None,
                 expected_session_id: str | None = None) -> Actor:
    if settings is None:
        from .settings import Settings
        settings = Settings.from_env()
    actor, _, state, limits = _response_authority(db, token, csrf, write, settings)
    # A stale tab must not record activity for the session that replaced its own.
    require(expected_session_id is None or expected_session_id == actor.session_id,
            "SESSION_EXPIRED", "Your session has ended; sign in again", 401)
    request_db = request_database.get()
    if request_db is not None and request_db.activity_at is not None and db.info.get('_restart_auth_read'):
        arrived = request_db.activity_at
        request_db.activity_at = None
        if _activity_values(state, arrived, limits):
            fold = between_read_snapshots(db, lambda connection: _admit_activity(
                connection, actor, token, csrf, write, settings, arrived))
            db.expire_all()
            # Bind handler permissions to the snapshot that supplies its response.
            actor, _, _, _ = _response_authority(db, token, csrf, write, settings)
            if fold is not None:
                db.info['_session_activity'] = fold
    from .services import workspace_access  # registers the shared graph visibility policy
    from .db import bind_organisation
    bind_organisation(db, actor.organisation_id)
    db.info['workspace_actor'] = actor
    return actor


def device_label(user_agent: str | None) -> str | None:
    """Keep only fixed family labels: no browser versions, raw UA or device fingerprint."""
    if not user_agent:
        return None
    agent = user_agent[:1024].casefold()
    browser = next((name for tokens, name in (
        (("edg/", "edga/", "edgios/"), "Edge"), (("opr/", "opios/"), "Opera"),
        (("firefox/", "fxios/"), "Firefox"), (("chrome/", "crios/"), "Chrome"),
        (("safari/",), "Safari")) if any(token in agent for token in tokens)), "Unknown browser")
    os = next((name for tokens, name in (
        (("iphone", "ipad", "ipod"), "iOS"), (("android",), "Android"),
        (("windows",), "Windows"), (("macintosh", "mac os"), "macOS"),
        (("linux",), "Linux")) if any(token in agent for token in tokens)), "Unknown OS")
    form = "Tablet" if "ipad" in agent or ("android" in agent and "mobile" not in agent) else \
        "Phone" if any(token in agent for token in ("mobile", "iphone", "ipod")) else "Desktop"
    return f"{browser} / {os} / {form}"


def network_label(peer: str | None) -> str | None:
    """Describe the connection peer, without storing an address or trusting forwarded headers."""
    try:
        address = ipaddress.ip_address(peer or "")
    except ValueError:
        return None
    if address.is_loopback:
        return "Local network"
    if address.is_private:
        return "Private network"
    return "Public network" if address.is_global else "Other network"


SESSION_EVENT_REASONS = {"auth.sign_in": "Signed in", "auth.sign_out": "Signed out",
                         "auth.session_revoke": "Session revoked"}
SESSION_COOKIE_MAX_AGE_SECONDS = 400 * 24 * 3600  # Browser transport ceiling; server idle/absolute limits remain authoritative.


def session_cookie_max_age(deadline):
    """Sign-in/refresh cookies follow the absolute cap, independently of the server's sliding idle deadline."""
    return SESSION_COOKIE_MAX_AGE_SECONDS if deadline is None else max(
        0, min(SESSION_COOKIE_MAX_AGE_SECONDS, int((aware(deadline) - now()).total_seconds())))


def session_event(db, session, person_id, action, *, actor_id=None, correlation_id=None):
    """Persist only a database session reference and fixed labels, independently of session pruning."""
    db.add(AuditEvent(department_id=session.department_id, actor_id=actor_id or session.identity_id,
                      action=action, target_id=session.id,
                      reason=SESSION_EVENT_REASONS[action],
                      detail={"person_id": person_id, "identity_id": session.identity_id, "session_id": session.id,
                              "device_label": session.device_label, "network_label": session.network_label,
                              **({"method": session.auth_method} if action == "auth.sign_in" and session.auth_method else {})},
                      correlation_id=correlation_id or db.info.get("correlation_id") or "session"))


def allowed_departments(db, identity: Identity):
    require(not identity.disabled, "INVALID_LOGIN", "Unable to sign in with these credentials", 401)
    # Resolve all dated grants in one joined read. The previous loop called
    # current_roles for every department, which re-read the department,
    # organisation and bindings on every successful sign-in.
    moment = now()
    grants = db.execute(select(RoleBinding.department_id, RoleBinding.role, RoleBinding.starts_on,
                               RoleBinding.ends_on, RoleBinding.revoked, Organisation.timezone)
                        .join(Department, Department.id == RoleBinding.department_id)
                        .join(Organisation, Organisation.id == Department.organisation_id)
                        .where(RoleBinding.identity_id == identity.id)).all()
    held: dict[str, set[str]] = {}
    for department_id, role, starts_on, ends_on, revoked, timezone in grants:
        day = moment.astimezone(ZoneInfo(timezone)).date()
        if not revoked and starts_on <= day and (ends_on is None or day < ends_on):
            held.setdefault(department_id, set()).add(role)
    allowed = sorted(department_id for department_id, roles in held.items() if _effective(roles))
    require(bool(allowed), "UNPROVISIONED_IDENTITY", "Your identity needs an active departmental role binding", 403)
    return allowed


def issue_session(db, identity: Identity, department_id: str | None, settings, *, user_agent=None, peer=None,
                  correlation_id=None, id_token=None, method="oidc", remember_me=False):
    allowed = allowed_departments(db, identity)
    if department_id is None:
        names = dict(db.execute(select(Department.id, Department.name).where(Department.id.in_(allowed))).all())
        require(len(allowed) == 1, "DEPARTMENT_REQUIRED", "Select a department for this session", 409,
                {"departments": [{"id": d, "name": names[d]} for d in allowed]})
        department_id = allowed[0]
    require(department_id in allowed, "FORBIDDEN", "No access to this department", 403)
    token, csrf = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    idle, hours = session_limits(db.get(Department, department_id), settings)
    if remember_me:
        from .services.auth_configuration import current
        idle, hours = None, current(db, settings).remember_me_days * 24
    moment = now()
    deadline = session_expiry(moment, moment, idle, hours)
    cookie_deadline = session_expiry(moment, moment, None, hours)
    session = Session(identity_id=identity.id, department_id=department_id, created_at=moment,
                      token_hash=digest(token), csrf_hash=digest(csrf),
                      expires_at=deadline or moment, expiry_unlimited=deadline is None,
                      last_active_at=moment, device_label=device_label(user_agent), network_label=network_label(peer),
                      auth_method=method, remember_me=remember_me)
    identity.last_sign_in_at = moment
    db.add(session)
    db.flush()
    session_event(db, session, identity.person_id, "auth.sign_in", correlation_id=correlation_id)
    return {"token": token, "csrf": csrf, "expires_at": deadline.isoformat() if deadline else None, "session_id": session.id,
            "cookie_expires_at": cookie_deadline.isoformat() if cookie_deadline else None}


def session_expiry(created_at, moment, idle, hours):
    """Use only finite limits. None means genuinely no deadline, never a distant date sentinel."""
    latest = aware(datetime.max)
    deadlines = []
    if hours is not None:
        deadlines.append(created_at + min(timedelta(hours=hours), latest - created_at))
    if idle is not None:
        deadlines.append(moment + min(timedelta(minutes=idle), latest - moment))
    return min(deadlines) if deadlines else None


def session_limits(department, settings) -> tuple[int | None, int | None]:
    """Effective finite limits; NULL duration fields still inherit legacy deployment values."""
    idle = None if department.session_idle_unlimited else (
        department.session_idle_minutes if department.session_idle_minutes is not None else settings.session_idle_minutes)
    hours = None if department.session_max_unlimited else (
        department.session_max_hours if department.session_max_hours is not None else settings.session_hours)
    return idle, hours


def session_deadline(session, limits=None):
    """Pure read: combine stored state and current policy without recording activity."""
    deadlines = [] if session.expiry_unlimited else [aware(session.expires_at)]
    if limits is not None and not session.remember_me:
        current = session_expiry(aware(session.created_at), aware(session.last_active_at or session.created_at), *limits)
        if current is not None:
            deadlines.append(current)
    return min(deadlines) if deadlines else None


def session_active(session, moment=None, limits=None):
    deadline = session_deadline(session, limits)
    return not session.revoked and (deadline is None or deadline > (moment or now()))


def pending_activity_clause(db, moment):
    marks = session_activity.table(db.connection())
    return select(marks.c.session_id).where(marks.c.session_id == Session.id,
        marks.c.last_active_at > func.coalesce(Session.last_active_at, Session.created_at),
        or_(marks.c.expires_at.is_(None), marks.c.expires_at > moment),
        ~_session_policy_changed(Session.department_id, marks.c.policy_revision)).correlate(Session).exists()


def live_session_clause(moment=None, *, db=None):
    moment = moment or now()
    live = or_(Session.expiry_unlimited.is_(True), Session.expires_at > moment)
    if db is not None:
        live = or_(live, pending_activity_clause(db, moment))
    return and_(Session.revoked.is_(False), live)


def revoke_session_installations(db, session_id, reason='authorizing_session_revoked'):
    from . import models as m
    from .services.pwa import revoke_installation
    for installation in db.scalars(select(m.PushInstallation).where(
            m.PushInstallation.session_id == session_id, m.PushInstallation.state == 'enabled')):
        revoke_installation(db, installation, reason)


def revoke_session(session, *, cleanup=True):
    session.revoked, session.revision = True, session.revision + 1
    session.oidc_id_token = None
    if session.expiry_unlimited:
        session.expiry_unlimited, session.expires_at = False, now()
    state = inspect(session, raiseerr=False)
    db = state.session if state is not None else None
    if cleanup and db is not None:
        revoke_session_installations(db, session.id)


def reconcile_session_limits(db, department_id, previous, current):
    """Apply a policy transition atomically, anchored to actual activity, preserving ended sessions."""
    if db.info.get('_locked_session_policy') != department_id:
        session_activity.lock_policy(db.connection(), department_id, changing=True)
    moment = now()
    rows = db.scalars(select(Session).where(Session.department_id == department_id, live_session_clause(moment, db=db))
                      .with_for_update())
    for session in rows:
        state = session_activity_state(db, session)
        prior = session_deadline(state, previous)
        # A session already ended under the previous policy cannot gain access through a later toggle or Undo.
        deadline = prior if session.remember_me or (prior is not None and prior <= moment) else session_expiry(
            aware(session.created_at), aware(state.last_active_at or session.created_at), *current)
        session.last_active_at = state.last_active_at
        session.expiry_unlimited = deadline is None
        if deadline is not None:
            session.expires_at = deadline
        # Also invalidates a refresh read before this transition, even if the resulting deadline is identical.
        session.revision += 1


def _session_activity_lookup():
    return (select(Session.id, Session.created_at, Session.expires_at, Session.expiry_unlimited, Session.remember_me,
                   Session.last_active_at, Session.revoked, Session.revision, Session.department_id,
                   Department.revision.label("department_revision"), Department.session_idle_minutes,
                   Department.session_max_hours, Department.session_idle_unlimited, Department.session_max_unlimited)
            .join(Department, Department.id == Session.department_id)
            .where(Session.revoked.is_(False)))


def _session_policy_changed(department_id, since_revision, through_revision=None):
    history = select(DefinitionHistory.id).where(
        *session_activity.policy_history(department_id), DefinitionHistory.object_revision > since_revision)
    if through_revision is not None:
        history = history.where(DefinitionHistory.object_revision <= through_revision)
    return history.correlate_except(DefinitionHistory).exists()


def session_activity_state(db, session, department_revision=None):
    if session.revoked:
        return session
    return _session_with_activity(db, session, session_activity.load(db.connection(), session.id), department_revision)


def require_live_session(db, session, settings, message=SESSION_EXPIRED_MESSAGE):
    def current():
        department = db.get(Department, session.department_id, populate_existing=True)
        limits = session_limits(department, settings)
        state = session_activity_state(db, session, department.revision)
        _check_deadline(session, state, limits, now(), message)
        return state, limits

    try:
        return current()
    except _IdleExpired as expired:
        _lock_idle_check(db.connection(), expired.department_id, expired.session_id)
        session = db.get(Session, expired.session_id, populate_existing=True)
        if session is None:
            raise SessionExpired(message)
        return current()


def sessions_with_activity(db, query, department):
    """Resolve one department's device page with one policy-history lookup."""
    marks = session_activity.table(db.connection())
    policy = session_activity.current_policy(db, department.id, department.revision)
    rows = db.execute(query.outerjoin(marks, marks.c.session_id == Session.id)
                      .add_columns(marks.c.policy_revision, marks.c.last_active_at, marks.c.expires_at))
    return [(row.Session, _session_with_activity(db, row.Session, row, department.revision, policy=policy))
            for row in rows]


def _session_with_activity(db, session, mark, department_revision, *, policy=None):
    if session.revoked or mark is None or mark.last_active_at is None or aware(mark.last_active_at) <= aware(
            session.last_active_at or session.created_at):
        return session
    if department_revision is not None and mark.policy_revision > department_revision:
        return session
    if policy is not None:
        if mark.policy_revision < policy:
            return session
    elif department_revision != mark.policy_revision and db.scalar(select(
            _session_policy_changed(session.department_id, mark.policy_revision, department_revision))):
        return session
    return SimpleNamespace(created_at=session.created_at, revoked=False, remember_me=session.remember_me,
                           expires_at=mark.expires_at or session.expires_at, expiry_unlimited=mark.expires_at is None,
                           last_active_at=mark.last_active_at)


def _activity_values(row, moment, limits):
    if row.last_active_at is not None and aware(row.last_active_at) > moment:
        return None
    slid = (None if row.expiry_unlimited else aware(row.expires_at)) if row.remember_me else session_expiry(
        aware(row.created_at), moment, *limits)
    minute = timedelta(minutes=1)
    if ((slid is None) != row.expiry_unlimited or (slid is not None and abs(slid - aware(row.expires_at)) >= minute)
        or row.last_active_at is None or moment - aware(row.last_active_at) >= minute):
        return dict(expires_at=slid if slid is not None else row.expires_at,
                    expiry_unlimited=slid is None, last_active_at=moment)
    return None


def _fold_session_activity(session_id, arrived, policy_revision, settings, connection):
    if connection.dialect.name != 'postgresql':
        with sqlite_no_busy_wait(connection):
            connection.exec_driver_sql('BEGIN IMMEDIATE')
        return _fold_locked_activity(session_id, arrived, policy_revision, settings, connection)
    # A fold never waits for a lock, also when a request deadline sets its limits again before each statement.
    with lock_limit_at_most(connection, 1):
        # Lock first so the policy read uses a fresh snapshot after any concurrent refresh or policy change.
        if connection.scalar(select(Session.id).where(Session.id == session_id)
                             .with_for_update(skip_locked=True)) is None:
            return
        return _fold_locked_activity(session_id, arrived, policy_revision, settings, connection)


def _fold_locked_activity(session_id, arrived, policy_revision, settings, connection):
    # Token rotation changes credentials and revision. Accepted activity belongs to the session.
    row = connection.execute(_session_activity_lookup().where(Session.id == session_id)).first()
    if row is None or session_activity.current_policy(connection, row.department_id) != policy_revision:
        return
    limits = session_limits(row, settings)
    values = _activity_values(row, arrived, limits)
    if values and (values['expiry_unlimited'] or values['expires_at'] > now()):
        connection.execute(update(Session).where(Session.id == session_id).values(**values))


def prepare_session_reads(db):
    # Empty cannot be a SHA-256 token digest. These reads prime SQL shapes without resolving an identity.
    db.execute(_session_lookup(db, "")).close()
    db.connection().execute(_session_activity_lookup().where(Session.id == "")).close()
    session_activity.load(db.connection(), "")


def keep_alive(engine, token: str | None, settings, *, moment: datetime | None = None, authorize=None) -> None:
    """Record foreground activity at most once a minute. Never revive ended sessions or overwrite a policy change."""
    if not token:
        return
    try:
        moment = now() if moment is None else moment
        with engine.begin() as conn:
            row = conn.execute(_session_activity_lookup().where(Session.token_hash == digest(token))).first()
            if row is None:
                return
            limits = session_limits(row, settings)
            if not session_active(row, max(moment, now()), limits):
                return
            if values := _activity_values(row, moment, limits):
                same_policy = ~_session_policy_changed(row.department_id, row.department_revision)
                if authorize is not None:
                    # Check the same identity, CSRF and role rules as the endpoint without a second checkout.
                    with DatabaseSession(bind=conn) as db:
                        authorize(db)
                    if conn.dialect.name == 'postgresql':
                        lockable = select(Session.id).where(Session.id == row.id).with_for_update(skip_locked=True)
                        if conn.scalar(lockable) is None:
                            return
                current = max(moment, now())
                if not session_active(row, current, limits):
                    return
                statement = update(Session).where(
                    Session.id == row.id, live_session_clause(current), same_policy, Session.revision == row.revision,
                    Session.expiry_unlimited == row.expiry_unlimited, Session.expires_at == row.expires_at,
                    Session.last_active_at.is_(None) if row.last_active_at is None else Session.last_active_at == row.last_active_at
                ).values(**values)
                if authorize is not None and conn.dialect.name == 'sqlite':
                    with sqlite_no_busy_wait(conn):
                        conn.execute(statement)
                else:
                    conn.execute(statement)
    except Problem:
        # The endpoint reports any sign-in refusal from its own authentication check.
        return
    except Exception as exc:
        log.warning('session_liveness_write_skipped', extra={'error_code': type(exc).__name__})


def purpose_key(settings, purpose: bytes) -> bytes:
    from .data_crypto import data_key_from_secret
    key = data_key_from_secret(settings.fmuc_data_key)
    if key is None:
        require(settings.environment in {"development", "test"}, "LOGIN_UNCONFIGURED",
                "Sign-in is unavailable; contact the administrator", 503)
        # Development/test keys stay stable across workers/restarts without a deployment secret.
        key = b"fmuc:signin-account-buckets:public:v1"
    return hmac.digest(key, purpose, "sha256")


def login_digest(value: str, settings) -> str:
    """Keyed hash of a sign-in account name or client address: both are low in entropy, so a plain hash reverses."""
    return hmac.new(purpose_key(settings, b"signin-event-and-limit-keys:v1"), value.encode(), "sha256").hexdigest()


def login_keys(username, peer, settings):
    account = username.strip().casefold()
    return (login_digest("account:" + account, settings), login_digest("peer:" + peer, settings),
            login_digest(f"pair:{len(account)}:{account}{peer}", settings))


def login_account_bucket_keys(identifier, settings):
    """Fixed storage and shared admission for colliding known or unknown identifiers."""
    key = purpose_key(settings, b"fmuc:signin-account-buckets")
    bucket = int.from_bytes(hmac.digest(key, identifier.casefold().encode(), "sha256"), "big") % LOGIN_ACCOUNT_BUCKET_COUNT
    return digest(f"login-account-consecutive-bucket:{bucket}"), digest(f"login-account-delay-bucket:{bucket}")


def _login_deadline(moment, duration):
    return moment + min(duration, aware(datetime.max) - moment)


def login_event(db, keys, outcome, correlation_id, session_id=None, *, window, known_identity=False,
                record_each=False):
    if outcome != "success":
        from .rate_limit import hit
        # Untrusted input shares outcome counters; callers can request one retained row per attempt.
        account_outcome = outcome in _PASSWORD_SESSION_REFUSALS or outcome in {"INVALID_LOGIN", "SIGN_IN_BUSY"}
        subject = keys[0] if known_identity and account_outcome else "rejected"
        hits, _ = hit(db.connection(), "login-audit:" + outcome, subject, window, now())
        if hits != 1 and not record_each:
            return
    db.add(AuthLoginEvent(account_hash=keys[0], peer_hash=keys[1], outcome=outcome,
                          correlation_id=correlation_id or "login", session_id=session_id))


def resolve_identifier(db, identifier, settings, *, institutional_issuer=None):
    """Indexed aliases, with provider subjects considered only for explicit institutional routing."""
    normalized = identifier.strip().casefold()
    matches = db.execute(select(Account, Identity).outerjoin(Identity, Identity.id == Account.identity_id)
                         .where(or_(Account.username_normalized == normalized, Account.email_normalized == normalized))
                         .limit(2)).all()
    issuers = ["local-development"] if settings.environment != "production" else []
    if institutional_issuer:
        issuers.append(institutional_issuer)
    identities = list(db.scalars(select(Identity).where(Identity.issuer.in_(issuers),
                                                       Identity.subject_normalized == normalized).limit(2)))
    if matches:
        return matches[0] if len(matches) == 1 else (None, None)
    return None, identities[0] if len(identities) == 1 else None


def _login_identity(db, data, settings):
    return resolve_identifier(db, data.username, settings)


def identifier_method(engine, identifier, peer, settings):
    from .db import transaction
    from .rate_limit import enforce
    from .services import auth_configuration
    enforce(engine, "login-identify", [login_digest("peer:" + peer, settings)], settings.password_login_address_limit,
            settings.password_login_window_seconds, "Too many attempts; try again later")
    with transaction(engine) as db:
        config = auth_configuration.current(db, settings)
        _, identity = resolve_identifier(db, identifier, settings,
            institutional_issuer=config.issuer if config.institutional_enabled and config.mode != "password_only" else None)
        # Unknown names do the same queries/file read; only a configured binding selects the provider.
        local_admin = auth_configuration.local_password_admin(db, identity, settings)
        grants = db.execute(select(RoleBinding, Organisation.timezone)
            .join(Department, Department.id == RoleBinding.department_id)
            .join(Organisation, Organisation.id == Department.organisation_id)
            .where(RoleBinding.identity_id == (identity.id if identity else ""))).all()
        active = any(_live(binding, now().astimezone(ZoneInfo(zone)).date()) for binding, zone in grants)
        bound = any(item.identity_id == (identity.id if identity else None) and item.issuer == config.issuer
                    for item in config.institutional_bindings)
        institutional = (identity is not None and not identity.disabled and active and not local_admin and bound
                         and config.institutional_enabled and config.mode != "password_only")
        return {"method": "institutional" if institutional else "password"}


def _credential_state(account, identity):
    return (None if account is None else (account.id, account.identity_id, account.username, account.email, account.accepted_at,
                                          account.password_changed_at, account.revision),
            None if identity is None else (identity.id, identity.issuer, identity.subject, identity.password_hash,
                                           identity.disabled, identity.person_id, identity.revision))


def _lock_login(db, keys):
    """Serialize overlapping admission scopes across workers, independently of rota writes."""
    if db.get_bind().dialect.name == 'postgresql':
        for key in sorted({int.from_bytes(hashlib.sha256(('password-login:' + key).encode()).digest()[:8],
                                         'big', signed=True) for key in keys}):
            db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': key})


def password_login(engine, data, peer: str, settings, *, user_agent=None, correlation_id=None, previous_token=None):
    from .identity_store import IdentityStoreError, store_for
    from .rate_limit import counter_key, hit
    from .services import auth_configuration
    window, moment = settings.password_login_window_seconds, now()
    progressive = settings.password_login_progressive_delay
    keys, limits, delay_key, account_delay_key, consecutive_key = None, None, None, None, None
    reserved_pair_deadline = reserved_account_deadline = reserved_consecutive_stamp = None
    verification_reserved = False
    refusal = "Too many attempts from this connection; try again shortly" if progressive else "Too many attempts; try again later"

    def reserve(db):
        nonlocal keys, limits, delay_key, account_delay_key, consecutive_key, moment
        nonlocal reserved_pair_deadline, reserved_account_deadline, reserved_consecutive_stamp, verification_reserved
        account, identity = _login_identity(db, data, settings)
        username = account.username if account else identity.subject if identity else data.username
        keys = login_keys(username, peer, settings)
        bucket_keys = login_account_bucket_keys(username, settings) if progressive and password_login_enabled(settings) else ()
        _lock_login(db, (*keys, *bucket_keys))
        limits = (("login-account", keys[0], settings.password_login_account_limit),
                  ("login-pair", keys[2], settings.password_login_pair_limit),
                  ("login-address", keys[1], settings.password_login_address_limit))
        delay_key = digest("login-delay:" + keys[2])
        if not password_login_enabled(settings):
            login_event(db, keys, "NOT_FOUND", correlation_id, window=window)
            return Problem(404, "NOT_FOUND", "Not found")
        created_delays = []
        if progressive:
            consecutive_key, account_delay_key = bucket_keys
            from sqlalchemy.dialects.postgresql import insert as pg_insert
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert
            insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
            # Create absent rows before locking all account/pair scopes in one consistent order.
            for key in sorted((delay_key, account_delay_key, consecutive_key)):
                expiry = _login_deadline(moment, timedelta(days=30)) if key == consecutive_key else moment
                created = db.execute(insert(RateLimit).values(key_hash=key, hits=0, expires_at=expiry)
                                     .on_conflict_do_nothing(index_elements=["key_hash"])
                                     .returning(RateLimit.key_hash)).scalar_one_or_none()
                if created:
                    created_delays.append(created)
            states = {row.key_hash: row for row in db.execute(select(RateLimit.key_hash, RateLimit.hits, RateLimit.expires_at)
                      .where(RateLimit.key_hash.in_((delay_key, account_delay_key, consecutive_key)))
                      .order_by(RateLimit.key_hash).with_for_update())}
            delays = {key: row.expires_at for key, row in states.items() if key != consecutive_key}
            moment = now()  # A lock wait must not leave the admission check using an old timestamp.
            # Non-command request counters may prune expired rows before this lock query.
            deadline = max((aware(value) for value in delays.values()), default=moment)
            if deadline > moment:
                db.execute(delete(RateLimit).where(RateLimit.key_hash.in_(created_delays)))
                wait = max(1, int((deadline - moment).total_seconds() + 0.999))
                login_event(db, keys, "LOGIN_RATE_LIMIT", correlation_id, window=window)
                scope = "for this account from this connection" if aware(delays.get(delay_key, moment)) > moment else "for this account"
                message = f"Too many sign-in attempts {scope}; try again in {wait} second{'s' if wait != 1 else ''}"
                return Problem(429, "LOGIN_RATE_LIMIT", message, {"retry_after": wait})
            prior = states.get(consecutive_key)
            if prior and aware(prior.expires_at) == aware(datetime.max) and consecutive_key not in created_delays:
                # No distinct reservation stamp remains: refusing preserves the success-reset race guard.
                db.execute(delete(RateLimit).where(RateLimit.key_hash.in_(created_delays)))
                login_event(db, keys, "LOGIN_RATE_LIMIT", correlation_id, window=window)
                wait = min(86400, max(1, int((aware(datetime.max) - moment).total_seconds() + 0.999)))
                return Problem(429, "LOGIN_RATE_LIMIT",
                    f"Too many sign-in attempts for this account; try again in {wait} second{'s' if wait != 1 else ''}",
                    {"retry_after": wait})
        else:
            moment = now()
        for scope, subject, limit in limits:
            if progressive and scope in {"login-account", "login-pair"}:
                continue
            key, ends = counter_key(scope, subject, window, moment)
            count = db.scalar(select(RateLimit.hits).where(RateLimit.key_hash == key)) or 0
            if count >= limit:
                db.execute(delete(RateLimit).where(RateLimit.key_hash.in_(created_delays)))
                login_event(db, keys, "LOGIN_RATE_LIMIT", correlation_id, window=window)
                wait = max(1, int((ends - moment).total_seconds() + 0.999))
                return Problem(429, "LOGIN_RATE_LIMIT", refusal, {"retry_after": wait})
        if not verification_reserved:
            verification_reserved = PASSWORD_VERIFICATIONS.acquire(blocking=False)
            if not verification_reserved:
                db.execute(delete(RateLimit).where(RateLimit.key_hash.in_(created_delays)))
                login_event(db, keys, "LOGIN_RATE_LIMIT", correlation_id, window=window)
                return None  # Commit the refusal without reserving a verification slot.
        if progressive:
            failures = (prior.hits if prior and aware(prior.expires_at) > moment else 0) + 1
            # Keep a monotonic stamp through resets so an older success cannot erase a new failure.
            reserved_consecutive_stamp = max(_login_deadline(moment, timedelta(days=30)),
                _login_deadline(aware(prior.expires_at), timedelta(microseconds=1)) if prior else moment)
            db.execute(insert(RateLimit).values(key_hash=consecutive_key, hits=failures, expires_at=reserved_consecutive_stamp)
                       .on_conflict_do_update(index_elements=["key_hash"],
                           set_={"hits": failures, "expires_at": reserved_consecutive_stamp}))
        # Reserve in-flight failure capacity; a crash retains it until its counter retention expires.
        for scope, subject, _ in limits:
            count, _ = hit(db.connection(), scope, subject, window, moment)
            if progressive and scope in {"login-account", "login-pair"}:
                if scope == "login-pair":
                    reserved_pair_deadline = _login_deadline(moment, timedelta(seconds=min(60, 2 ** min(count - 1, 6))))
                    key, deadline = delay_key, reserved_pair_deadline
                else:
                    key = account_delay_key
                    wait = min(86400, 60 * 2 ** min(failures - 100, 11)) if failures >= 100 else 0
                    wait = max(wait, 1 if count >= settings.password_login_account_limit else 0)
                    reserved_account_deadline = deadline = _login_deadline(moment, timedelta(seconds=wait))
                db.execute(insert(RateLimit).values(key_hash=key, hits=0, expires_at=deadline)
                           .on_conflict_do_update(index_elements=["key_hash"], set_={"expires_at": deadline}))
        return _login_identity(db, data, settings)

    try:
        try:
            reserved = liveness_write(engine, reserve, context={"route": "auth.login", "phase": "reserve"})
            if reserved is None:
                return password_work_busy()
            if isinstance(reserved, Problem):
                return reserved
            account, identity = reserved
            username = account.username if account else identity.subject if identity else data.username.strip().casefold()
            state = _credential_state(account, identity)
            valid = False
            users, credential = None, None
            if account or identity is None:
                users = store_for(settings)
                try:
                    # Verify before eligibility checks so unknown, pending and disabled accounts all pay the hash cost.
                    if users:
                        credential = users.verify_credential(username, data.password)
                        valid = credential is not None
                    else:
                        PASSWORDS.verify(_DUMMY_HASH, data.password)
                except IdentityStoreError:
                    # Unknown credential state denies, at the same cost as a wrong password.
                    log.warning("password_login_store_unavailable", extra={"correlation_id": correlation_id, "phase": "verify"})
                    try:
                        PASSWORDS.verify(_DUMMY_HASH, data.password)
                    except (VerificationError, InvalidHashError):
                        pass
                except (VerificationError, InvalidHashError):
                    pass
                valid = bool(valid and account and account.accepted_at)
            else:
                try:
                    valid = PASSWORDS.verify(identity.password_hash if identity and identity.password_hash else _DUMMY_HASH, data.password)
                except (VerificationError, InvalidHashError):
                    pass
        except Problem as exc:
            if exc.status >= 500:
                log.error("password_login_failed", extra={"correlation_id": correlation_id, "phase": "reserve", "error_code": exc.code})
            raise
        except Exception:
            log.exception("password_login_failed", extra={"correlation_id": correlation_id, "phase": "reserve"})
            raise
    finally:
        if verification_reserved:
            PASSWORD_VERIFICATIONS.release()
    valid = bool(valid and identity and not identity.disabled)
    write_context = {"route": "auth.login", "phase": "finish",
                     "lock_diagnostic": "password_login", "lock_relations": ("accounts", "identities")}

    def finish(db):
        _lock_login(db, (*keys, *((consecutive_key, account_delay_key) if progressive else ())))
        current_account, current_identity = _login_identity(db, data, settings)
        locked_rows = {}
        sign_in_busy = False
        if valid:
            # Credential edits use the same rows. Never queue sign-in behind one: a locked
            # credential row fails closed and the caller can retry after the edit commits.
            for model, row in ((Account, current_account), (Identity, current_identity)):
                if row is not None:
                    # Identity foreign-key checks can proceed while sign-in waits for the previous session.
                    locked_rows[model] = db.scalar(select(model).where(model.id == row.id)
                        .with_for_update(skip_locked=True, key_share=model is Identity)
                        .execution_options(populate_existing=True))
                    sign_in_busy |= locked_rows[model] is None
        current_account, current_identity = _login_identity(db, data, settings)
        if sign_in_busy:
            log_row_lock_diagnostic(db, settings, write_context)
            problem = Problem(409, "SIGN_IN_BUSY",
                              "Sign-in is busy while your credentials are being updated; try again shortly",
                              {"retry_after": 1})
            _release_failure_reservation(db)
            login_event(db, keys, problem.code, correlation_id, window=window,
                        known_identity=bool(current_account or current_identity), record_each=True)
            return problem
        current = valid and all(locked_rows.get(model) is not None for model, row in
                                ((Account, current_account), (Identity, current_identity)) if row is not None)
        current = bool(current and state == _credential_state(current_account, current_identity))
        current = bool(current and auth_configuration.password_eligible(
            db, current_identity, settings, password_verified=True))
        if current and users:
            try:
                current = users.credential_matches(username, credential)
            except IdentityStoreError:
                log.warning("password_login_store_unavailable", extra={"correlation_id": correlation_id, "phase": "recheck"})
                current = False
        values, problem = None, Problem(401, "INVALID_LOGIN", "Unable to sign in with these credentials")
        if current:
            try:
                values = issue_session(db, current_identity, data.department_id, settings, user_agent=user_agent, peer=peer,
                                       correlation_id=correlation_id, method="password", remember_me=data.remember_me)
            except Problem as exc:
                refusal = _PASSWORD_SESSION_REFUSALS.get(exc.code)
                if refusal is not None:
                    status, message = refusal
                    details = ({"departments": [{"id": d["id"], "name": d["name"]} for d in exc.details["departments"]]}
                               if exc.code == "DEPARTMENT_REQUIRED" and isinstance(exc.details, dict)
                               and isinstance(exc.details.get("departments"), list) else None)
                    problem = Problem(status, exc.code, message, details)
            else:
                if previous_token:
                    previous = db.scalar(select(Session).where(Session.token_hash == digest(previous_token)).with_for_update())
                    if previous and not previous.revoked:
                        revoke_session(previous)
                        prior_identity = db.get(Identity, previous.identity_id)
                        session_event(db, previous, prior_identity.person_id, "auth.session_revoke", correlation_id=correlation_id)
        if values is not None or problem.code != "INVALID_LOGIN":
            _release_failure_reservation(db)
        login_event(db, keys, "success" if values else problem.code, correlation_id, values["session_id"] if values else None,
                    window=window, known_identity=bool(current_account or current_identity))
        return {**values, "display_name": current_identity.display_name} if values else problem

    def _release_failure_reservation(db):
        if progressive:
            pair_key, _ = counter_key("login-pair", keys[2], window, moment)
            # An older success cannot erase a newer in-flight reservation for the same pair.
            cleared = db.execute(delete(RateLimit).where(RateLimit.key_hash == delay_key,
                                 RateLimit.expires_at == reserved_pair_deadline).returning(RateLimit.key_hash)).scalar_one_or_none()
            if cleared:
                db.execute(delete(RateLimit).where(RateLimit.key_hash == pair_key))
            cleared = db.execute(update(RateLimit).where(RateLimit.key_hash == consecutive_key,
                RateLimit.expires_at == reserved_consecutive_stamp).values(hits=0)
                .returning(RateLimit.key_hash)).scalar_one_or_none()
            if cleared:
                db.execute(delete(RateLimit).where(RateLimit.key_hash == account_delay_key,
                                                  RateLimit.expires_at == reserved_account_deadline))
        for scope, subject, _ in limits:
            if progressive and scope == "login-pair":
                continue  # Only the matching reservation may clear this resettable counter.
            key, _ = counter_key(scope, subject, window, moment)
            db.execute(update(RateLimit).where(RateLimit.key_hash == key, RateLimit.hits > 0).values(hits=RateLimit.hits - 1))

    try:
        return liveness_write(engine, finish, context=write_context)
    except Problem as exc:
        if exc.status >= 500:
            log.error("password_login_failed", extra={"correlation_id": correlation_id, "phase": "finish", "error_code": exc.code})
        raise
    except Exception:
        log.exception("password_login_failed", extra={"correlation_id": correlation_id, "phase": "finish"})
        raise


def rotate_session(db, actor, settings, *, presented_token):
    """Replace both bearer secrets without extending the original authentication lifetime."""
    # The presented token must still be current after waiting for a competing rotation.
    session = db.scalar(select(Session).where(Session.id == actor.session_id,
                                             Session.token_hash == digest(presented_token))
                        .with_for_update().execution_options(populate_existing=True))
    require(session is not None and session.identity_id == actor.identity_id,
            "SESSION_EXPIRED", SESSION_EXPIRED_MESSAGE, 401)
    state, limits = require_live_session(db, session, settings)
    token, csrf = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    session.token_hash, session.csrf_hash = digest(token), digest(csrf)
    session.revision += 1
    deadline = session_deadline(state, limits)
    cookie_deadline = deadline if session.remember_me else session_expiry(aware(session.created_at), now(), None, limits[1])
    return {"token": token, "csrf": csrf, "expires_at": deadline.isoformat() if deadline else None,
            "session_id": session.id, "display_name": actor.display_name,
            "cookie_expires_at": cookie_deadline.isoformat() if cookie_deadline else None}


def department_person(organisation_id, department_id, *, person=Person):
    """A person's department links also preserve access to retired records."""
    identities = select(Identity.id).where(Identity.person_id == person.id).correlate(person)
    return and_(person.organisation_id == organisation_id, or_(
        select(DefinitionHistory.id).where(DefinitionHistory.department_id == department_id,
            DefinitionHistory.kind == "people", DefinitionHistory.object_id == person.id).correlate(person, Department).exists(),
        select(Membership.id).where(Membership.department_id == department_id,
            Membership.person_id == person.id).correlate(person, Department).exists(),
        select(RoleBinding.id).where(RoleBinding.department_id == department_id,
            RoleBinding.identity_id.in_(identities)).correlate(person, Department).exists(),
        select(Session.id).where(Session.department_id == department_id,
            Session.identity_id.in_(identities)).correlate(person, Department).exists()))


def person_access(db, actor: Actor, person_id: str, *, department_people=None):
    # A bulk preload certifies existing links in one query. Newly created people have
    # their local history in the batch's deferred queue until its final flush.
    people = (db.info.get('bulk_department_people', {}).get(actor.department_id, {})
              if department_people is None else department_people)
    person = people.get(person_id)
    if person is None:
        person = next((row for kind, row, _, _ in db.info.get('bulk', {}).get('history', ())
                       if kind == 'people' and row.id == person_id), None)
    if person is not None:
        state = inspect(person)
        if state.session is not db or state.deleted:
            person = None
    if person is None and person_id not in people:
        person = db.scalar(select(Person).where(Person.id == person_id,
            department_person(actor.organisation_id, actor.department_id)))
    require(person is not None and person not in db.deleted and person.organisation_id == actor.organisation_id,
            "NOT_FOUND", "Person not found", 404)
    return person

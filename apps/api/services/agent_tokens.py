"""Opaque agent credential issuance, rotation and live authorization."""
import base64
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import re
import secrets
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

from apps.api import models as m
from apps.api.auth import Actor, build_agent_actor, digest
from apps.api.db import transaction
from apps.api.errors import Problem, require
from packages.domain.time import aware
from .agent_grants import grant_audit, revoke_grants
from .people import active_people_on


_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_CODE_SECONDS = 60


@dataclass(frozen=True)
class AgentGrant:
    id: str
    client_id: str
    actor: Actor
    scopes: frozenset[str]


def grant_limits(department, settings):
    return department.agent_idle_days or settings.agent_idle_days, department.agent_max_days or settings.agent_max_days


def _issue(db, grant, kind, expires_at, **fields):
    token = secrets.token_urlsafe(32)
    db.add(m.AgentToken(token_hash=digest(token), organisation_id=grant.organisation_id,
                        grant_id=grant.id, kind=kind, expires_at=expires_at, **fields))
    return token


def issue_code(db, identity, department, consent, moment, *, correlation_id):
    """Create or replace a grant under the consent transaction's person lock."""
    revoke_grants(db, m.AgentGrant.organisation_id == department.organisation_id,
                  m.AgentGrant.person_id == identity.person_id, m.AgentGrant.client_id == consent.client_id,
                  m.AgentGrant.department_id == department.id, action="replace", acted_by=identity.id,
                  correlation_id=correlation_id)
    grant = m.AgentGrant(organisation_id=department.organisation_id, department_id=department.id,
                         identity_id=identity.id, person_id=identity.person_id, client_id=consent.client_id,
                         resource=consent.resource, scopes=consent.scopes, last_refresh_at=moment, created_at=moment)
    db.add(grant)
    db.flush()
    grant_audit(db, grant, "create", correlation_id=correlation_id)
    return _issue(db, grant, "code", moment + timedelta(seconds=_CODE_SECONDS),
                  redirect_uri=consent.redirect_uri, challenge=consent.challenge)


def _invalid_token():
    return Problem(401, "INVALID_TOKEN", "The agent token is no longer valid")


def _current_actor(db, grant, settings, moment, *, correlation_id):
    if grant.revoked_at is not None:
        return _invalid_token()
    department = db.get(m.Department, grant.department_id)
    if department is None or department.organisation_id != grant.organisation_id:
        return _invalid_token()
    idle, maximum = grant_limits(department, settings)
    if (moment - aware(grant.last_refresh_at) >= timedelta(days=idle)
            or moment - aware(grant.created_at) >= timedelta(days=maximum)):
        return _invalid_token()
    identity = db.get(m.Identity, grant.identity_id)
    if identity is None or identity.disabled:
        return Problem(401, "ACCESS_REVOKED", "Access has been revoked")
    organisation = db.get(m.Organisation, grant.organisation_id)
    day = moment.astimezone(ZoneInfo(organisation.timezone)).date()
    if identity.person_id != grant.person_id or not db.scalar(select(m.Person.id).where(
            m.Person.id == grant.person_id, m.Person.organisation_id == grant.organisation_id, active_people_on(day))):
        revoke_grants(db, m.AgentGrant.id == grant.id, reason="The identity no longer has its active person",
                      correlation_id=correlation_id)
        return _invalid_token()
    if not department.agent_access_enabled:
        return Problem(403, "AGENT_ACCESS_OFF", "Agent access is off for this department")
    return build_agent_actor(db, identity, department, moment, grant.id)


def _pkce(token, verifier, redirect_uri):
    if token.redirect_uri != redirect_uri or not _VERIFIER.fullmatch(verifier or ""):
        return False
    challenge = base64.urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    return secrets.compare_digest(token.challenge or "", challenge)


def exchange(db, value, kind, client_id, resource, redirect_uri, verifier, settings, *, correlation_id, scope=None):
    if not _TOKEN.fullmatch(value or ""):
        return None
    key = digest(value)
    token = db.get(m.AgentToken, key)
    if token is None or token.kind != kind or (kind == "code" and not _pkce(token, verifier, redirect_uri)):
        return None
    # Refresh, revoke and replace serialize on the grant. The token update is still a single-use CAS.
    grant = db.scalar(select(m.AgentGrant).where(m.AgentGrant.id == token.grant_id,
                      m.AgentGrant.organisation_id == token.organisation_id).with_for_update())
    if grant is None or grant.client_id != client_id or grant.resource != resource:
        return None
    now = m.now()
    actor = _current_actor(db, grant, settings, now, correlation_id=correlation_id)
    if isinstance(actor, Problem):
        return actor
    consumed = db.scalar(update(m.AgentToken).where(m.AgentToken.token_hash == key, m.AgentToken.kind == kind,
                         m.AgentToken.used_at.is_(None), m.AgentToken.expires_at > now)
                         .values(used_at=now).returning(m.AgentToken.token_hash)
                         .execution_options(synchronize_session=False))
    if consumed is None:
        if db.scalar(select(m.AgentToken.used_at).where(m.AgentToken.token_hash == key)) is not None:
            revoke_grants(db, m.AgentGrant.id == grant.id, action="reuse", reason="Agent credential reuse",
                          correlation_id=correlation_id)
        return None
    if kind == "refresh":
        # A grant has one scope. Roll back consumption on scope error so the client can retry.
        require(scope is None or set(scope.split(" ")) == set(grant.scopes), "INVALID_SCOPE",
                "The requested scope differs from the granted scope", 400)
        grant.last_refresh_at = now
        grant_audit(db, grant, "refresh", correlation_id=correlation_id)
    _, maximum = grant_limits(db.get(m.Department, grant.department_id), settings)
    lifetime = timedelta(minutes=settings.agent_access_minutes)
    return {
        "access_token": _issue(db, grant, "access", now + lifetime),
        "token_type": "Bearer",
        "expires_in": int(lifetime.total_seconds()),
        "refresh_token": _issue(db, grant, "refresh", aware(grant.created_at) + timedelta(days=maximum)),
        "scope": " ".join(grant.scopes),
    }


def authenticate_request(request):
    settings = request.app.state.settings
    require(settings.agent_access_enabled, "NOT_FOUND", "Agent access is unavailable", 404)
    authorization = request.headers.getlist("authorization")
    require(bool(authorization), "AUTH_REQUIRED", "A bearer token is required", 401)
    scheme, _, value = authorization[0].partition(" ")
    require(len(authorization) == 1 and scheme.lower() == "bearer" and _TOKEN.fullmatch(value),
            "INVALID_TOKEN", "The agent token is no longer valid", 401)
    from .agent_oauth import resource_url
    now = m.now()
    with transaction(request.app.state.engine, write=True, serialize=False) as db:
        row = db.execute(select(m.AgentGrant).join(m.AgentToken, (m.AgentToken.grant_id == m.AgentGrant.id)
                         & (m.AgentToken.organisation_id == m.AgentGrant.organisation_id)).where(
            m.AgentToken.token_hash == digest(value), m.AgentToken.kind == "access", m.AgentToken.expires_at > now,
            m.AgentGrant.resource == resource_url(settings)).with_for_update(of=m.AgentGrant)).scalar_one_or_none()
        if row is None:
            raise _invalid_token()
        actor = _current_actor(db, row, settings, now, correlation_id=request.state.correlation_id)
        if not isinstance(actor, Problem):
            if row.last_used_at is None or aware(row.last_used_at) < now:
                row.last_used_at = now
            grant = AgentGrant(row.id, row.client_id, actor, frozenset(row.scopes))
    if isinstance(actor, Problem):
        raise actor
    return grant

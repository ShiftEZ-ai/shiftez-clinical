"""Authorization code and refresh flows for the read-only agent resource."""
from datetime import timedelta
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from fastapi import Request
from sqlalchemy import delete, or_, select, update
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, RedirectResponse

from apps.api import models as m
from apps.api.auth import SESSION_EXPIRED_MESSAGE, agent_roles, digest
from apps.api.db import transaction
from apps.api.errors import Problem, require
from apps.api.rate_limit import enforce
from packages.contracts import schemas as s
from packages.contracts.agent_access import AGENT_PATH, EMPLOYEE_READ
from . import agent_clients, agent_tokens
from .agent_grants import lock_agent_identity
from .people import active_people_on


AUTHORIZE = "/oauth/authorize"
TOKEN = "/oauth/token"
RESOURCE_METADATA = "/.well-known/oauth-protected-resource"
SERVER_METADATA = "/.well-known/oauth-authorization-server"
CONSENT_HASH = "#agent-consent"
PREAUTH_QUERY = "agent_authorize"
SCOPES = (EMPLOYEE_READ,)
_AUTHORIZE_LIMITS = {
    "response_type": 16, "client_id": 2048, "redirect_uri": 2048, "resource": 2048,
    "scope": 128, "state": 1024, "code_challenge": 43, "code_challenge_method": 8,
}
_TOKEN_LIMITS = {"grant_type": 32, "client_id": 2048, "redirect_uri": 2048, "resource": 2048,
                 "code": 43, "code_verifier": 128, "refresh_token": 43, "scope": 128}
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_CONSENT_TTL = timedelta(minutes=10)
_REQUEST_BYTES = 8192


def resource_url(settings):
    return requested_resource(settings.public_origin.rstrip("/") + AGENT_PATH)


def requested_resource(value):
    target = agent_clients.uri(value)
    if target is None or target.query or target.scheme not in {"http", "https"}:
        return None
    return urlunsplit((target.scheme.lower(), target.netloc.lower(), target.path.rstrip("/"), "", ""))


def _parameters(items, limits):
    values = {}
    for key, value in items:
        if key not in limits:
            continue
        if key in values or len(value) > limits[key] or "\x00" in value:
            return None
        values[key] = value
    return values


def _scopes(value):
    scopes = (set((value or "").split()) - {"offline_access"}) or {EMPLOYEE_READ}
    return tuple(scope for scope in SCOPES if scope in scopes) if scopes <= set(SCOPES) else ()


def _oauth_error(code, status=400, *, retry=None):
    headers = {"Retry-After": str(retry)} if retry is not None else None
    return JSONResponse({"error": code}, status_code=status, headers=headers)


def _local_error(code):
    return RedirectResponse("/" + CONSENT_HASH + "?" + urlencode({"error": code}), status_code=303)


def _consenting_error(problem, values):
    if problem.status == 401:
        # Stash the bounded request before sign-in and resume via the fixed hash.
        return RedirectResponse("/?" + urlencode({PREAUTH_QUERY: urlencode(values)}) + CONSENT_HASH, status_code=303)
    return _local_error("off" if problem.code == "AGENT_ACCESS_OFF" else "account")


def _redirect(uri, state, settings, **result):
    redirect = urlsplit(uri)
    extra = {"iss": settings.public_origin, **result}
    if state is not None:
        extra["state"] = state
    return urlunsplit(redirect._replace(query="&".join(filter(None, (redirect.query, urlencode(extra))))))


def _authorize_error(values, settings, error):
    return RedirectResponse(_redirect(values["redirect_uri"], values.get("state"), settings, error=error), status_code=303)


def _available(settings):
    require(settings.agent_access_enabled, "NOT_FOUND", "Agent access is unavailable", 404)


def _limit(app, operation, pairs):
    settings = app.state.settings
    for scope, subject in pairs:
        enforce(app.state.engine, f"agent-{operation}-{scope}", (subject,),
                getattr(settings, f"rate_agent_{operation}_{scope}_per_minute"), 60, "Too many agent requests")


def _consenting(db, actor):
    department = db.get(m.Department, actor.department_id)
    require(department.agent_access_enabled, "AGENT_ACCESS_OFF", "Agent access is off in this department", 403)
    identity = db.get(m.Identity, actor.identity_id)
    moment = m.now()
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    day = moment.astimezone(ZoneInfo(zone)).date()
    require(bool(identity.person_id and agent_roles(db, identity.id, department, moment)) and bool(db.scalar(
        select(m.Person.id).where(m.Person.id == identity.person_id, m.Person.organisation_id == actor.organisation_id,
                                  active_people_on(day)))),
        "AGENT_ACCOUNT_REQUIRED", "This account cannot connect agents", 403)
    return identity, department


def _consent(db, consent_id, actor, *, decide=False):
    moment = m.now()
    S = m.AgentConsent
    owner = S.session_id == actor.session_id
    if not decide:
        owner = or_(owner, S.session_id.is_(None))
    fields = {"used_at": moment} if decide else {"session_id": actor.session_id}
    consent = db.scalar(update(S).where(S.id == consent_id, S.expires_at > moment,
                         S.used_at.is_(None), owner).values(**fields).returning(S))
    require(consent is not None, "AGENT_CONSENT_EXPIRED", "This connection request has expired or is not available", 404)
    return consent


def prune_expired_consents(db, moment, batch):
    S = m.AgentConsent
    expired = select(S.id).where(S.expires_at <= moment).order_by(S.expires_at, S.id).limit(batch)
    return db.execute(delete(m.AgentConsent).where(S.id.in_(expired.with_for_update(skip_locked=True)))).rowcount


def _exchange(app, values, correlation_id):
    settings, engine = app.state.settings, app.state.engine
    resource = requested_resource(values.get("resource"))
    if resource != resource_url(settings):
        return _oauth_error("invalid_target")
    kind = {"authorization_code": "code", "refresh_token": "refresh"}.get(values.get("grant_type"))
    if kind is None:
        return _oauth_error("unsupported_grant_type")
    key = "code" if kind == "code" else "refresh_token"
    token = values.get(key)
    client_id = values.get("client_id")
    if not token or not client_id or kind == "code" and not (values.get("redirect_uri") and values.get("code_verifier")):
        return _oauth_error("invalid_request")
    with transaction(engine) as db:
        identity = db.scalar(select(m.AgentGrant.identity_id).join(m.AgentToken, (m.AgentToken.grant_id == m.AgentGrant.id)
                             & (m.AgentToken.organisation_id == m.AgentGrant.organisation_id)).where(
            m.AgentToken.token_hash == digest(token), m.AgentToken.kind == kind,
            m.AgentToken.used_at.is_(None), m.AgentToken.expires_at > m.now(),
            m.AgentGrant.client_id == client_id, m.AgentGrant.resource == resource, m.AgentGrant.revoked_at.is_(None)))
    if identity is not None:
        _limit(app, "token", (("client", client_id), ("identity", identity)))
    with transaction(engine, write=True, serialize=False) as db:
        response = agent_tokens.exchange(db, token, kind, client_id, resource, values.get("redirect_uri"),
                                         values.get("code_verifier"), settings, correlation_id=correlation_id,
                                         scope=values.get("scope"))
    if isinstance(response, dict):
        return JSONResponse(response, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
    return _oauth_error("invalid_grant")


def register(app, actor_for, admit_before_writer, peer_key):
    app.state.agent_clients = agent_clients.registered_clients(app.state.settings.agent_clients_file)

    @app.get(SERVER_METADATA)
    def authorization_server():
        settings = app.state.settings
        _available(settings)
        issuer = settings.public_origin
        return {"issuer": issuer, "authorization_endpoint": issuer + AUTHORIZE, "token_endpoint": issuer + TOKEN,
                "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
                "client_id_metadata_document_supported": True, "authorization_response_iss_parameter_supported": True,
                "scopes_supported": SCOPES}

    @app.get(RESOURCE_METADATA)
    @app.get(RESOURCE_METADATA + AGENT_PATH)
    def protected_resource():
        settings = app.state.settings
        _available(settings)
        return {"resource": resource_url(settings), "authorization_servers": [settings.public_origin],
                "scopes_supported": SCOPES, "bearer_methods_supported": ["header"]}

    @app.get(AUTHORIZE)
    def authorize(request: Request):
        settings, engine = app.state.settings, app.state.engine
        _available(settings)
        if len(request.scope["query_string"]) > _REQUEST_BYTES:
            return _oauth_error("invalid_request")
        values = _parameters(request.query_params.multi_items(), _AUTHORIZE_LIMITS)
        if values is None:
            return _oauth_error("invalid_request")
        peer = peer_key(request)
        _limit(app, "authorize", (("peer", peer), ("deployment", "all")))
        try:
            with transaction(engine) as db:
                actor = actor_for(request, db)
                _consenting(db, actor)
        except Problem as problem:
            return _consenting_error(problem, values)
        _limit(app, "authorize", (("identity", actor.identity_id),))
        try:
            client = agent_clients.resolve_client(app, values.get("client_id", ""), peer)
        except Problem as problem:
            if problem.status == 429:
                raise
            return _local_error("invalid")
        redirect = values.get("redirect_uri")
        if not redirect or not agent_clients.redirect_matches(redirect, client.redirects):
            return _local_error("invalid")
        if values.get("response_type") != "code":
            return _authorize_error(values, settings, "unsupported_response_type")
        if values.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(values.get("code_challenge", "")):
            return _authorize_error(values, settings, "invalid_request")
        if requested_resource(values.get("resource")) != resource_url(settings):
            return _authorize_error(values, settings, "invalid_target")
        scopes = _scopes(values.get("scope"))
        if not scopes:
            return _authorize_error(values, settings, "invalid_scope")
        try:
            with transaction(engine, write=True, serialize=False) as db:
                actor = actor_for(request, db)
                _consenting(db, actor)
                agent_clients.save_client(db, client)
                moment = m.now()
                # Retire one expired request per new request, even when traffic exceeds the worker's batch rate.
                prune_expired_consents(db, moment, batch=1)
                consent = m.AgentConsent(client_id=client.id, redirect_uri=redirect, resource=resource_url(settings),
                                         scopes=list(scopes), challenge=values["code_challenge"], state=values.get("state"),
                                         expires_at=moment + _CONSENT_TTL)
                db.add(consent)
                db.flush()
                location = "/" + CONSENT_HASH + "/" + consent.id
        except Problem as problem:
            if problem.status not in {401, 403}:
                raise
            return _consenting_error(problem, values)
        return RedirectResponse(location, status_code=303)

    @app.get("/api/agent-consents/{consent_id}", response_model=s.AgentConsentDetails)
    def consent_details(consent_id: s.ID, request: Request):
        settings = app.state.settings
        _available(settings)
        admit_before_writer(request)
        with transaction(app.state.engine, write=True, serialize=False) as db:
            actor = actor_for(request, db)
            identity, department = _consenting(db, actor)
            consent = _consent(db, consent_id, actor)
            client = db.get(m.AgentClient, consent.client_id)
            host = urlsplit(consent.redirect_uri).hostname
            return {"client_name": client.name, "client_host": agent_clients.client_host(client.id),
                    "redirect_host": host, "redirect_loopback": agent_clients.loopback(host),
                    "scopes": consent.scopes, "department_name": department.name, "display_name": identity.display_name}

    @app.post("/api/agent-consents/{consent_id}", response_model=s.AgentConsentResult)
    def decide_consent(consent_id: s.ID, value: s.AgentConsentDecision, request: Request):
        settings, engine = app.state.settings, app.state.engine
        _available(settings)
        request.state.database.write_intent = True
        with transaction(engine) as db:
            actor = actor_for(request, db, write=True)
        _limit(app, "authorize", (("identity", actor.identity_id),))
        with transaction(engine, write=True, serialize=False) as db:
            if value.allow:
                # Account writers and sign-in take Identity before Session. Person orders grant replacements.
                person_id = lock_agent_identity(db, actor.identity_id)
                session_id = db.scalar(select(m.Session.id).where(m.Session.id == actor.session_id,
                    m.Session.identity_id == actor.identity_id, m.Session.department_id == actor.department_id)
                    .with_for_update(key_share=True))
                require(session_id is not None, "SESSION_EXPIRED", SESSION_EXPIRED_MESSAGE, 401)
                if person_id:
                    db.scalar(select(m.Person.id).where(m.Person.id == person_id,
                        m.Person.organisation_id == actor.organisation_id).with_for_update(key_share=True))
            # Recheck the cookie, CSRF, admitted activity, identity, department and active person after waiting.
            actor = actor_for(request, db, write=True)
            identity, department = _consenting(db, actor)
            consent = _consent(db, consent_id, actor, decide=True)
            result = ({"code": agent_tokens.issue_code(db, identity, department, consent, m.now(),
                                                       correlation_id=request.state.correlation_id)}
                      if value.allow else {"error": "access_denied"})
            return {"redirect_to": _redirect(consent.redirect_uri, consent.state, settings, **result)}

    @app.post(TOKEN)
    async def token(request: Request):
        _available(app.state.settings)
        try:
            await run_in_threadpool(_limit, app, "token", (("peer", peer_key(request)), ("deployment", "all")))
            if (request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/x-www-form-urlencoded"
                    or request.headers.get("authorization")):
                return _oauth_error("invalid_request")
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > _REQUEST_BYTES:
                    return _oauth_error("invalid_request")
                body.extend(chunk)
            try:
                values = _parameters(parse_qsl(body.decode("utf-8"), keep_blank_values=True,
                                               strict_parsing=True, errors="strict"), _TOKEN_LIMITS)
            except ValueError:
                return _oauth_error("invalid_request")
            if values is None:
                return _oauth_error("invalid_request")
            request.state.database.write_intent = True
            return await run_in_threadpool(_exchange, app, values, request.state.correlation_id)
        except Problem as problem:
            if problem.status == 429:
                return _oauth_error("temporarily_unavailable", 429, retry=problem.details["retry_after"])
            if problem.status in {401, 403}:
                return _oauth_error("invalid_grant")
            if problem.code == "INVALID_SCOPE":
                return _oauth_error("invalid_scope")
            raise

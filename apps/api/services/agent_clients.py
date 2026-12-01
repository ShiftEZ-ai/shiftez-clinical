"""Pre-registered clients and verified public client metadata."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from ipaddress import ip_address
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from apps.api import models as m, oidc
from apps.api.db import transaction
from apps.api.errors import Problem, require
from apps.api.rate_limit import enforce
from packages.domain.time import aware


_URI_LIMIT = 2048
MAX_METADATA_BYTES = 5000
_METADATA_TTL_SECONDS = 3600


@dataclass(frozen=True)
class AgentClient:
    id: str
    name: str
    redirects: tuple[str, ...]
    expires_at: datetime | None = None


def uri(value):
    if (not isinstance(value, str) or not 0 < len(value) <= _URI_LIMIT or not value.isascii()
            or any(ord(ch) <= 32 or ord(ch) == 127 or ch == chr(92) for ch in value)):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.hostname and (parsed.port is None or 1 <= parsed.port <= 65535)
                and parsed.username is None and parsed.password is None and "#" not in value):
            return parsed
    except ValueError:
        pass
    return None


def client_host(value):
    parsed = uri(value)
    return parsed.hostname if parsed else None


def loopback(host):
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def redirect_uri(value):
    parsed = uri(value)
    if parsed and (parsed.scheme == "https" or parsed.scheme == "http" and loopback(parsed.hostname)):
        return parsed
    return None


def redirect_matches(value, redirects):
    parsed = redirect_uri(value)
    if parsed is None:
        return False
    if value in redirects:
        return True
    if parsed.scheme != "http":
        return False
    # Only the loopback port can differ. Path, query and original host spelling are part of registration.
    without_port = lambda target: target._replace(netloc=target.netloc.rsplit(":", 1)[0]) if target.port else target
    return any(saved.scheme == "http" and without_port(saved) == without_port(parsed)
               for saved in (redirect_uri(registered) for registered in redirects))


def _invalid_document():
    return Problem(400, "AGENT_CLIENT_METADATA", "The agent client metadata is not valid")


def _validate_document(client_id, value, expires_at=None):
    if not isinstance(value, dict) or value.get("client_id") != client_id or "client_secret" in value:
        raise _invalid_document()
    auth = value.get("token_endpoint_auth_method", "none")
    name, redirects = value.get("client_name"), value.get("redirect_uris")
    if (auth != "none" or not isinstance(name, str) or not 0 < len(name.strip()) <= 160
            or any(ord(ch) < 32 for ch in name) or not isinstance(redirects, list) or not redirects
            or not all(redirect_uri(redirect) for redirect in redirects)):
        raise _invalid_document()
    return AgentClient(client_id, name.strip(), tuple(redirects), expires_at)


def _metadata_expiry(cache_control, moment):
    directives = {}
    for part in cache_control.split(","):
        key, _, value = part.partition("=")
        directives[key.strip().lower()] = value.strip().strip('"')
    if {"no-cache", "no-store", "private"} & directives.keys():
        return None
    try:
        max_age = int(directives.get("max-age", _METADATA_TTL_SECONDS))
    except ValueError:
        max_age = _METADATA_TTL_SECONDS
    return moment + timedelta(seconds=min(86400, max(300, max_age)))


def registered_clients(file):
    if not file:
        return {}
    path = Path(file)
    try:
        if not path.is_absolute():
            raise ValueError
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError
        clients = {}
        for value in rows:
            client_id = value.get("client_id") if isinstance(value, dict) else None
            if (not isinstance(client_id, str) or not 0 < len(client_id) <= _URI_LIMIT or not client_id.isascii()
                    or any(ord(ch) <= 32 for ch in client_id) or client_id in clients):
                raise ValueError
            clients[client_id] = _validate_document(client_id, value)
        return clients
    except (OSError, ValueError, Problem):
        raise RuntimeError("Invalid registered agent clients configuration") from None


def resolve_client(app, client_id, peer):
    registered = app.state.agent_clients.get(client_id)
    if registered is not None:
        return registered
    parsed = uri(client_id)
    require(parsed is not None and parsed.scheme == "https" and parsed.path not in {"", "/"}
            and not {".", ".."} & set(unquote(parsed.path).split("/")),
            "AGENT_CLIENT_ID", "The agent client identifier is not valid", 400)
    settings, engine = app.state.settings, app.state.engine
    allowed = {host.strip().lower() for host in settings.agent_client_hosts.split(",") if host.strip()}
    require(not allowed or parsed.hostname in allowed, "AGENT_CLIENT_ID", "The agent client host is not allowed", 400)
    with transaction(engine) as db:
        cached = db.scalar(select(m.AgentClient).where(m.AgentClient.id == client_id, m.AgentClient.expires_at > m.now()))
        if cached is not None:
            return AgentClient(cached.id, cached.name, tuple(cached.redirect_uris), aware(cached.expires_at))
    for scope, subject in (("host", parsed.hostname), ("peer", peer), ("deployment", "all")):
        enforce(engine, "agent-metadata-" + scope, (subject,), getattr(settings, "rate_agent_metadata_" + scope + "_per_minute"),
                60, "Too many agent metadata requests")
    try:
        document, cache_control = oidc.public_json("get", client_id, max_bytes=MAX_METADATA_BYTES,
                                                   allowed_hosts=allowed or None)
    except (Problem, httpx.HTTPError, ValueError):
        raise _invalid_document() from None
    return _validate_document(client_id, document, _metadata_expiry(cache_control, m.now()))


def save_client(db, client):
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    values = {"name": client.name, "redirect_uris": list(client.redirects), "expires_at": client.expires_at}
    db.execute(insert(m.AgentClient).values(id=client.id, **values).on_conflict_do_update(index_elements=["id"], set_=values))

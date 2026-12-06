"""Agent grant audit and revocation shared by account and OAuth flows."""
from sqlalchemy import select, update

from apps.api import models as m


def lock_agent_identity(db, identity_id):
    """Fence grant creation and identity-wide revocation before taking any session or person locks."""
    return db.scalar(select(m.Identity.person_id).where(m.Identity.id == identity_id).with_for_update(key_share=True))


def grant_audit(db, grant, action, *, acted_by=None, reason=None, correlation_id=None):
    db.add(m.AuditEvent(department_id=grant.department_id, actor_id=acted_by or grant.identity_id,
                       action="agent_grant." + action, target_id=grant.id, reason=reason or action,
                       detail={"client_id": grant.client_id, "scopes": list(grant.scopes)},
                       correlation_id=correlation_id or db.info.get("correlation_id") or "agent-grant"))


def revoke_grants(db, *filters, action="revoke", acted_by=None, reason=None, correlation_id=None):
    """Revoke current rows and keep one scoped audit event for each actual state change."""
    G = m.AgentGrant
    # Identity-wide and leaver revocations can overlap on grants for a formerly linked person.
    current = select(G.id).where(*filters, G.revoked_at.is_(None)).order_by(G.id).with_for_update(key_share=True)
    grants = list(db.scalars(update(G).where(G.id.in_(current), G.revoked_at.is_(None))
                             .values(revoked_at=m.now(), revision=G.revision + 1).returning(G)))
    for grant in grants:
        grant_audit(db, grant, action, acted_by=acted_by, reason=reason, correlation_id=correlation_id)
    return len(grants)


def revoke_identity_grants(db, identity_id, *, actor=None, correlation_id=None):
    """End all grants for the sign-in, with the caller holding its identity lock."""
    return revoke_grants(db, m.AgentGrant.identity_id == identity_id, acted_by=actor.identity_id if actor else identity_id,
                         reason="Sign-in sessions ended", correlation_id=correlation_id)


def connected(db, actor, settings, *, person_id=None):
    from datetime import timedelta
    from apps.api.auth import require_role
    from .agent_clients import client_host
    from .agent_tokens import grant_limits
    from .person_record import require_person

    if person_id is None:
        require_role(actor, "admin")
    else:
        require_person(db, actor, person_id, readers=("admin",))
    G, C, P = m.AgentGrant, m.AgentClient, m.Person
    department = db.get(m.Department, actor.department_id)
    idle, maximum = grant_limits(department, settings)
    moment = m.now()
    rows = db.execute(select(G, C.name, P.display_name).join(C, C.id == G.client_id)
                      .join(P, (P.id == G.person_id) & (P.organisation_id == G.organisation_id)).where(
        G.organisation_id == actor.organisation_id, G.department_id == actor.department_id,
        G.revoked_at.is_(None), G.last_refresh_at > moment - timedelta(days=idle),
        G.created_at > moment - timedelta(days=maximum), G.person_id == person_id if person_id is not None else True)
        .order_by(G.last_used_at.desc().nulls_last(), G.created_at.desc(), G.id)).all()
    return {"enabled": settings.agent_access_enabled and department.agent_access_enabled, "grants": [
        {"id": row.id, "revision": row.revision, "person_id": row.person_id, "display_name": display_name,
         "client_name": client_name, "client_host": client_host(row.client_id), "scopes": row.scopes,
         "connected_at": row.created_at, "last_used_at": row.last_used_at, "can_revoke": True}
        for row, client_name, display_name in rows]}


def revoke_command(db, actor, command):
    from apps.api.auth import require_role
    from apps.api.errors import require
    from packages.contracts import schemas as s
    from .common import expected

    value = s.Decision.model_validate(command.payload)
    G = m.AgentGrant
    grant = db.scalar(select(G).where(G.id == command.target_id, G.organisation_id == actor.organisation_id,
                                      G.department_id == actor.department_id).with_for_update())
    require(grant is not None, "NOT_FOUND", "Agent connection not found", 404)
    if grant.person_id != actor.person_id:
        require_role(actor, "admin")
    expected(grant, command.expected_revision)
    require(bool(revoke_grants(db, G.id == grant.id, acted_by=actor.identity_id, reason=value.reason)),
            "AGENT_GRANT_REVOKED", "This agent connection has already ended", 409)
    return {"id": grant.id, "revoked": True}

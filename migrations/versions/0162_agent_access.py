"""Store consent, grants, digested tokens and call metadata for employee agent reads."""
from alembic import op
import sqlalchemy as sa


revision = "0162_agent_access"
down_revision = "0161_phone_view_default"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("departments", sa.Column("agent_access_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("departments", sa.Column("agent_idle_days", sa.Integer(), nullable=True))
    op.add_column("departments", sa.Column("agent_max_days", sa.Integer(), nullable=True))
    if op.get_bind().dialect.name == "postgresql":
        op.create_check_constraint("ck_departments_agent_idle", "departments", "agent_idle_days BETWEEN 1 AND 3650")
        op.create_check_constraint("ck_departments_agent_max", "departments", "agent_max_days BETWEEN 1 AND 3650")
        op.create_check_constraint("ck_departments_agent_order", "departments", "agent_idle_days <= agent_max_days")
    op.create_index("uq_departments_organisation_id_id", "departments", ["organisation_id", "id"], unique=True)
    op.create_index("uq_people_organisation_id_id", "people", ["organisation_id", "id"], unique=True)
    op.create_table(
        "agent_clients",
        sa.Column("id", sa.String(2048), primary_key=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("redirect_uris", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_agent_clients_expires_at", "agent_clients", ["expires_at"])
    op.create_table(
        "agent_consents",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("client_id", sa.String(2048), sa.ForeignKey("agent_clients.id"), nullable=False),
        sa.Column("redirect_uri", sa.String(2048), nullable=False),
        sa.Column("resource", sa.String(2048), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=False),
        sa.Column("challenge", sa.String(43), nullable=False),
        sa.Column("state", sa.Text(), nullable=True),
        sa.Column("session_id", sa.String(36), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_agent_consents_expires_at", "agent_consents", ["expires_at"])
    op.create_table(
        "agent_grants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("identity_id", sa.String(36), sa.ForeignKey("identities.id"), nullable=False),
        sa.Column("person_id", sa.String(36), nullable=False),
        sa.Column("client_id", sa.String(2048), sa.ForeignKey("agent_clients.id"), nullable=False),
        sa.Column("resource", sa.String(2048), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=False),
        sa.Column("last_refresh_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "person_id"], ["people.organisation_id", "people.id"]),
        sa.UniqueConstraint("organisation_id", "id", name="uq_agent_grants_organisation_id_id"),
    )
    active = sa.text("revoked_at IS NULL")
    op.create_index("uq_agent_grants_active_person_client_department", "agent_grants",
                    ["person_id", "client_id", "department_id"], unique=True, postgresql_where=active, sqlite_where=active)
    op.create_index("ix_agent_grants_identity_id", "agent_grants", ["identity_id"])
    op.create_index("ix_agent_grants_department_id", "agent_grants", ["department_id"])
    op.create_table(
        "agent_tokens",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("organisation_id", sa.String(36), nullable=False),
        sa.Column("grant_id", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("redirect_uri", sa.String(2048), nullable=True),
        sa.Column("challenge", sa.String(43), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["organisation_id", "grant_id"], ["agent_grants.organisation_id", "agent_grants.id"]),
        sa.CheckConstraint("kind IN ('code', 'access', 'refresh')", name="ck_agent_tokens_kind"),
    )
    op.create_index("ix_agent_tokens_expires_at", "agent_tokens", ["expires_at"])
    op.create_index("ix_agent_tokens_grant_id", "agent_tokens", ["grant_id"])
    op.create_table(
        "agent_calls",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), nullable=False),
        sa.Column("grant_id", sa.String(36), nullable=False),
        sa.Column("client_id", sa.String(2048), nullable=False),
        sa.Column("tool", sa.String(128), nullable=False),
        sa.Column("outcome", sa.String(80), nullable=False),
        sa.Column("correlation_id", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["organisation_id", "grant_id"], ["agent_grants.organisation_id", "agent_grants.id"]),
    )
    op.create_index("ix_agent_calls_grant_id", "agent_calls", ["grant_id"])
    op.create_index("ix_agent_calls_created_at_id", "agent_calls", ["created_at", "id"])


def downgrade():
    raise RuntimeError("Forward-only migration: retain agent access and audit evidence")

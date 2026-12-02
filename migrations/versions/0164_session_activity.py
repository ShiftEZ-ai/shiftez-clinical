"""Record admitted session activity independently of the session row."""
from alembic import op
import sqlalchemy as sa


revision = '0164_session_activity'
down_revision = '0163_service_location_codes'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = (
    'Creates an empty activity table and restricts its PostgreSQL grants. The conditional grant block is outside '
    'the additive proof. Confirm this revision after a verified backup. Recover with a forward repair or restore '
    'the verified backup with its compatible image.'
)


def upgrade():
    op.create_table('session_activity',
        sa.Column('session_id', sa.String(36), primary_key=True),
        sa.Column('policy_revision', sa.Integer(), nullable=False),
        sa.Column('last_active_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True)))
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""DO $$ BEGIN
            REVOKE ALL ON session_activity FROM PUBLIC;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rota_app') THEN
                REVOKE ALL ON session_activity FROM rota_app;
                GRANT SELECT, INSERT, UPDATE ON session_activity TO rota_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rota_worker') THEN
                REVOKE ALL ON session_activity FROM rota_worker;
                GRANT SELECT, DELETE ON session_activity TO rota_worker;
            END IF;
        END $$""")


def downgrade():
    raise RuntimeError('Forward-only migration: retain admitted session activity')

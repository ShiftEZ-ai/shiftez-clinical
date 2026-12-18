"""Keep review comparison inputs with the current rota review."""
import sqlalchemy as sa
from alembic import op


revision = '0172_review_input_checkpoint'
down_revision = '0171_event_stream_leases'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('workspaces', sa.Column('review_input_checkpoint', sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: preserve current rota review inputs')

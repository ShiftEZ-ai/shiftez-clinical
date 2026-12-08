"""Keep cross-department people discovery disabled until the organisation opts in."""
from alembic import op
import sqlalchemy as sa


revision = '0168_people_picker_sharing'
down_revision = '0167_cover_alert_lead_times'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('organisations', sa.Column('share_people_between_departments', sa.Boolean(),
                                            nullable=False, server_default=sa.false()))


def downgrade():
    raise RuntimeError('Forward-only migration: retain organisation sharing settings')

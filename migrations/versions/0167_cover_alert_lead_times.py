"""Store the department's coordinator cover alert lead times."""
from alembic import op
import sqlalchemy as sa

revision = '0167_cover_alert_lead_times'
down_revision = '0166_calendar_feed_detail'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('departments', sa.Column('cover_alert_lead_hours', sa.JSON(), nullable=False,
                                         server_default='[24, 2]'))


def downgrade():
    raise RuntimeError('Forward-only migration: retain configured alert lead times')

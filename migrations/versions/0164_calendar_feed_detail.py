"""Let each calendar link choose how much a subscribed duty shows; existing links start at the private level."""
from alembic import op
import sqlalchemy as sa

revision = '0164_calendar_feed_detail'
down_revision = '0163_service_location_codes'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('calendar_feeds', sa.Column('detail', sa.String(16), nullable=False, server_default='generic'))


def downgrade():
    raise RuntimeError('Forward-only migration: retain each calendar link detail choice')

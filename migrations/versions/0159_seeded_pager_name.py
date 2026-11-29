"""Use the current default name for untouched seeded pager contact types."""
from alembic import op

revision = '0159_seeded_pager_name'
down_revision = '0158_live_uniqueness'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    op.execute("""
        UPDATE contact_types SET name = 'Pager', revision = 2
        WHERE id = 'f0136000-0000-4000-8000-000000000003'
          AND revision = 1
          AND name <> 'Pager'
    """)


def downgrade():
    raise RuntimeError('Forward-only migration: retain the corrected seeded contact name')

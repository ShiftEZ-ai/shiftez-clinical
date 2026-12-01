"""Enforce uniqueness for reserved person codes and waiting rule proposals."""
from alembic import op

revision = '0162_catalogue_uniqueness'
down_revision = '0161_phone_view_default'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'
DUPLICATE_PRECHECKS = (
    """
    SELECT 1 FROM people WHERE short_code <> ''
    GROUP BY organisation_id, short_code HAVING count(*) > 1
    """,
    """
    SELECT 1 FROM policies WHERE kind = 'catalogue' AND status = 'proposed'
      AND definition -> 'rule' ->> 'id' IS NOT NULL
    GROUP BY department_id, definition -> 'rule' ->> 'id' HAVING count(*) > 1
    """,
)


def upgrade():
    # Departure retains the code for staff import. Only the empty code is reusable.
    op.execute("""
        CREATE UNIQUE INDEX uq_people_organisation_short_code
        ON people (organisation_id, short_code) WHERE short_code <> ''
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_catalogue_rule_waiting
        ON policies (department_id, (definition -> 'rule' ->> 'id'))
        WHERE kind = 'catalogue' AND status = 'proposed'
    """)


def downgrade():
    raise RuntimeError('Forward-only migration: retain uniqueness guarantees')

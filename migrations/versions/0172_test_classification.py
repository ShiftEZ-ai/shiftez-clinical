"""Copy legacy test classifications to their own relation."""
from alembic import op
import sqlalchemy as sa


revision = '0172_test_classification'
down_revision = '0171_event_stream_leases'
branch_labels = depends_on = None
SAFETY_CLASS = 'fill_only'


def upgrade():
    op.create_table('test_classifications',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('identity_id', sa.String(36), sa.ForeignKey('identities.id', ondelete='CASCADE')),
        sa.Column('person_id', sa.String(36), sa.ForeignKey('people.id', ondelete='CASCADE')),
        sa.UniqueConstraint('identity_id'), sa.UniqueConstraint('person_id'),
        sa.CheckConstraint('(identity_id IS NULL) <> (person_id IS NULL)', name='one_test_classification_target'))
    if op.get_bind().dialect.name == 'sqlite':
        op.execute("INSERT INTO test_classifications (identity_id) "
                   "SELECT id FROM identities WHERE display_name GLOB '*(test)' ON CONFLICT (identity_id) DO NOTHING")
        op.execute("INSERT INTO test_classifications (person_id) "
                   "SELECT id FROM people WHERE display_name GLOB '*(test)' ON CONFLICT (person_id) DO NOTHING")
    else:
        op.execute("INSERT INTO test_classifications (identity_id) "
                   "SELECT id FROM identities WHERE display_name LIKE '%(test)' ON CONFLICT (identity_id) DO NOTHING")
        op.execute("INSERT INTO test_classifications (person_id) "
                   "SELECT id FROM people WHERE display_name LIKE '%(test)' ON CONFLICT (person_id) DO NOTHING")


def downgrade():
    raise RuntimeError('Forward-only migration: retain explicit test classifications')

"""Keep the product's release notes and the rollout stage of each optional feature.

Both tables are new, empty and platform data: they hold no organisation's content. An earlier release neither reads nor
writes them. Without a rollout row a feature follows the organisation's own flag, as before.
"""
from alembic import op
import sqlalchemy as sa


revision = '0183_releases_and_rollouts'
down_revision = '0182_billing_plans'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.create_table('release_notes',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.String(20), nullable=False, unique=True),
        sa.Column('title', sa.String(120), nullable=False),
        sa.Column('summary', sa.String(1000), server_default='', nullable=False),
        sa.Column('items', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('published', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False))
    op.create_table('feature_rollouts',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('flag_key', sa.String(64), nullable=False, unique=True),
        sa.Column('name', sa.String(80), nullable=False),
        sa.Column('description', sa.String(300), server_default='', nullable=False),
        sa.Column('stage', sa.String(10), server_default='off', nullable=False),
        sa.Column('percent', sa.Integer(), server_default='0', nullable=False),
        sa.Column('organisation_ids', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('updated_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("stage IN ('off', 'gradual', 'everyone')", name='ck_feature_rollouts_stage'),
        sa.CheckConstraint('percent BETWEEN 0 AND 100', name='ck_feature_rollouts_percent'))


def downgrade():
    raise RuntimeError('Forward-only migration: retain release notes and feature rollouts')

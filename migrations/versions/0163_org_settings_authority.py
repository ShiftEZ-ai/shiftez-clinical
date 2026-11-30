"""Preserve organisation settings access when it moves to explicit grants."""
from datetime import date, datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from alembic import op
import sqlalchemy as sa

revision = '0163_org_settings_authority'
down_revision = '0162_calendar_feed_detail'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = (
    'Append installation admin grants and audit events only. No existing row is rewritten. '
    'Verify a backup before deployment and retain the grants and audit on a code rollback.'
)

INSTALLATION_ROLE = 'installation_admin'

binding = sa.table('role_bindings', sa.column('id'), sa.column('revision'),
    sa.column('created_at', sa.DateTime(timezone=True)), sa.column('identity_id'), sa.column('department_id'),
    sa.column('role'), sa.column('starts_on', sa.Date), sa.column('ends_on', sa.Date), sa.column('revoked', sa.Boolean))
department = sa.table('departments', sa.column('id'), sa.column('organisation_id'))
organisation = sa.table('organisations', sa.column('id'), sa.column('timezone'))
identity = sa.table('identities', sa.column('id'), sa.column('disabled', sa.Boolean))
account = sa.table('accounts', sa.column('id'), sa.column('identity_id'), sa.column('accepted_at'))
audit = sa.table('audit_events', sa.column('id'), sa.column('revision'),
    sa.column('created_at', sa.DateTime(timezone=True)), sa.column('department_id'), sa.column('actor_id'),
    sa.column('action'), sa.column('target_id'), sa.column('reason'), sa.column('detail', sa.JSON),
    sa.column('correlation_id'))


def grants_for(connection, departments):
    return connection.execute(sa.select(binding.c.identity_id, binding.c.department_id, binding.c.role,
        binding.c.starts_on, binding.c.ends_on).select_from(binding.join(identity, identity.c.id == binding.c.identity_id)
        .outerjoin(account, account.c.identity_id == identity.c.id)).where(
        binding.c.department_id.in_(departments), binding.c.role.in_(('admin', INSTALLATION_ROLE)),
        binding.c.revoked.is_(False), identity.c.disabled.is_(False),
        sa.or_(account.c.id.is_(None), account.c.accepted_at.is_not(None)))).all()


def legacy_admin_cover(grants, today):
    """Keep each identity's longest current admin grant per department."""
    cover = {}
    for grant in grants:
        end = grant.ends_on or date.max
        if grant.role == 'admin' and grant.starts_on <= today < end:
            held = cover.setdefault(grant.identity_id, {})
            held[grant.department_id] = max(held.get(grant.department_id, end), end)
    return cover


def upgrade():
    connection = op.get_bind()
    moment = datetime.now(timezone.utc)
    departments_by_org = {}
    for row in connection.execute(sa.select(organisation.c.id, organisation.c.timezone, department.c.id.label('department_id'))
            .join(department, department.c.organisation_id == organisation.c.id)):
        departments_by_org.setdefault((row.id, row.timezone), set()).add(row.department_id)

    for (_, zone), departments in departments_by_org.items():
        today = moment.astimezone(ZoneInfo(zone)).date()
        grants = grants_for(connection, departments)
        cover = legacy_admin_cover(grants, today)
        explicit = [grant for grant in grants if grant.role == INSTALLATION_ROLE]
        if any(grant.identity_id in cover and grant.starts_on <= today < (grant.ends_on or date.max)
               for grant in explicit):
            continue
        anchor = min(departments)
        upcoming = {}
        for grant in explicit:
            if grant.department_id == anchor and grant.starts_on > today:
                upcoming[grant.identity_id] = min(upcoming.get(grant.identity_id, date.max), grant.starts_on)
        for identity_id, held in sorted(cover.items()):
            if held.keys() != departments:
                continue
            # Match legacy expiry and leave any already scheduled grant on the same binding scope intact.
            end = min(min(held.values()), upcoming.get(identity_id, date.max))
            grant_id = str(uuid4())
            connection.execute(binding.insert().values(id=grant_id, revision=1, created_at=moment,
                identity_id=identity_id, department_id=anchor, role=INSTALLATION_ROLE, starts_on=today,
                ends_on=None if end == date.max else end, revoked=False))
            connection.execute(audit.insert().values(id=str(uuid4()), revision=1, created_at=moment,
                department_id=anchor, actor_id=identity_id, action='role.grant', target_id=grant_id,
                reason='Preserve existing organisation settings authority during upgrade',
                detail={'role': INSTALLATION_ROLE, 'source': 'migration'}, correlation_id=revision))


def downgrade():
    raise RuntimeError('Forward-only migration: retain installation administrator grants and their audit history')

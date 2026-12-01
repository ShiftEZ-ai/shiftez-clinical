"""Scope definition history revisions to the department that owns the definition."""
from alembic import op
import sqlalchemy as sa


revision = '0164_definition_history_scope'
down_revision = '0163_service_location_codes'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'

LEGACY_KEY = 'definition_history_kind_object_id_object_revision_key'
SCOPED_KEY = 'uq_definition_history_department_object_revision'
KEY_COLUMNS = ('department_id', 'kind', 'object_id', 'object_revision')


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.create_unique_constraint(SCOPED_KEY, 'definition_history', KEY_COLUMNS)
        op.drop_constraint(LEGACY_KEY, 'definition_history', type_='unique')
        return
    if bind.dialect.name != 'sqlite':
        raise RuntimeError('Unsupported database dialect')

    foreign_keys = bind.exec_driver_sql('PRAGMA foreign_keys').scalar_one()
    legacy_alter = bind.exec_driver_sql('PRAGMA legacy_alter_table').scalar_one()
    # Leadership evidence references this table. Preserve its FK and trigger through the batch copy.
    with op.get_context().autocommit_block():
        try:
            bind.exec_driver_sql('PRAGMA foreign_keys=OFF')
            bind.exec_driver_sql('PRAGMA legacy_alter_table=ON')
            bind.exec_driver_sql('SAVEPOINT scope_definition_history')
            try:
                _replace_sqlite_key(bind)
                if bind.exec_driver_sql('PRAGMA foreign_key_check').first() is not None:
                    raise RuntimeError('Definition history migration failed its foreign-key check')
            except BaseException:
                bind.exec_driver_sql('ROLLBACK TO SAVEPOINT scope_definition_history')
                raise
            finally:
                bind.exec_driver_sql('RELEASE SAVEPOINT scope_definition_history')
        finally:
            bind.exec_driver_sql(f'PRAGMA legacy_alter_table={legacy_alter}')
            bind.exec_driver_sql(f'PRAGMA foreign_keys={foreign_keys}')


def _replace_sqlite_key(bind):
    metadata = sa.MetaData(naming_convention={'uq': '%(table_name)s_%(column_0_N_name)s_key'})
    table = sa.Table('definition_history', metadata, autoload_with=bind)
    keys = {constraint.name: tuple(constraint.columns.keys()) for constraint in table.constraints
            if isinstance(constraint, sa.UniqueConstraint)}
    # The savepoint can commit before Alembic stamps the revision.
    if LEGACY_KEY not in keys and keys.get(SCOPED_KEY) == KEY_COLUMNS:
        return
    triggers = bind.exec_driver_sql("SELECT sql FROM sqlite_schema WHERE type='trigger' "
                                    "AND tbl_name='definition_history' ORDER BY name").scalars().all()
    with op.batch_alter_table('definition_history', copy_from=table) as batch:
        batch.drop_constraint(LEGACY_KEY, type_='unique')
        batch.create_unique_constraint(SCOPED_KEY, KEY_COLUMNS)
    for trigger in triggers:
        bind.exec_driver_sql(trigger)


def downgrade():
    raise RuntimeError('Forward-only migration: retain department-scoped definition history')

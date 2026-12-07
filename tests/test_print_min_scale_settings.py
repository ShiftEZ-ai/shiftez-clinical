"""Department readability floor (`print_min_scale`) validation, /api/me exposure, Undo, audit trail and tenant isolation."""
import copy
import math
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import fingerprint
from packages.contracts import schemas as s


def _base_payload(me, **extra):
    org, dept = me['organisation'], me['department']
    return {
        'department_name': dept['name'],
        'department_revision': dept['revision'],
        'organisation_name': org['name'],
        'timezone': org['timezone'],
        'week_start': org['week_start'],
        'reason': 'Update minimum print scale',
        **extra,
    }


def test_print_min_scale_defaults_save_reload_audit_undo_and_preserves_inputs(h):
    workspace = h.workspace()
    me = h.get('admin', '/api/me')
    org, dept = me['organisation'], me['department']
    assert dept['print_min_scale'] == s.PRINT_MIN_SCALE_DEFAULT == 0.8

    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, dept['id'])
        department.display_settings = {'names_default': 'short', 'generation_controls': {'extension_minutes': 10}}
        before = copy.deepcopy(department.display_settings)
        current = fingerprint(db, db.get(m.Workspace, workspace['id']))

    payload = _base_payload(me, print_min_scale=0.72)
    h.command('staff', 'department.settings', payload, dept['id'], org['revision'], status=403)
    h.command('admin', 'department.settings', payload, str(uuid.uuid4()), org['revision'], status=404)

    saved = h.command('admin', 'department.settings', payload, dept['id'], org['revision'])
    assert saved['department']['print_min_scale'] == 0.72
    assert saved['department']['display_settings'] == {**before, 'print_min_scale': 0.72}
    assert saved['previous']['print_min_scale'] == s.PRINT_MIN_SCALE_DEFAULT
    assert saved['organisation']['revision'] == org['revision']
    assert saved['organisation']['name'] == org['name']
    assert h.get('coordinator', '/api/me')['department']['print_min_scale'] == 0.72

    # Stale department revision is rejected.
    h.command('admin', 'department.settings', payload, dept['id'], org['revision'], status=409)

    # Omitting or passing None keeps the stored readability floor unchanged.
    for omitted in ('omit', None):
        older = {k: v for k, v in payload.items() if k != 'print_min_scale'}
        older['department_revision'] = saved['department']['revision']
        if omitted is None:
            older['print_min_scale'] = None
        kept = h.command('admin', 'department.settings', older, dept['id'], org['revision'])
        assert kept['department']['print_min_scale'] == 0.72
        assert kept['department'] == saved['department']

    # Saving unrelated display settings via department.display retains print_min_scale.
    displayed = h.command('admin', 'department.display', {'reason': 'Change names default', 'names_default': 'code'},
                          dept['id'], saved['department']['revision'])
    assert displayed['department']['print_min_scale'] == 0.72
    assert displayed['department']['display_settings']['print_min_scale'] == 0.72

    # Solver inputs/fingerprint remain intact and audit history records department_settings + display_settings_versions.
    with transaction(h.app.state.engine) as db:
        assert fingerprint(db, db.get(m.Workspace, workspace['id'])) == current
        dept_history = list(db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.kind == 'department_settings',
            m.DefinitionHistory.object_id == dept['id'],
        ).order_by(m.DefinitionHistory.created_at.desc())))
        assert dept_history and dept_history[0].snapshot['display_settings']['print_min_scale'] == 0.72
        display_versions = list(db.scalars(select(m.DisplaySettingsVersion).where(
            m.DisplaySettingsVersion.department_id == dept['id'],
        ).order_by(m.DisplaySettingsVersion.revision.desc())))
        assert any(v.definition.get('print_min_scale') == 0.72 for v in display_versions)

    # Undo restores the previous floor (default 0.8).
    undo_payload = {**saved['previous'], 'department_revision': displayed['department']['revision'],
                    'reason': 'Undo minimum print scale'}
    undone = h.command('admin', 'department.settings', undo_payload, dept['id'], org['revision'])
    assert undone['department']['print_min_scale'] == s.PRINT_MIN_SCALE_DEFAULT
    assert h.get('staff', '/api/me')['department']['print_min_scale'] == s.PRINT_MIN_SCALE_DEFAULT


@pytest.mark.parametrize('bad', [0.59, 0.0, -0.5, 1.01, 2.0, True, False, '0.8', math.nan, math.inf, -math.inf])
def test_print_min_scale_rejects_out_of_range_and_non_numeric_values(h, bad):
    me = h.get('admin', '/api/me')
    with pytest.raises(ValidationError):
        s.DepartmentSettingsInput.model_validate(_base_payload(me, print_min_scale=bad))
    if not (isinstance(bad, float) and not math.isfinite(bad)):
        h.command('admin', 'department.settings', _base_payload(me, print_min_scale=bad),
                  me['department']['id'], me['organisation']['revision'], status=422)


@pytest.mark.parametrize('good', [0.6, 0.75, 0.8, 1, 1.0])
def test_print_min_scale_accepts_canonical_bounds(h, good):
    me = h.get('admin', '/api/me')
    parsed = s.DepartmentSettingsInput.model_validate(_base_payload(me, print_min_scale=good))
    assert parsed.print_min_scale == float(good)


def test_print_min_scale_is_isolated_per_department(h):
    me = h.get('admin', '/api/me')
    org, dept = me['organisation'], me['department']
    # Create a second department in the same organisation; changing dept A must not alter dept B.
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=org['id'], name='Other department (test)', weekend_days=[5, 6])
        db.add(other)
        db.flush()
        other_id = other.id
    saved = h.command('admin', 'department.settings', _base_payload(me, print_min_scale=0.65),
                      dept['id'], org['revision'])
    assert saved['department']['print_min_scale'] == 0.65
    # Admin of dept A cannot modify dept B without being scoped to dept B.
    h.command('admin', 'department.settings', _base_payload(me, print_min_scale=0.9),
              other_id, org['revision'], status=404)
    with transaction(h.app.state.engine) as db:
        other_row = db.get(m.Department, other_id)
        assert (other_row.display_settings or {}).get('print_min_scale') is None

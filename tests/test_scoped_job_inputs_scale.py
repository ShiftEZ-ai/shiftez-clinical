"""Representative acquisition and coupled salvage measurement, without a new timing limit."""
import copy
import json
import time
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Date, DateTime, event, insert, inspect, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import domain_snapshot, snapshot_inputs
from packages.domain.input_manifest import manifest
from packages.domain.proposal_reconciliation import reconcile
from packages.domain.time import aware
from .scheduler_departments import department


def records(model, rows):
    columns = {column.key: column for column in inspect(model).columns if column.key != 'seq'}
    for row in rows:
        value = {key: child for key, child in row.items() if key in columns}
        for key, child in value.items():
            if isinstance(child, str) and isinstance(columns[key].type, DateTime):
                value[key] = aware(child)
            elif isinstance(child, str) and isinstance(columns[key].type, Date):
                value[key] = date.fromisoformat(child)
        yield value


@pytest.mark.postgres
def test_representative_manifest_and_coupled_salvage_measurement(pg, monkeypatch):
    import resource
    from packages.domain import proposal_reconciliation
    options = proposal_reconciliation.GenerationOptions
    class MeasurementOptions:
        def __init__(self, value):
            self.value = options.model_validate(value)
        @classmethod
        def model_validate(cls, value):
            # First measurement exhausted 60s (92s elapsed / 8.1 CPU) on the shared host.
            # Relax only this measurement; production retains its configured diagnostic allowance.
            return cls(value)
        def __getattr__(self, key):
            return 600 if key == 'diagnostic_seconds' else getattr(self.value, key)
    monkeypatch.setattr(proposal_reconciliation, 'GenerationOptions', MeasurementOptions)
    rule = pg.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'})
    # The draft captures place capacity on creation. Allow the parallel clinics before taking that baseline.
    with transaction(pg.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Location).where(m.Location.department_id == pg.seed['department_id'])):
            row.capacity = 1000
    data, _ = department(pg, 7101, people=150, days=30, clinics=8, rules='none', leave_rate=0)
    data['shifts'] = data['shifts'][:500]
    with transaction(pg.app.state.engine, write=True) as db:
        for model, rows in ((m.Person, data['people'].values()), (m.Membership, data['memberships']),
                            (m.Eligibility, data['eligibilities']), (m.CapabilityGrant, data['grants'])):
            existing = set(db.scalars(select(model.id)))
            values = [row for row in records(model, rows) if row['id'] not in existing]
            if values:
                db.execute(insert(model), values)
        db.execute(insert(m.Shift), list(records(m.Shift, data['shifts'])))
        db.execute(insert(m.ShiftService), [{'shift_id': row['id'], 'service_id': sid}
            for row in data['shifts'] for sid in row['service_ids']])
        # Acquisition follows replaces_id from the live rule and excludes unrelated retired rows.
        source = next(row for row in data['policies'] if row['id'] == rule['id'])
        history = []
        previous = None
        for _ in range(1000):
            version = {**source, 'id': str(uuid4()), 'status': 'retired', 'active': False,
                       'definition': {**source['definition'], 'replaces_id': previous}}
            history.append(version)
            previous = version['id']
        db.execute(insert(m.Policy), list(records(m.Policy, history)))
        policy = db.get(m.Policy, rule['id'])
        policy.definition = {**policy.definition, 'replaces_id': previous}
        db.get(m.Department, pg.seed['department_id']).generation_defaults = {'diagnostic_seconds': 60}
    statements = []
    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)
    event.listen(pg.app.state.engine, 'before_cursor_execute', capture)
    started, cpu = time.monotonic(), time.process_time()
    try:
        with transaction(pg.app.state.engine) as db:
            inputs = snapshot_inputs(db, db.get(m.Organisation, pg.seed['organisation_id']))
            frozen = domain_snapshot(db, db.get(m.Workspace, data['workspace']['id']), shared_inputs=inputs)
    finally:
        event.remove(pg.app.state.engine, 'before_cursor_execute', capture)
    acquisition = {'wall_seconds': time.monotonic() - started, 'cpu_seconds': time.process_time() - cpu,
                   'sql_statements': len(statements)}
    # Count only this rule's versions read during acquisition, before the draft resolves the rules in force.
    version_ids = {row['id'] for row in history} | {rule['id']}
    acquired_versions = version_ids.intersection(row['id'] for row in inputs['policies'])
    assert acquired_versions == version_ids
    current = copy.deepcopy(frozen)
    live = next(row for row in current['policies'] if row['id'] == rule['id'])
    assert live['status'] == 'active' and live['active'] and live['definition']['rule']['maximum'] == 2
    live['definition']['rule']['maximum'] = 1
    started, cpu = time.monotonic(), time.process_time()
    current['input_manifest'] = manifest(current)
    current['fingerprint'] = current['input_manifest']['token']
    projection = {'wall_seconds': time.monotonic() - started, 'cpu_seconds': time.process_time() - cpu}
    shifts = [row for row in current['shifts'] if row['id'] in current['focus_ids']]
    assert data['people'].keys() <= current['people'].keys()
    assert {row['id'] for row in data['shifts']} <= {row['id'] for row in shifts}
    first = next(row for row in shifts if row['assignment_type_id'] == data['shifts'][0]['assignment_type_id'])
    second = next(row for row in shifts if row['assignment_type_id'] == first['assignment_type_id']
                  and aware(row['start']).date() == aware(first['start']).date() + timedelta(days=1))
    result = {'removals': [], 'additions': [{'shift_id': row['id'], 'participant': {
        'person_id': pg.seed['people'][0], 'start': row['start'], 'end': row['end']}} for row in (first, second)]}
    started, cpu = time.monotonic(), time.process_time()
    plan = reconcile(current, frozen, result, [0, 1], [],
                     subset_search_percent=pg.settings.proposal_subset_search_percent)
    measurement = {'people': len(current['people']), 'sessions': len(shifts), 'rules_including_history': len(acquired_versions),
        'acquisition': acquisition, 'projection': projection,
        'coupled_reconciliation': {'wall_seconds': time.monotonic() - started, 'cpu_seconds': time.process_time() - cpu,
            'status': plan['status'], 'solver_status': plan['solver_status'], 'retained': len(plan['addition_indexes'])},
        'process_maxrss': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        'note': 'Shared-host observations, not a calibrated CPU budget. One native worker; test-only 600s allowance after initial 60s UNKNOWN; product settings unchanged.'}
    Path('.run').mkdir(exist_ok=True)
    Path('.run/BE-1-scale.json').write_text(json.dumps(measurement, indent=2))
    assert len(current['people']) >= 150 and len(shifts) >= 500 and len(acquired_versions) >= 1000
    assert acquisition['sql_statements'] < len(current['people'])
    assert len(plan['addition_indexes']) == 1, measurement
    assert plan['retention_optimal']

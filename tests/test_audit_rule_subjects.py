"""The audit log names the rule revision touched by each change."""
import csv
import io
from urllib.parse import quote
from uuid import uuid4

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import audit_log, bulk
from .governance_support import identity
from .test_bulk import preview
from .test_bulk_reverse_transitions import REASON, proposal, transition
from .test_policy_transition_approvals import settings


@pytest.fixture(params=['snapshot', 'legacy'])
def audit_format(request, monkeypatch):
    if request.param == 'legacy':
        detail = audit_log.subject_detail

        def old_detail(db, kind, result, **kwargs):
            result = detail(db, kind, result, **kwargs)
            if kind.startswith(('policy.', 'rule.')):
                result.pop('target_label', None)
            return result

        monkeypatch.setattr(audit_log, 'subject_detail', old_detail)
        monkeypatch.setattr(bulk, 'subject_detail', old_detail)
    return request.param


def test_lifecycle_names_each_rule_revision_in_history_and_csv(h, audit_format):
    rule = h.command('coordinator', 'rule.propose', {'catalogue_id': 'duties_per_week',
        'lines': [{'id': str(uuid4()), 'numbers': {'max': {'value': 5}}}], **REASON})['record']
    declined = transition(h, 'coordinator', 'policy.decline', rule)['record']
    restored = transition(h, 'coordinator', 'policy.restore_proposal', declined)['record']
    active = transition(h, 'approver', 'policy.activate', restored)['record']
    settings(h, 2)
    identity(h, 'second_approver', ['approver'])
    assert not transition(h, 'approver', 'policy.retire', active)['approval']['complete']
    transition(h, 'approver', 'policy.withdraw_approval', active)
    assert not transition(h, 'second_approver', 'policy.retire', active)['approval']['complete']
    retired = transition(h, 'approver', 'policy.retire', active)['record']
    assert not transition(h, 'approver', 'policy.restore', retired)['approval']['complete']
    reactivated = transition(h, 'second_approver', 'policy.restore', retired)['record']

    query = f'action=policy&action=rule&target_id={rule["id"]}'
    rows = h.get('auditor', '/api/audit?people=false&' + query)['events']
    expected = [
        ('policy.restore', 'restored', reactivated),
        ('policy.restore_pending', 'approved a pending restoration of', retired),
        ('policy.retire', 'retired', retired),
        ('policy.retire_pending', 'approved a pending retirement of', active),
        ('policy.withdraw_approval', 'withdrew an approval to retire or restore', active),
        ('policy.retire_pending', 'approved a pending retirement of', active),
        ('policy.activate', 'activated', active),
        ('policy.restore_proposal', 'restored the proposal for', restored),
        ('policy.decline', 'declined', declined),
        ('rule.propose', 'proposed', rule),
    ]
    assert len(rows) == len(expected)
    for event, (action, verb, saved) in zip(rows, expected):
        label = f'{saved["name"]} v{saved["revision"]}'
        assert (event['action'], event['target_label'], event['summary']) == (action, label, f'{verb} {label}')
        assert event['detail'].get('target_label') == (label if audit_format == 'snapshot' else None)
    response = h.client('auditor').get('/api/audit.csv?' + query)
    assert response.status_code == 200
    assert [row['what_changed'] for row in csv.DictReader(io.StringIO(response.text))] == [
        row['summary'] for row in rows]
    if audit_format == 'snapshot':
        matches = h.get('auditor', '/api/audit?people=false&q=' + quote(rows[0]['target_label']))['events']
        assert [row['id'] for row in matches] == [rows[0]['id']]


def test_consecutive_bulk_rule_actions_keep_both_subjects(h, audit_format):
    rules = [proposal(h, name=name) for name in ('Workload limit', 'Duty limit')]
    response = h.command('approver', 'bulk.apply', {'item_kind': 'policy.decline', 'items': [
        {'target_id': rule['id'], 'expected_revision': rule['revision'], 'payload': REASON} for rule in rules], **REASON})
    assert response['count'] == 2
    undo = response['undo']
    assert h.command('approver', undo['kind'], undo['payload'])['count'] == 2
    events = h.get('auditor', '/api/audit?fold=true&action=policy&people=false')['events']
    found = {(row['action'], row['target_label'], row['count']) for row in events}
    assert found == {(action, f'{rule["name"]} v{revision}', 1) for rule in rules for action, revision in (
        ('policy.create', 1), ('policy.decline', 2), ('policy.restore_proposal', 3))}


def test_a_bulk_edit_names_the_proposal_instead_of_the_previous_revision(h, audit_format):
    line_id = str(uuid4())
    rule = h.command('coordinator', 'rule.propose', {'catalogue_id': 'duties_per_week',
        'lines': [{'id': line_id, 'numbers': {'max': {'value': 5}}}], **REASON})['record']
    active = transition(h, 'approver', 'policy.activate', rule)['record']
    change = {'item_kind': 'rule.propose', 'selection': {'collection': 'policy_lines', 'where': {
        'filters': {'policy_id': [active['id']], 'id': [line_id]}}},
        'changes': [{'field': 'note', 'how': 'set', 'value': 'Updated limit explanation'}], **REASON}
    checked = preview(h, 'coordinator', change)
    result = h.command('coordinator', 'bulk.apply', change, expected_fingerprint=checked['fingerprint'])
    saved = result['items'][0]['results'][0]['record']
    assert (active['revision'], saved['revision']) == (2, 1)
    events = h.get('auditor', '/api/audit?people=false&action=rule')['events']
    event = next(row for row in events if row['detail'].get('batch_id') == result['batch_id'])
    assert event['summary'] == f'proposed {saved["name"]} v1'


def test_legacy_event_without_receipt_uses_the_revision_at_the_time(h):
    rule = proposal(h, name='Workload limit')
    declined = transition(h, 'coordinator', 'policy.decline', rule)['record']
    with transaction(h.app.state.engine, write=True) as db:
        for target in (rule['id'], str(uuid4())):
            db.add(m.AuditEvent(department_id=h.seed['department_id'], actor_id=h.seed['identities']['coordinator'],
                action='policy.decline', target_id=target, reason='Old audit entry', detail={},
                correlation_id='synthetic-old-rule-entry'))
    transition(h, 'coordinator', 'policy.restore_proposal', declined)
    rows = h.get('auditor', '/api/audit?people=false&q=Old%20audit%20entry')['events']
    assert {row['target_label']: row['summary'] for row in rows} == {
        'Workload limit v2': 'declined Workload limit v2', None: 'declined a rule'}

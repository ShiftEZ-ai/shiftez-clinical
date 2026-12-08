"""Revision-bound approval of reductions to the duty type's own staffing limits."""
from typing import Literal

from sqlalchemy import exists, select
from sqlalchemy.orm import aliased

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from . import independence
from .common import expected, history_version, scoped

KIND = 'duty_staffing_proposal'
CATALOGUE = 'assignment_types'


class StaffingDecision(s.Decision):
    catalogue: Literal['assignment_types']


def handles(kind, payload):
    return kind in {'rule.propose', 'policy.activate', 'policy.decline'} and payload.get('catalogue') == CATALOGUE


def _current(entry, duty):
    return (entry and entry.snapshot['status'] == 'proposed'
            and entry.snapshot['source_revision'] == duty.revision)


def _append(db, actor, duty, latest, reason, snapshot):
    entry = m.DefinitionHistory(id=m.uid(), department_id=actor.department_id, kind=KIND,
        object_id=duty.id, object_revision=latest.object_revision + 1 if latest else 1,
        reason=reason, actor_id=actor.identity_id, snapshot=snapshot,
        batch_id=db.info.get('bulk', {}).get('batch_id'))
    db.add(entry)
    return entry


def _summary(entry):
    return {'id': entry.id, 'revision': entry.object_revision, 'duty_type_id': entry.object_id,
            'source_revision': entry.snapshot['source_revision'], 'reason': entry.reason}


def _same_person(db, proposal, reviewer):
    return reviewer in (proposal.snapshot['proposer'], independence.person_key(db, proposal.actor_id))


def propose(db, actor, duty, value, reason):
    latest = history_version(db, actor, KIND, duty.id)
    require(not _current(latest, duty), 'PROPOSAL_WAITING',
            'A staffing change for this duty type is already waiting for approval. Review or decline it in Rules.', 409)
    entry = _append(db, actor, duty, latest, reason, {'status': 'proposed', 'source_revision': duty.revision,
        'proposer': independence.person_key(db, actor.identity_id), 'value': value.model_dump(mode='json')})
    proposal = _summary(entry)
    return {'record': record(duty), 'staffing_proposal': proposal, 'affected_count': 0,
            'undo': {'kind': 'policy.decline', 'target_id': entry.id, 'expected_revision': entry.object_revision,
                     'payload': {'catalogue': CATALOGUE, 'reason': 'Withdraw the staffing proposal'}},
            'message': 'Staffing change sent for independent approval. The current limits still apply.'}


def transition(db, actor, command):
    from . import catalogue
    from .policies import _require_independent_safety_change

    activate = command.kind == 'policy.activate'
    if activate:
        require_role(actor, 'approver')
    else:
        require_role(actor, 'admin', 'approver')
    value = StaffingDecision.model_validate(command.payload)
    proposal = scoped(db, m.DefinitionHistory, command.target_id, actor)
    require(proposal.kind == KIND and proposal.snapshot['status'] == 'proposed',
            'NOT_FOUND', 'Staffing proposal not found', 404)
    duty = scoped(db, m.AssignmentType, proposal.object_id, actor)
    require(command.expected_revision is not None, 'REVISION_REQUIRED', 'Use the current proposal revision', 428)
    require(command.expected_revision == proposal.object_revision, 'STALE_REVISION',
            'The staffing proposal changed. Open it again to review.', 409)
    latest = history_version(db, actor, KIND, duty.id)
    require(latest.id == proposal.id, 'WORKFLOW_STATE', 'This staffing proposal is no longer waiting for approval', 409)
    if activate:
        expected(duty, proposal.snapshot['source_revision'])
        _require_independent_safety_change(_same_person(db, proposal, independence.person_key(db, actor.identity_id)))
        saved = catalogue.write_catalogue(db, actor, s.Command(kind='catalogue.update',
            target_id=duty.id, expected_revision=proposal.snapshot['source_revision'],
            payload={'catalogue': CATALOGUE, 'value': proposal.snapshot['value'], 'reason': value.reason}),
            update=True, staffing_proposal=proposal)
        if actor.permits('admin'):
            saved['undo'] = {'kind': 'catalogue.update', 'target_id': duty.id, 'expected_revision': duty.revision,
                'payload': {'catalogue': CATALOGUE, 'value': saved['previous_value'], 'reason': 'Undo staffing activation'}}
    else:
        saved = {'record': record(duty), 'message': 'Staffing proposal declined. The current limits still apply.'}
    status = 'active' if activate else 'retired'
    _append(db, actor, duty, latest, value.reason, {'status': status,
        'source_revision': proposal.snapshot['source_revision'], 'proposal_id': proposal.id})
    return {**saved, 'staffing_decision': {**_summary(proposal), 'status': status}}


def pending(db, actor, duty_type_id=None):
    require_role(actor, 'admin', 'approver')
    if duty_type_id is not None:
        scoped(db, m.AssignmentType, duty_type_id, actor)
    h, later, duty = m.DefinitionHistory, aliased(m.DefinitionHistory), m.AssignmentType
    query = (select(h, duty, m.Identity)
        .select_from(h).join(duty, duty.id == h.object_id).join(m.Identity, m.Identity.id == h.actor_id)
        .where(h.kind == KIND, h.department_id == actor.department_id, duty.department_id == actor.department_id,
               h.snapshot['status'].as_string() == 'proposed',
               h.snapshot['source_revision'].as_integer() == duty.revision,
               ~exists().where(later.department_id == h.department_id, later.kind == h.kind,
                   later.object_id == h.object_id, later.object_revision > h.object_revision))
        .order_by(duty.name, duty.id))
    if duty_type_id is not None:
        query = query.where(duty.id == duty_type_id)
    reviewer = independence.person_key(db, actor.identity_id)
    return [{'proposal': _summary(entry), 'current': record(row), 'proposed': entry.snapshot['value'],
             'may_approve': actor.permits('approver') and not _same_person(db, entry, reviewer)}
            for entry, row, _proposer in db.execute(query)]

"""Advance linked drafts through ordinary generation and apply, one lease at a time."""
from dataclasses import dataclass
from typing import Annotated

from pydantic import Field
from sqlalchemy import or_, select, text
from sqlalchemy.orm import aliased, defer, load_only

from apps.api import live, models as m
from apps.api.auth import Actor, current_roles, require_role
from apps.api.db import transaction
from apps.api.errors import Problem, require
from apps.api.snapshots import context_draft_hint, context_draft_hints, currency_match, preparation_stamp, snapshot_hash
from packages.contracts import schemas as s
from packages.domain.generation_outcome import generation_outcome, solver_status
from packages.domain.solver_control import SolverControl

from . import generation_reconciliation as reconciliation, jobs
from .common import scoped
from .planning import chunks, draft
from .workspace_access import require_edit, require_visible

KIND = 'generation_sequence'
BINDING = '_generation_sequence'


class StepInput(s.Schema):
    workspace_id: s.ID
    expected_revision: Annotated[int, Field(ge=1)]
    generation_options: s.GenerationOptions | None = None


class SequenceInput(s.Schema):
    steps: Annotated[list[StepInput], Field(min_length=2)]
    reason: s.Reason


def ready_to_lease():
    active = aliased(m.Job)
    waiting = select(active.id).where(
        active.id == m.Job.result['step_job_id'].as_string(), active.department_id == m.Job.department_id,
        active.kind == 'generation', active.status.in_(('queued', 'running')),
    ).exists()
    return or_(m.Job.kind != KIND, ~waiting)


def step_key(sequence_id, index):
    return f'generation-sequence:{sequence_id}:{index}'


def sequence_actor(db, sequence):
    department = db.get(m.Department, sequence.department_id)
    identity = db.get(m.Identity, sequence.requested_by)
    require(identity is not None and not identity.disabled, 'ACCESS_REVOKED', 'The requester no longer has access', 403)
    actor = Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                  current_roles(db, identity.id, department.id), identity.person_id, 'worker')
    require(actor.permits('coordinator'), 'ACCESS_REVOKED', 'The requester no longer has access', 403)
    db.info['workspace_actor'] = actor
    spec = sequence.input_snapshot
    terminal = scoped(db, m.Workspace, spec['steps'][-1]['workspace_id'], actor)
    access = require_edit(db, actor, terminal)
    if spec.get('private') or access['visibility'] == 'private':
        db.info.setdefault('private_workspace_ids', set()).add(terminal.id)
        db.info['_private_sequence_apply'] = True
    return actor


def check_previous(db, workspace, binding):
    if binding is not None and (previous := binding['previous']) is not None:
        current = context_draft_hint(db, workspace).get('context_draft') or {}
        require(current.get('id') == previous['id'] and current.get('content_revision') == previous['content_revision'],
                'STALE_INPUTS', 'The applied earlier draft changed before this step finished', 409)


def step_request(step):
    return s.JobInput(workspace_id=step['workspace_id'], kind='generation',
                      generation_options=step.get('generation_options'))


def enqueue(db, actor, sequence, index, settings, previous=None, resolved_options=None):
    step = sequence.input_snapshot['steps'][index]
    value = step_request(step)
    command = s.Command(kind='job.create', target_id=step['workspace_id'],
                        expected_revision=step['expected_revision'],
                        payload=value.model_dump(mode='json', exclude_unset=True, exclude_none=True))
    job_id = jobs.create_job(db, actor, command, settings)['job']['id']
    job = scoped(db, m.Job, job_id, actor)
    if resolved_options is not None:
        require(job.input_snapshot['generation_options'] == resolved_options,
                'STALE_INPUTS', 'The next draft scheduling options changed during the check', 409)
    job.input_snapshot = {**job.input_snapshot, BINDING: {
        'id': sequence.id, 'step_index': index, 'previous': previous,
    }}
    live.signal(db, actor.department_id, scope='jobs', id=job_id)
    sequence.result = {'step_index': index, 'step_job_id': job_id, 'attempt_base': sequence.attempts}
    sequence.status = 'queued'


def start(db, actor, command, settings):
    value = SequenceInput.model_validate(command.payload)
    require(settings.generation_engine == 'cp_sat', 'SOLVER_UNAVAILABLE',
            'Linked scheduling requires the constraint scheduler', 409)
    workspaces = [draft(db, actor, step.workspace_id, step.expected_revision) for step in value.steps]
    contexts = context_draft_hints(db, workspaces[1:])
    for earlier, later in zip(workspaces, workspaces[1:]):
        reconciliation.require_context_link(earlier, later, contexts.get(later.id, {}))
    payload = value.model_dump(mode='json', exclude={'reason'}, exclude_unset=True, exclude_none=True)
    if db.info.get('private_workspace_ids'):
        payload['private'] = True
    sequence = m.Job(department_id=actor.department_id, workspace_id=workspaces[0].id,
                     requested_by=actor.identity_id, kind=KIND, input_snapshot=payload,
                     input_fingerprint=snapshot_hash(payload))
    db.add(sequence)
    db.flush()
    enqueue(db, actor, sequence, 0, settings)
    return {'sequence_id': sequence.id}


def lease(db, claim, *, worker_id, lock=False):
    job = db.get(m.Job, claim['id'], with_for_update=lock, populate_existing=True)
    return job if (job is not None and job.kind == KIND and job.department_id == claim['department_id']
                   and job.status == 'running' and job.attempts == claim['attempt'] and job.worker_id == worker_id) else None


def signal(db, sequence):
    sequence.revision += 1
    live.signal(db, live.job_topic(sequence.department_id, sequence.id), scope='jobs', id=sequence.id)


def stop(db, sequence, status, code, reason, **evidence):
    sequence.status = 'cancelled' if status == 'cancelled' else 'failed'
    sequence.error_code, sequence.completed_at = code, m.now()
    sequence.result = {**sequence.result, 'outcome': status, 'reason': reason, **evidence}
    signal(db, sequence)


@dataclass
class StepCheck:
    job_id: str
    job_revision: int
    binding: dict
    workspace_stamp: dict
    continuation: s.ContinuationPreviewInput | None = None
    currency: tuple | None = None

    def require_current(self, db, actor, sequence):
        index = self.binding['step_index']
        require(sequence.result['step_index'] == index and sequence.result['step_job_id'] == self.job_id,
                'SEQUENCE_LEASE_LOST', 'This scheduling step is no longer current', 409)
        spec = sequence.input_snapshot['steps'][index]
        workspace = draft(db, actor, spec['workspace_id'], spec['expected_revision'])
        check_previous(db, workspace, self.binding)
        if self.continuation is not None:
            later = self.continuation
            draft(db, actor, later.later_workspace_id, later.later_revision)
            reconciliation.require_current_continuation(db, actor, later, self.currency)
        else:
            job = scoped(db, m.Job, self.job_id, actor, options=(
                load_only(m.Job.kind, m.Job.revision, m.Job.workspace_id, m.Job.created_at, m.Job.status),))
            require(job.revision == self.job_revision and currency_match(self.workspace_stamp, preparation_stamp(db, workspace)),
                    'STALE_INPUTS', 'The proposal or scheduling inputs changed during the check', 409)
            jobs.require_latest_run(db, job)


@dataclass
class StepOutcome:
    status: str
    code: str
    reason: str
    check: StepCheck | None = None
    evidence: dict | None = None

    @classmethod
    def refused(cls, problem, check=None, evidence=None):
        stale = problem.code.startswith('STALE_') or problem.code == s.RUN_SUPERSEDED
        return cls('stale' if stale else 'failed', problem.code, problem.message, check, evidence)


def finish(db, sequence, outcome):
    try:
        actor = sequence_actor(db, sequence)
        if outcome.check is not None:
            outcome.check.require_current(db, actor, sequence)
    except Problem as problem:
        outcome = StepOutcome.refused(problem)
    stop(db, sequence, outcome.status, outcome.code, outcome.reason, **(outcome.evidence or {}))


@dataclass
class ApplyStep:
    claim: dict
    worker_id: str
    check: StepCheck
    plan: dict
    next_options: dict | None

    @property
    def binding(self):
        return self.check.binding

    def authorize(self, db):
        sequence = lease(db, self.claim, worker_id=self.worker_id, lock=True)
        require(sequence is not None, 'SEQUENCE_LEASE_LOST', 'This scheduling step is no longer current', 409)
        actor = sequence_actor(db, sequence)
        self.check.require_current(db, actor, sequence)
        db.info[BINDING] = self.binding
        return actor

    def advance(self, db, actor, settings, reply):
        sequence = db.get(m.Job, self.binding['id'])
        receipt = reply['reconciliation']
        status = receipt['status']
        if status != 'applied':
            held = status == 'allocation_quality_held'
            stop(db, sequence, 'held' if held else 'stale', status,
                 'Allocation quality stopped this sequence' if held else 'This proposal could no longer be applied')
            return
        following = self.binding['step_index'] + 1
        if following < len(sequence.input_snapshot['steps']):
            enqueue(db, actor, sequence, following, settings, previous={
                'id': reply['workspace']['id'], 'content_revision': receipt['applied_content_revision'],
            }, resolved_options=self.next_options)
        else:
            sequence.status, sequence.completed_at = 'succeeded', m.now()
            sequence.result = {**sequence.result, 'outcome': 'applied'}
        signal(db, sequence)


def remaining_search(job):
    # The proof shares the completed child's remaining search allowance.
    control = SolverControl(search_control=lambda: job.search_control)
    options = s.GenerationOptions.model_validate(job.input_snapshot.get('generation_options') or {})
    control.search_budget = options.search_minutes * 60
    return control.remaining()


def run_step(engine, claim, settings, worker_id, cancelled):
    from apps.api.commands import _execute
    from .planning_groups import guard_generation

    reader = (engine.execution_options(isolation_level='REPEATABLE READ', postgresql_readonly=True)
              if engine.dialect.name == 'postgresql' else engine)
    with transaction(reader) as db:
        if engine.dialect.name == 'sqlite':
            db.execute(text('BEGIN'))
        sequence = lease(db, claim, worker_id=worker_id)
        if sequence is None:
            return None
        actor = sequence_actor(db, sequence)
        state, spec = sequence.result, sequence.input_snapshot
        index = state['step_index']
        job = scoped(db, m.Job, state['step_job_id'], actor)
        current = spec['steps'][index]
        require(job.kind == 'generation' and job.workspace_id == current['workspace_id']
                and job.requested_by == sequence.requested_by,
                'JOB_STATE', 'The generation job does not match the active step', 409)
        binding = job.input_snapshot.get(BINDING)
        require(binding is not None and (binding['id'], binding['step_index']) == (sequence.id, index),
                'JOB_STATE', 'The generation job is missing its sequence binding', 409)
        workspace = draft(db, actor, job.workspace_id, current['expected_revision'])
        check_previous(db, workspace, binding)
        check = StepCheck(job.id, job.revision, binding, preparation_stamp(db, workspace))
        result = job.result or {}
        if job.status == 'cancelled' or result.get('status') == 'cancelled':
            return StepOutcome('cancelled', 'CANCELLED', 'The active scheduling job was cancelled', check)
        if job.status != 'succeeded':
            error = job.error_code or 'JOB_STATE'
            outcome = 'stale' if error.startswith('STALE_') else 'failed'
            return StepOutcome(outcome, error, 'The active scheduling job did not finish successfully', check)
        status = result.get('status')
        evidence = {'generation_status': status, 'solver_status': solver_status(result)}
        if status == 'requirements_conflict' and evidence['solver_status'] == 'INFEASIBLE':
            return StepOutcome('failed', 'GENERATION_CONFLICT', 'The active draft has conflicting requirements',
                               check, evidence)
        candidate = generation_outcome(result)['candidate']
        if candidate == 'none':
            if status in {'needs_more_time', 'unknown_time_limit', 'requirements_conflict'}:
                return StepOutcome('inconclusive', 'GENERATION_UNKNOWN', 'The active draft has no proved candidate',
                                   check, evidence)
            return StepOutcome('failed', 'NO_CANDIDATE', 'The active draft has no complete scheduling proposal',
                               check, evidence)
        if candidate != 'valid' or status not in {'candidate_feasible', 'candidate_with_gaps'}:
            return StepOutcome('failed', 'INVALID_SEQUENCE_PROPOSAL',
                               'The active draft has a provisional or incomplete scheduling proposal', check, evidence)
        if result.get('input_fingerprint') != job.input_fingerprint:
            return StepOutcome('stale', 'STALE_INPUTS', 'The active proposal no longer matches its frozen inputs', check)
        proposal = s.GenerationApply(workspace_id=workspace.id, job_id=job.id, reason='Apply linked scheduling step')
        command = s.Command(kind='generation.apply', target_id=workspace.id,
                            expected_revision=workspace.revision, payload=proposal.model_dump(mode='json'))
        next_options = None
        try:
            plan = reconciliation.prepare(db, actor, command, full_check=True)
            validation = plan['validation']
            disposition = plan['receipt']['status']
            require(disposition != 'revalidation_required', 'STALE_INPUTS',
                    'The active proposal needs a fresh check before it can be applied', 409)
            held = disposition == 'allocation_quality_held'
            require(held or (disposition == 'ready' and validation.get('valid') is True
                    and not validation.get('scope') and (validation.get('quota_report') or {}).get('complete', True)),
                    'INVALID_SEQUENCE_PROPOSAL', 'This proposal does not satisfy a complete current rota check', 409)
            if not held and index + 1 < len(spec['steps']):
                next_step = spec['steps'][index + 1]
                later = draft(db, actor, next_step['workspace_id'], next_step['expected_revision'])
                value = step_request(next_step)
                defaults, _ = jobs.baseline_generation_context(db, later)
                next_options = jobs.resolve_generation_options(defaults, value.generation_options).model_dump(mode='json')
                continuation = s.ContinuationPreviewInput(proposal=proposal, earlier_revision=workspace.revision,
                    later_workspace_id=later.id, later_revision=next_step['expected_revision'])
                probe, currency = reconciliation.prepare_continuation(db, actor, continuation, plan=plan)
                check.continuation, check.currency = continuation, currency
                guard_generation(db, actor, later, probe, value)
                probe.update(generation_options=next_options, _generation_feasibility=True)
                budget = remaining_search(job)
        except Problem as problem:
            return StepOutcome.refused(problem, check)
    if check.continuation is not None:
        status, proof = reconciliation.solve_continuation(probe, cancelled=cancelled, budget_seconds=budget)
        if cancelled():
            return None
        if status == 'requirements_conflict' and proof == 'INFEASIBLE':
            return StepOutcome('failed', 'CONTINUATION_CONFLICT', 'The next draft has conflicting requirements',
                               check, {'solver_status': proof})
        if status != 'feasible' or proof not in {'FEASIBLE', 'OPTIMAL'}:
            return StepOutcome('inconclusive', 'CONTINUATION_UNKNOWN', 'The next draft could not be proved feasible',
                               check, {'solver_status': proof})
    if cancelled():
        return None
    step = ApplyStep(claim, worker_id, check, plan, next_options)
    _execute(engine, settings, None, None, step_key(binding['id'], binding['step_index']),
             command, claim['id'], generation_step=step)
    return None


def require_read_access(db, actor, sequence_id):
    """Check every step's visibility before reading the sequence or watching its job."""
    require_role(actor, 'coordinator')
    sequence = scoped(db, m.Job, sequence_id, actor, options=(load_only(
        m.Job.department_id, m.Job.kind, m.Job.requested_by, m.Job.input_snapshot, m.Job.status, m.Job.result,
        m.Job.error_code),))
    require(sequence.kind == KIND, 'NOT_FOUND', 'Scheduling sequence not found', 404)
    require(not sequence.input_snapshot.get('private') or sequence.requested_by == actor.identity_id,
            'NOT_FOUND', 'Scheduling sequence not found', 404)
    workspace_query = select(m.Workspace).where(m.Workspace.department_id == actor.department_id).options(
        defer(m.Workspace.validation), defer(m.Workspace.review_snapshot))
    workspace_ids = [step['workspace_id'] for step in sequence.input_snapshot['steps']]
    workspaces = {workspace.id: workspace for ids in chunks(workspace_ids)
                  for workspace in db.scalars(workspace_query.where(m.Workspace.id.in_(ids)))}
    for workspace_id in workspace_ids:
        require(workspace_id in workspaces, 'NOT_FOUND', 'Scheduling sequence not found', 404)
        require_visible(db, actor, workspaces[workspace_id])
    return sequence, workspaces


def read(db, actor, sequence_id):
    sequence, workspaces = require_read_access(db, actor, sequence_id)
    specs = sequence.input_snapshot['steps']
    state = sequence.result
    keys = [step_key(sequence.id, index) for index in range(state['step_index'] + 1)]
    R = m.CommandReceipt
    receipt = R.result['reconciliation']
    receipts = {row.key: row[1:] for batch in chunks(keys) for row in db.execute(
        select(R.key, R.id, R.result['sequence_job_id'].as_string(), receipt['status'].as_string(),
               receipt['applied_content_revision'].as_integer(), receipt['allocation_quality']).where(
            R.actor_id == sequence.requested_by, R.department_id == actor.department_id,
            R.command_kind == 'generation.apply', R.key.in_(batch)))}
    steps = []
    dependencies = context_draft_hints(db, list(workspaces.values()))
    previous, stale = None, False
    for index, spec in enumerate(specs):
        workspace_id = spec['workspace_id']
        value = {'workspace_id': workspace_id, 'expected_revision': spec['expected_revision']}
        if index < len(keys) and keys[index] in receipts:
            receipt_id, job_id, status, revision, allocation_quality = receipts[keys[index]]
            context = dependencies.get(workspace_id, {}).get('context_draft') or {}
            stale = stale or (previous is not None and (context.get('id'), context.get('content_revision')) != previous)
            value.update(job_id=job_id, apply_receipt_id=receipt_id, saved_content_revision=revision,
                         status=status, continuation_stale=stale)
            if allocation_quality is not None:
                value['allocation_quality'] = allocation_quality
            if revision is not None:
                previous = workspace_id, revision
        elif index == state['step_index']:
            value.update(job_id=state['step_job_id'])
        steps.append(value)
    return {'id': sequence.id, 'status': state.get('outcome', sequence.status), 'steps': steps,
            'step_index': state['step_index'], 'error_code': sequence.error_code,
            'reason': state.get('reason'), 'solver_status': state.get('solver_status'),
            'generation_status': state.get('generation_status'),
            'undo_guidance': 'Undo each apply separately, latest first.'}

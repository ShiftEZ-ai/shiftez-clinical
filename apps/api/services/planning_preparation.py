"""Rolled-back planning preparation; only exact current evidence may replay under the writer lock."""
import pickle
from copy import deepcopy
from dataclasses import dataclass, field
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import event
from apps.api import models as m
from apps.api.errors import require
from apps.api.snapshots import snapshot_hash
from packages.domain.input_manifest import manifest

# These handlers have no external side effects; their database preparation always rolls back.
KINDS = {'workspace.create', 'workspace.context', 'workspace.rule_adjust', 'workspace.target_override', 'workspace.undo', 'workspace.redo',
         'workspace.publish', 'workspace.restore', 'shift.create', 'shift.update', 'shift.action', 'shift.copy',
         'draft.move', 'draft.swap', 'series.expand', 'series.reconcile',
         'workspace.merge.preview', 'workspace.merge.apply',
         'publication.change', 'publication.change.undo', 'publication.changes.submit'}
# A preview of these commands reads nothing from its trial after its last check, so it needs one trial (``PreviewTrial``).
# A move or a swap compares that check with the rota inside the trial, so its preview still replays.
SINGLE_TRIAL_KINDS = frozenset({'shift.create', 'shift.update', 'shift.action', 'shift.copy', 'series.expand',
                                'series.reconcile', 'workspace.undo', 'workspace.redo'})
# Prepared checks for these commands are restored outside the writer so replay avoids deep-copying under the lock.
RESTORED_REPLAY_KINDS = SINGLE_TRIAL_KINDS | {'workspace.create'}


@dataclass
class PreviewTrial:
    """What one preview trial read and wrote, kept after it rolled back while its last checks compute with no lock held.

    ``evidence`` and ``events`` prove later that nothing the trial decided on has moved. ``conclusions`` has, for each
    deferred check in order, what the request still does with its result: ``conclude(db, workspace, computed)``."""
    evidence: dict
    events: list  # the clock-dependent occurrences of every snapshot this request's trials read
    conclusions: list = field(default_factory=list)
    before: dict | None = None
    sessions: list = field(default_factory=list)  # every session of the rota as the trial left it
    reply: dict | None = None


def command_id(db):
    state = db.info.get('_planning_preparation') if db is not None else None
    if state is None:
        return m.uid()
    state['next_id'] += 1
    return str(uuid5(NAMESPACE_URL, state['seed'] + ':' + str(state['next_id'])))


def command_time(db):
    state = db.info.get('_planning_preparation') if db is not None else None
    return state['at'] if state else m.now()


def bind(db, plan, *, replay=False):
    db.info['_planning_preparation'] = {**plan, 'snapshots': plan.setdefault('snapshots', {}),
                                       'inputs': plan.setdefault('inputs', {}),
                                       'input_tokens': plan.setdefault('input_tokens', {}),
                                       'validation_baselines': plan.setdefault('validation_baselines', {}),
                                       'prepared_snapshots': plan.setdefault('prepared_snapshots', {}),
                                       'summary_cache': plan.setdefault('summary_cache', {}),
                                       'expansion': plan.setdefault('expansion', {}),
                                       'next_snapshot': 0,
                                       'pending_checks': [], 'next_id': 0, 'next_check': 0, 'replay': replay}
    def assign_id(_db, row):
        if isinstance(row, m.Workspace) and row.id is None:
            row.id = command_id(db)
    event.listen(db, 'after_attach', assign_id)


def restore_replay(plan, within_deadline=lambda: None):
    # A replay attempt owns each restored graph. If the transaction retries,
    # consumed entries fall back to the original detached bytes. No restoration
    # starts once ``within_deadline`` refuses.
    def restored(entries):
        values = {}
        for index, data in entries:
            within_deadline()
            values[index] = pickle.loads(data)
        return values

    # A finished preview trial needs only its checks; should it have to replay, that pass restores the snapshots it reads.
    plan['restored_snapshots'] = {} if plan.get('trial') else restored(
        (index, entry[1]) for index, entry in plan.get('prepared_snapshots', {}).items())
    plan['restored_checks'] = restored((index, result) for index, (_, result) in enumerate(plan['checks']))


def may_stage(command):
    """Whether ``command`` can prepare its checks before its save, so one deadline covers it from admission.

    Read before authentication, so it never refuses: an approval whose decisions the schema rejects is not staged,
    and the handler refuses it in order, after authentication. Decisions and a merge's ``background`` count as the
    handler's schema reads them (``"false"`` and ``0`` are false), so a merge that runs in the request is staged."""
    from pydantic import ValidationError
    from packages.contracts import schemas as s
    schema = {'workspace.approve': s.ReviewDecisionInput, 'workspace.merge.preview': s.WorkspaceMergePreviewInput,
              'workspace.merge.apply': s.WorkspaceMergeApplyInput}.get(command.kind)
    if schema is not None:
        try:
            value = schema.model_validate(command.payload)
        except ValidationError:
            return False
        if command.kind != 'workspace.approve':
            return not value.background  # a background merge only queues its job; the worker checks it
        # Only rejected review items change the rota; the writer still needs the approval's completed check.
        return bool(value.rejected_review_item_ids or any(not decision.accept for decision in value.decisions))
    return command.kind in KINDS and command.kind != 'workspace.publish'


def write_deadline(engine):
    """One request's monotonic deadline, shared by its preparation passes, checks and final write."""
    from apps.api import db as database
    from apps.api.settings import Settings
    settings = engine.get_execution_options().get('rota_write_settings') or Settings()
    return database.time.monotonic() + settings.command_write_budget_ms / 1000


def preview_pass(engine, operation, *, deadline, context=None):
    """Run one rolled-back pass of a synchronous preview under the request's ``deadline``.

    PostgreSQL reads one snapshot per pass and takes row locks only, never the instance writer. Each statement keeps
    the configured lock limit, or the time left before ``deadline`` if that is shorter. A pass refused at the lock
    limit, which saved nothing, raises ``TrialLockBusy``: ``prepare_then_replay`` then starts a fresh pass, in a new
    transaction on a fresh snapshot, while time is left. Its checks are keyed by their inputs, so a pass that sees a
    changed rota refuses as stale instead of reusing them. Other errors are not retried.
    SQLite takes its single writer for each short pass, waiting for it within ``deadline``."""
    from apps.api.db import retry_write
    if engine.dialect.name != 'postgresql':
        return retry_write(engine, operation, attempts=1, deadline=deadline, context=context)
    from sqlalchemy.exc import OperationalError
    trial = engine.execution_options(isolation_level='REPEATABLE READ')

    def bounded(db):
        try:
            return operation(db)
        except OperationalError as error:
            if getattr(error.orig, 'sqlstate', None) == '55P03':
                raise TrialLockBusy() from error
            raise

    return retry_write(trial, bounded, attempts=1, deadline=deadline, serialize=False, context=context)


def prepare_then_replay(kind, attempt, *, deadline=None, restarts=3):
    """Compute each check between rolled-back attempts, then replay the checks in one short attempt.

    ``attempt(plan, replay)`` runs one transaction that rolls back its trial writes. It ends before any
    check computes, so no row or writer lock waits on a check. A pass refused at its lock limit
    (``TrialLockBusy``) starts again as it was. A serialization failure or deadlock restarts with fresh
    evidence; once ``restarts`` are used, or ``deadline`` passes, the request times out. No pass, check,
    restoration or serialization of a computed check starts after ``deadline``."""
    from apps.api.db import DatabaseWriteTimeout, _remaining
    from sqlalchemy.exc import OperationalError

    def within_deadline():
        if deadline is not None:
            _remaining(deadline)

    def run(plan, replay):
        while True:
            within_deadline()
            if replay and kind in RESTORED_REPLAY_KINDS:
                # Each replay pass owns the graphs it consumes; restore them before, never inside, its transaction.
                restore_replay(plan, within_deadline)
                within_deadline()  # restoring took time; the pass itself still starts before the deadline
            try:
                return attempt(plan, replay)
            except TrialLockBusy:
                continue

    for restart in range(restarts):
        plan = {'seed': m.uid(), 'at': m.now(), 'checks': [], 'kind': kind}
        try:
            while True:
                try:
                    run(plan, False)
                    break
                except ComputePreparation as pending:
                    for key, compute in [*pending.pending, (pending.key, pending.compute)]:
                        within_deadline()
                        computed = compute()
                        within_deadline()  # a check that outlasted the deadline is not serialized or kept
                        plan['checks'].append((key, pickle.dumps(computed, protocol=pickle.HIGHEST_PROTOCOL)
                                               if kind in RESTORED_REPLAY_KINDS else computed))
                    if pending.final:
                        break
                except RollbackPreparation:
                    break
            return run(plan, True)
        except OperationalError as error:
            if getattr(error.orig, 'sqlstate', None) not in {'40001', '40P01'}:
                raise
            if restart + 1 == restarts:
                raise DatabaseWriteTimeout() from None


def command_compute(db, kind, data, compute, *, options=None, final=False, input_token=None, defer=False,
                    refresh_on_replay=False):
    state = db.info.get('_planning_preparation')
    if state is None:
        return compute()
    partial = data.get('_partial')
    key = snapshot_hash({'kind': kind, 'manifest': input_token or manifest(data)['token'], 'focus': sorted(data['focus_ids']),
        'options': options, 'quota_subjects': sorted(data['quota_subjects']) if 'quota_subjects' in data else None,
        'partial': {**{k: sorted(partial[k]) for k in ('shifts', 'people')},
                    'complete': partial.get('complete'), 'previous': partial.get('previous')} if partial else None})
    index = state['next_check']
    state['next_check'] += 1
    if index == len(state['checks']) + len(state['pending_checks']) and not state['replay']:
        if defer:
            state['pending_checks'].append((key, compute))
            return None
        raise ComputePreparation(key, compute, final=final, pending=state['pending_checks'])
    current = index < len(state['checks']) and key == state['checks'][index][0]
    if state['replay'] and refresh_on_replay and not current:
        return compute()
    require(current, 'STALE_INPUTS',
            'The rota or its scheduling inputs changed during preparation; refresh and apply the edit again', 409,
            {'recoverable': True})
    computed = state['checks'][index][1]
    if state.get('kind') in RESTORED_REPLAY_KINDS:
        restored = state.get('restored_checks') or {}
        if index in restored:
            return restored.pop(index)
        # A retried replay finds this graph consumed by the attempt before it: deserialize it again only while the
        # request has time left, and never keep one that finished after it.
        within_budget(db)
        value = pickle.loads(computed)
        within_budget(db)
        return value
    return deepcopy(computed)


def within_budget(db):
    """Refuse as a timeout once the request deadline of ``db``'s transaction has passed; nothing without one."""
    if (check := db.info.get('_check_budget')) is not None:
        check()


def command_evaluate(db, data, **kwargs):
    from . import planning
    if check := db.info.get('_check_budget'):
        data = {**data, '_check_budget': check}
    return command_compute(db, 'validation', data, lambda: planning.evaluate(data, **kwargs), options=kwargs)


class ComputePreparation(Exception):
    planned_rollback = True

    def __init__(self, key, compute, *, final=False, pending=()):
        self.key, self.compute, self.final, self.pending = key, compute, final, pending


class RollbackPreparation(Exception):
    planned_rollback = True


class TrialLockBusy(Exception):
    """A rolled-back preview pass reached its lock limit; it wrote nothing, so a fresh pass may follow."""

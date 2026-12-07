"""Shared classification and live-lease counts for worker admission and Operations."""
from datetime import timedelta

from sqlalchemy import func, or_, select

from apps.api.models import Job
from packages.domain.worker_contract import JOB_LEASE_SECONDS


INTERACTIVE_KINDS = frozenset({'fill_options', 'planner_preview'})
CHECK_KINDS = frozenset({'validation', 'feasibility', 'swap_audience'})
SHORT_KINDS = INTERACTIVE_KINDS | CHECK_KINDS
# Short checks that still share the heavy-job slot with catalogue proofs.
PROOF_SLOT_KINDS = frozenset({'feasibility', 'swap_audience'})


def expired_lease(now, *, seconds=JOB_LEASE_SECONDS):
    return func.coalesce(Job.heartbeat_at, Job.started_at) < now - timedelta(seconds=seconds)


def active_slot_counts(db, now, *, department_id=None, lease_seconds=JOB_LEASE_SECONDS):
    short = Job.kind.in_(SHORT_KINDS)
    query = select(func.count().filter(short), func.count().filter(~short)).select_from(Job).where(
        Job.status == 'running', expired_lease(now, seconds=lease_seconds).is_not(True))
    if department_id is not None:
        query = query.where(Job.department_id == department_id)
    return db.execute(query).one()


def admissible_queued_clauses(db, now, settings, *, lease_seconds=JOB_LEASE_SECONDS):
    """Slot and proof-slot admission for queued jobs; the availability poll and the claim share it."""
    interactive_used, long_solve_used = active_slot_counts(db, now, lease_seconds=lease_seconds)
    clauses = []
    if interactive_used >= settings.worker_interactive_slots:
        clauses.append(Job.kind.not_in(SHORT_KINDS))
    if long_solve_used >= settings.worker_long_solve_slots:
        clauses.append(Job.kind.in_(SHORT_KINDS))
    # Catalogue proofs retain exclusive use of the shared heavy-job slot.
    proof_slot = or_(Job.kind.not_in(SHORT_KINDS), Job.kind.in_(PROOF_SLOT_KINDS))
    live_proof_slot = select(Job.id).where(proof_slot, Job.status == 'running',
                                           expired_lease(now, seconds=lease_seconds).is_not(True)).correlate(None)
    clauses.append(or_(~proof_slot, ~live_proof_slot.where(Job.kind == 'catalogue_proof').exists()))
    clauses.append(or_(Job.kind != 'catalogue_proof', ~live_proof_slot.exists()))
    return clauses

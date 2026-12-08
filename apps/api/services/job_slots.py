"""Shared classification and live-lease counts for worker admission and Operations."""
from datetime import timedelta

from sqlalchemy import and_, func, or_, select

from apps.api.models import Job
from packages.domain.worker_contract import JOB_LEASE_SECONDS


INTERACTIVE_KINDS = frozenset({'fill_options', 'planner_preview'})
CHECK_KINDS = frozenset({'validation', 'feasibility', 'swap_audience'})
SHORT_KINDS = INTERACTIVE_KINDS | CHECK_KINDS
# Short checks that still share the heavy-job slot with catalogue proofs.
PROOF_SLOT_KINDS = frozenset({'feasibility', 'swap_audience'})


def expired_lease(now, *, seconds=JOB_LEASE_SECONDS):
    return func.coalesce(Job.heartbeat_at, Job.started_at) < now - timedelta(seconds=seconds)


def active_slot_counts(now, *, department_id=None):
    short = Job.kind.in_(SHORT_KINDS)
    query = select(func.count().filter(short).label('interactive'),
                   func.count().filter(~short).label('long_solve'),
                   func.count().filter(Job.kind.in_(CHECK_KINDS)).label('checks')).select_from(Job).where(
        Job.status == 'running', expired_lease(now).is_not(True))
    if department_id is not None:
        query = query.where(Job.department_id == department_id)
    return query


def check_slot_limit(settings):
    """Checks running at once. A single slot is shared. With two or more, checks leave capacity for a candidate job."""
    return max(1, settings.worker_interactive_slots - 1)


def queued_job_admission(now, settings):
    """The read-side poll and the serialized claim use the same admission limits."""
    short = Job.kind.in_(SHORT_KINDS)
    slots = active_slot_counts(now).cte('active_worker_slots')
    check_limit = check_slot_limit(settings)
    interactive_open = select(slots.c.interactive < settings.worker_interactive_slots).scalar_subquery()
    long_solve_open = select(slots.c.long_solve < settings.worker_long_solve_slots).scalar_subquery()
    check_open = select(slots.c.checks < check_limit).scalar_subquery()
    # Catalogue proofs retain exclusive use of the shared heavy-job slot.
    proof_slot = or_(~short, Job.kind.in_(PROOF_SLOT_KINDS))
    live_proof_slot = select(Job.id).where(proof_slot, Job.status == 'running',
                                          expired_lease(now).is_not(True)).correlate(None)
    return and_(Job.status == 'queued', or_(~short, interactive_open), or_(short, long_solve_open),
                or_(Job.kind.not_in(CHECK_KINDS), check_open),
                or_(~proof_slot, ~live_proof_slot.where(Job.kind == 'catalogue_proof').exists()),
                or_(Job.kind != 'catalogue_proof', ~live_proof_slot.exists()))

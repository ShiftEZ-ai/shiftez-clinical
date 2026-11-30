"""Shared classification and live-lease counts for worker admission and Operations."""
from datetime import timedelta

from sqlalchemy import func, select

from apps.api.models import Job
from packages.domain.worker_contract import JOB_LEASE_SECONDS


INTERACTIVE_KINDS = frozenset({'fill_options', 'planner_preview'})
CHECK_KINDS = frozenset({'validation', 'feasibility', 'swap_audience'})
SHORT_KINDS = INTERACTIVE_KINDS | CHECK_KINDS


def expired_lease(now, *, seconds=JOB_LEASE_SECONDS):
    return func.coalesce(Job.heartbeat_at, Job.started_at) < now - timedelta(seconds=seconds)


def active_slot_counts(db, now, *, department_id=None, lease_seconds=JOB_LEASE_SECONDS):
    short = Job.kind.in_(SHORT_KINDS)
    query = select(func.count().filter(short), func.count().filter(~short)).select_from(Job).where(
        Job.status == 'running', expired_lease(now, seconds=lease_seconds).is_not(True))
    if department_id is not None:
        query = query.where(Job.department_id == department_id)
    return db.execute(query).one()

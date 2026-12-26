"""Per-organisation feature flags: a missing, invalid or foreign flag is off.

A feature with a rollout (feature_rollouts, managed on the releases page) is on for an organisation the rollout reaches,
unless that organisation switched it off, and off for every other one whatever it stored: stage "off" stops a feature
everywhere at once. A feature without a rollout follows the organisation's own flag.

Flags switch optional features only. Safety rules never read them, and a key that names one is refused
(schemas.check_feature_flag_key).
"""
import hashlib

from sqlalchemy import Boolean, null, select, type_coerce, union_all

from apps.api import models as m
from apps.api.auth import has_installation_admin
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from .audit_log import record_event
from .organisation_settings import require_editor


def is_feature_enabled(db, organisation_id: str, flag_key: str) -> bool:
    """Read the stored flag now, uncached, so a committed switch-off applies to the next evaluation.

    The unit of work must be bound to this organisation (db.bind_organisation); anything else reads as off, on
    SQLite as under PostgreSQL row security.
    """
    if not organisation_id or db.info.get("rota_organisation_id") != organisation_id:
        return False
    if not _valid(flag_key):
        return False
    F, R = m.OrganisationFeatureFlag, m.FeatureRollout
    chosen = db.scalar(select(F.enabled).where(F.organisation_id == organisation_id, F.flag_key == flag_key))
    rollout = db.execute(select(R.flag_key, R.stage, R.percent, R.organisation_ids).where(R.flag_key == flag_key)).first()
    return _is_on(rollout, organisation_id, chosen)


def reaches(rollout, organisation_id):
    """Whether a rollout includes this organisation. Its place in the percentage is fixed per feature, so raising the
    percentage only adds organisations and lowering it removes the last ones added."""
    if rollout.stage != "gradual":
        return rollout.stage == "everyone"
    place = int.from_bytes(hashlib.sha256(f"{rollout.flag_key}:{organisation_id}".encode()).digest()[:8]) % 100
    return organisation_id in rollout.organisation_ids or place < rollout.percent


def _is_on(rollout, organisation_id, chosen):
    if rollout is None:
        return chosen is True
    return reaches(rollout, organisation_id) and chosen is not False


def enabled_features(db, organisation_id):
    """Every feature that is on for the bound organisation, for the web client: one read (GET /api/me has a budget)."""
    F, R = m.OrganisationFeatureFlag, m.FeatureRollout
    rows = db.execute(union_all(
        select(R.flag_key, R.stage, R.percent, R.organisation_ids, type_coerce(null(), Boolean).label("enabled")),
        select(F.flag_key, null(), null(), null(), F.enabled).where(F.organisation_id == organisation_id))).all()
    rollouts = {row.flag_key: row for row in rows if row.stage is not None}
    chosen = {row.flag_key: row.enabled for row in rows if row.stage is None}
    return sorted(key for key in {*chosen, *rollouts} if _valid(key)
                  and _is_on(rollouts.get(key), organisation_id, chosen.get(key)))


def _valid(flag_key):
    try:
        return bool(s.check_feature_flag_key(flag_key))
    except ValueError:
        return False


def _entry(row):
    return record(row, exclude=("organisation_id", "revision"))


def _can_read(db, actor):
    return actor.permits(*s.PERMISSIONS["feature_flags.read"]) or (
        actor.agent_grant_id is None
        and has_installation_admin(db, actor.identity_id, organisation_id=actor.organisation_id))


def listing(db, actor):
    require(_can_read(db, actor), "FORBIDDEN", "Your current role does not permit this action", 403)
    F = m.OrganisationFeatureFlag
    rows = list(db.scalars(select(F).where(F.organisation_id == actor.organisation_id).order_by(F.flag_key)))
    chosen = {row.flag_key: row.enabled for row in rows}
    offered = [row for row in db.scalars(select(m.FeatureRollout).order_by(m.FeatureRollout.name, m.FeatureRollout.id))
               if reaches(row, actor.organisation_id)]
    return {"flags": [_entry(row) for row in rows],
            "offered": [{"flag_key": row.flag_key, "name": row.name, "description": row.description,
                         "enabled": chosen.get(row.flag_key) is not False} for row in offered]}


def change(db, actor, flag_key, value, correlation_id):
    """Set one flag. The last write wins, so a stale page can never block switching a feature off."""
    require_editor(db, actor)
    s.check_feature_flag_key(flag_key)
    F = m.OrganisationFeatureFlag
    row = db.scalar(select(F).where(F.organisation_id == actor.organisation_id, F.flag_key == flag_key))
    # Without a choice of its own the organisation had what the rollout gave it.
    previous = {"enabled": row.enabled, "note": row.note} if row else {
        "enabled": is_feature_enabled(db, actor.organisation_id, flag_key), "note": None}
    moment = m.now()
    if row is None:
        row = F(organisation_id=actor.organisation_id, flag_key=flag_key, created_at=moment)
        db.add(row)
    else:
        row.revision += 1
    row.enabled, row.note, row.updated_by, row.updated_at = value.enabled, value.note, actor.identity_id, moment
    db.flush()
    record_event(db, actor, "feature_flag.update", target_id=row.id, target_label=flag_key,
                 # A note kept from an earlier save explains that one, not this.
                 reason=(value.note if value.note != previous["note"] else None) or f"Turned {'on' if value.enabled else 'off'} {flag_key}",
                 changes={"enabled": (previous["enabled"], value.enabled), "note": (previous["note"], value.note)},
                 detail={"organisation_id": actor.organisation_id, "flag_key": flag_key,
                         "previous_enabled": previous["enabled"], "enabled": value.enabled,
                         "previous_note": previous["note"], "note": value.note},
                 correlation_id=correlation_id)
    return _entry(row)

"""Release notes for every organisation, and how far each optional feature is rolled out.

Both are platform data. Anyone signed in reads the published notes of the versions that run here; only the Developer
role writes notes or moves a rollout. feature_flags.py decides what a rollout means for one organisation.
"""
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import json_value, record
from apps.api.version import __version__
from packages.contracts import schemas as s
from .audit_log import record_event
from .common import expected
from .feature_flags import reaches


def _order(version):
    return tuple(map(int, version.split(".")))


def _can_manage(actor):
    return actor.agent_grant_id is None and actor.permits(*s.PERMISSIONS["releases.manage"])


def _require_manager(actor):
    require(actor.agent_grant_id is None, "FORBIDDEN", "Your current role does not permit this action", 403)
    require_role(actor, *s.PERMISSIONS["releases.manage"])


def _note(row):
    return {**record(row, exclude=("created_at", "updated_by", "published")),
            "published_at": json_value(row.published_at) if row.published else None,
            "upcoming": _order(row.version) > _order(__version__)}


def listing(db, actor):
    """Newest version first. Notes written ahead of an update stay with their writers until that version runs here."""
    manager = _can_manage(actor)
    query = select(m.ReleaseNote)
    if not manager:
        query = query.where(m.ReleaseNote.published)
    notes = sorted(map(_note, db.scalars(query)), key=lambda note: _order(note["version"]), reverse=True)
    return {"version": __version__, "can_manage": manager,
            "releases": [note for note in notes if manager or not note["upcoming"]]}


def _save(db, actor, model, key, ident, value, values):
    """Write one row at the revision its editor read; None says the editor saw no row. Returns it with what it held."""
    column = getattr(model, key)
    row = db.scalar(select(model).where(column == ident).with_for_update())
    if row is None:
        require(value.expected_revision is None, "NOT_FOUND", "This record no longer exists", 404)
        row, previous = model(**{key: ident}), None
        db.add(row)
    else:
        expected(row, value.expected_revision or 0)  # first notes for a version that has some already are stale too
        previous = {name: getattr(row, name) for name in values}
        row.revision += 1
    for name, new in values.items():
        setattr(row, name, new)
    row.updated_by, row.updated_at = actor.identity_id, m.now()
    db.flush()
    return row, previous


def save_note(db, actor, version, value, correlation_id):
    _require_manager(actor)
    stored = db.scalar(select(m.ReleaseNote.published_at).where(m.ReleaseNote.version == version))
    row, previous = _save(db, actor, m.ReleaseNote, "version", version, value, {
        "title": value.title, "summary": value.summary, "items": [item.model_dump() for item in value.items],
        "published": value.published, "published_at": stored or (m.now() if value.published else None)})
    was = bool(previous and previous["published"])
    record_event(db, actor, "release_note.update", target_id=row.id, target_label=version, correlation_id=correlation_id,
                 reason=f"{'Published' if value.published else 'Saved a draft of'} {version}",
                 changes={"title": (previous and previous["title"], row.title), "published": (was, value.published),
                          "items": (len(previous["items"]) if previous else None, len(row.items))})
    return _note(row)


def organisations(db):
    """Every organisation by id and name, for the Developer role's rollout choices only."""
    return [{"id": ident, "name": name} for ident, name in db.execute(
        select(m.Organisation.id, m.Organisation.name).order_by(m.Organisation.name, m.Organisation.id))]


def _rollout(row, everyone):
    return {**record(row, exclude=("created_at", "updated_by")), "reached": sum(reaches(row, o["id"]) for o in everyone)}


def rollouts(db, actor):
    _require_manager(actor)
    everyone = organisations(db)
    rows = db.scalars(select(m.FeatureRollout).order_by(m.FeatureRollout.name, m.FeatureRollout.id))
    return {"rollouts": [_rollout(row, everyone) for row in rows], "organisations": everyone}


def _reach(values):
    # A count, not ids: the audit log is read by auditors, who may not see which organisations exist.
    return {"stage": values["stage"], "percent": values["percent"], "organisations": len(values["organisation_ids"])}


def save_rollout(db, actor, flag_key, value, correlation_id):
    _require_manager(actor)
    everyone = organisations(db)
    chosen = sorted(set(value.organisation_ids))
    require(set(chosen) <= {o["id"] for o in everyone}, "ORGANISATION_NOT_FOUND", "Choose organisations from the list", 404)
    row, previous = _save(db, actor, m.FeatureRollout, "flag_key", flag_key, value, {
        "name": value.name, "description": value.description, "stage": value.stage, "percent": value.percent,
        "organisation_ids": chosen})
    after = _reach({**value.model_dump(), "organisation_ids": chosen})
    before = _reach(previous) if previous else dict.fromkeys(after)
    named = set(previous["organisation_ids"]) if previous else set()
    added, removed = len(set(chosen) - named), len(named - set(chosen))
    record_event(db, actor, "feature_rollout.update", target_id=row.id, target_label=row.name, correlation_id=correlation_id,
                 reason=f"{row.name}: {value.stage}" + (f"; organisations named: {added} added, {removed} removed" if added or removed else ""), changes={name: (before[name], after[name]) for name in after},
                 detail={"flag_key": flag_key, "organisations_added": added, "organisations_removed": removed})
    return _rollout(row, everyone)


def remove_rollout(db, actor, flag_key, rollout_id, expected_revision, correlation_id):
    """Undo of a new rollout: the feature follows each organisation's own flag again."""
    _require_manager(actor)
    # By id too: a rollout someone added again under this key is not the one being taken back.
    row = db.scalar(select(m.FeatureRollout).where(
        m.FeatureRollout.flag_key == flag_key, m.FeatureRollout.id == rollout_id).with_for_update())
    require(row is not None, "NOT_FOUND", "This record no longer exists", 404)
    expected(row, expected_revision)
    removed = _rollout(row, organisations(db))
    record_event(db, actor, "feature_rollout.delete", target_id=row.id, target_label=row.name, correlation_id=correlation_id,
                 reason=f"{row.name}: rollout removed", changes={name: (held, None) for name, held in _reach(removed).items()},
                 detail={"flag_key": flag_key})
    db.delete(row)
    return removed

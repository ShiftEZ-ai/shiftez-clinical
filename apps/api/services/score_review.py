"""The bounded score-review read used by the coordinator's advisory-line review."""
from sqlalchemy import case, func, select, true

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.snapshots import HINT_DATE_UNRESOLVED, currency_hint, domain_snapshot
from apps.api.settings import quota_policy_limit
from packages.contracts import schemas as s
from packages.domain.score import score_review_lines, schedule_score
from packages.domain.validation import evaluate
from packages.domain.input_manifest import digest, toolchain
from .common import scoped
from .read_projections import cached, CANONICAL_AUDIENCE
from .rota_summary import reusable_check


def _review_stamp(db, workspace):
    """Relational currency of every review input, read without a domain snapshot.

    None when today's date may change the inputs but cannot be resolved; the caller then rebuilds.
    """
    D, S = m.Department, m.Shift
    # Hold the rows for this transaction (the identity map is weak), as read_projections.input_stamp does.
    held = db.info.setdefault('read_projection_inputs', {})
    department = held.setdefault((D, workspace.department_id), db.get(D, workspace.department_id))
    organisation = held.setdefault((m.Organisation, department.organisation_id),
                                   db.get(m.Organisation, department.organisation_id))
    # ponytail: commands bump content_revision on every duty edit; this aggregate only catches direct row edits
    # that change the count, revision total, bounds or cancellations. Digest duty rows if that ever falls short.
    shifts = select(func.count(S.id), func.coalesce(func.sum(S.revision), 0), func.min(S.start), func.max(S.end),
                    func.coalesce(func.sum(case((S.cancelled.is_(True), 1), else_=0)), 0)).where(
                        S.workspace_id == workspace.id).subquery()
    rows = db.execute(select(D.id, D.revision, D.catalogue_revision, *shifts.c).select_from(D).join(shifts, true())
                      .where(D.organisation_id == organisation.id).order_by(D.id)).all()
    # Same rows and order as snapshot_department_ids, so the currency hint below reuses them.
    db.info.setdefault('_snapshot_department_ids', {}).setdefault(organisation.id, [row[0] for row in rows])
    hint = currency_hint(db, workspace)
    if hint.get('event_local_date') == HINT_DATE_UNRESOLVED:
        return None
    # The hint carries input, availability and content revisions, the captured baseline (and so its settings)
    # and draft context; current department defaults cover uncaptured and published options.
    return digest(['score_review', hint, workspace.revision, workspace.status, organisation.revision,
                   department.generation_defaults, digest(toolchain(quota_policy_limit())),
                   [list(row[:3]) for row in rows], list(rows[0][3:]), digest(workspace.validation)])


def read(db, actor, workspace_id):
    require_role(actor, *s.PERMISSIONS['schedule.read_team'])
    workspace = scoped(db, m.Workspace, workspace_id, actor)

    def build(_workspace_id):
        # Review checks currency using the fingerprint alone. Source evidence belongs to retained checks.
        data = domain_snapshot(db, workspace, current_generation_defaults=workspace.status == 'published',
                               include_manifest_sources=False)
        options = data.get('generation_options')
        validation = workspace.validation
        if reusable_check(validation, data['fingerprint'], options):
            result = score_review_lines(data, validation, options, validation['score'])
        else:
            validation = evaluate(data, explain_findings=False)
            result = score_review_lines(data, validation, options, schedule_score(data, validation, options))
        return {'fingerprint': data['fingerprint'], **result}

    # Warm reads match relational revisions before any snapshot is built; every input change moves the stamp.
    stamp = _review_stamp(db, workspace)
    result = build(workspace.id) if stamp is None else cached(
        db, [workspace.id], 'score_review', {workspace.id: stamp}, build, audience=CANONICAL_AUDIENCE)[workspace.id]
    return s.ScoreReview(
        workspace_id=workspace.id,
        workspace_revision=workspace.revision,
        fingerprint=result['fingerprint'],
        score=result['score'],
        total_lost_points=result['total_lost_points'],
        lines=result['lines'],
    ).model_dump(mode='json')

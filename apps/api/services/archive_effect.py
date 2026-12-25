"""What archiving a published rota does: which duties were worked and go on counting, which are still to come and are
withdrawn, who is told, and which other rotas read them.

A check reads published duties for some days around its own rota, and further back where a duty run, a quota or a
fairness goal looks back further. Of an archived rota it reads only the days that were worked
(`schedule.worked_publications`).

Checks in other departments change too where somebody works in both. Neither those rotas nor that fact is said here: a
planner is shown the memberships of their own department only, so it would tell them who works elsewhere."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.snapshots import SNAPSHOT_WINDOW_PADDING, domain_snapshot, snapshot_window
from packages.domain.duty_runs import context_padding
from packages.domain.fairness import balance_goals
from packages.domain.patterns import duty_alternation_policies
from packages.domain.time import aware
from . import schedule
from .common import UNDO_GRACE_SECONDS, neutral_rota_name, outbox, rota_names
from .fairness import history_start
from .workspace_access import visible_ids

FAR_ROTAS = 12  # Rotas beyond the days every check reads: each needs its own rules, so only the nearest are read.


def first_day_read(db, workspace):
    """The first day whose published duties a check of this rota reads, by the rules it is checked with."""
    data = domain_snapshot(db, workspace, include_external=False, include_objectives=False,
                           include_fairness_history=False, include_manifest=False)
    zone = data['organisation']['timezone']
    lo, _ = snapshot_window(workspace, zone, padding_days=context_padding(data))
    if quota := data.get('quota_context'):
        lo = min(lo, aware(datetime.fromisoformat(quota['start'])))
    first = lo.astimezone(ZoneInfo(zone)).date()
    history = history_start(data, balance_goals(data), duty_alternation_policies(data))
    return min(first, history) if history else first


def extent(db, workspace):
    """How many duties of this published rota have begun, how many are to come, and for how many people. `on_duty`: how
    many people are on duty in it now; they leave the schedule without a notice, so the planner is told to tell them.

    A duty belongs to the people until it begins: tonight's is still to come, and whoever has it is told. One that is
    running is worked. Its day stays with the archived rota either way (`schedule.kept_until`)."""
    A, S = m.Assignment, m.Shift
    moment = m.now()
    rows = db.execute(select(A.person_id, S.start, A.start, A.end).join(S, S.id == A.shift_id).where(
        S.workspace_id == workspace.id, S.cancelled.is_(False))).all()
    coming = [pid for pid, begins, _, _ in rows if aware(begins) >= moment]
    return {'worked': len(rows) - len(coming), 'coming': len(coming), 'people': len(set(coming)),
            'on_duty': len({pid for pid, _, start, end in rows if aware(start) <= moment < aware(end)})}


def final_at(workspace):
    """When the withdrawal is due to be sent, so the earliest moment at which the archive is final (`is_final`)."""
    return aware(workspace.archived_at) + timedelta(seconds=UNDO_GRACE_SECONDS)


def is_final(db, workspace):
    """Whether the archive is final: the worker has sent the withdrawal, which every archive of a published rota has, also
    where nobody is on it. Until then, however long the worker stands still, a Restore finds everything that hangs on the
    rota as it was and nobody hears of it."""
    if workspace.archived_at is None:
        return False
    published = db.scalar(select(m.Publication.id).where(m.Publication.workspace_id == workspace.id, m.Publication.current.is_(True)))
    sent = published and db.scalar(select(m.Outbox.state).where(m.Outbox.department_id == workspace.department_id,
        m.Outbox.event_key.startswith(withdrawn_key(published))).order_by(m.Outbox.created_at.desc(), m.Outbox.seq.desc()).limit(1))
    # An archive of an earlier release has no such notice: there the time decides.
    return m.now() >= final_at(workspace) if sent is None else sent == 'available_in_app'


def on_final(db, event):
    """What ends together with an archived rota ends here. The worker calls this once per archive, in the savepoint in which
    it delivers the withdrawal (`event`): either both are stored or neither, and a failure is tried again with both.
    Nothing ends here yet."""


def withdrawn_key(publication_id):
    return f'publication:{publication_id}:withdrawn:'


def tell_withdrawn(db, actor, workspace):
    """The people whose duties to come are withdrawn hear it once, as for any change of their published duties, and nobody
    else does. An Undo before that tells nobody. Written also where nobody has a duty to come: sending it is what makes
    the archive final (`is_final`)."""
    from .published_changes import personal_shift_changes
    publication = db.scalar(select(m.Publication).where(m.Publication.workspace_id == workspace.id, m.Publication.current.is_(True)))
    if publication is None:
        return False
    snapshot = schedule.in_force_snapshot(db, publication)
    coming = [row for row in snapshot['shifts'] if aware(row['start']) >= aware(workspace.archived_at)]
    changes = personal_shift_changes(coming, [], snapshot, snapshot)
    return outbox(db, actor, withdrawn_key(publication.id) + str(workspace.revision), 'publication', {
        'publication_id': publication.id, 'sequence': publication.sequence, 'workspace_name': neutral_rota_name(workspace.name),
        # Only the people named here are told, not everybody on the rota.
        'supersedes_id': publication.id, 'person_changes': changes, 'withdrawn': True}, at=final_at(workspace))


def withheld(db, event):
    """A publication notice of a rota that is archived meanwhile is not sent: only that its duties are withdrawn is."""
    if event.kind != 'publication' or event.payload.get('withdrawn'):
        return False
    return db.scalar(select(m.Workspace.archived_at).join(m.Publication, m.Publication.workspace_id == m.Workspace.id).where(
        m.Publication.id == event.payload.get('publication_id'))) is not None


def unanswered(db, actor):
    """Published rotas archived before the coordinator was asked whether they were worked, whose worked days a rota that
    is open or still to come reads. Until somebody answers they count as worked.
    shortcut: looks at the days every check reads; a limit or goal over a longer time can reach further back."""
    W = m.Workspace
    asked = [p for p in schedule.worked_publications(db, [actor.department_id], light=True)]
    if not asked:
        return []
    today = m.now().astimezone(ZoneInfo(schedule.zone_of(db, actor.department_id))).date()
    rows = {w.id: w for w in db.scalars(select(W).options(defer(W.validation), defer(W.review_snapshot)).where(
        W.id.in_([p.workspace_id for p in asked]), W.archive_state['worked'].as_boolean().is_(None)))}
    starts = list(db.scalars(select(W.starts_on).where(W.department_id == actor.department_id, W.archived_at.is_(None),
        W.status.in_((*schedule.LIVE, 'published')), W.ends_on > today))) if rows else []
    if not starts:
        return []
    names = rota_names(db, actor.roles, actor.person_id, {wid: w.name for wid, w in rows.items()})
    return [{'workspace_id': p.workspace_id, 'revision': rows[p.workspace_id].revision, 'name': names[p.workspace_id],
             'starts_on': p.starts_on.isoformat(), 'ends_on': schedule.until(p).isoformat()}
            for p in asked if p.workspace_id in rows
            and any(p.starts_on < day and schedule.until(p) > day - SNAPSHOT_WINDOW_PADDING for day in starts)]


def readers(db, actor, workspace, *, archived=False):
    """Open drafts and published rotas that are not over yet and whose checks read this one's days, by first day.

    `unread`: later rotas not looked at, beyond FAR_ROTAS. `archived`: asked for an archived rota, about to be restored."""
    W, P = m.Workspace, m.Publication
    pub = db.scalar(select(P).where(P.workspace_id == workspace.id, P.current.is_(True))
                    .options(defer(P.snapshot), defer(P.validation)))
    if pub is None or (workspace.archived_at is not None) != archived:
        return {'rotas': [], 'unread': 0}
    first, last = pub.starts_on, schedule.until(pub)
    today = m.now().astimezone(ZoneInfo(schedule.zone_of(db, workspace.department_id))).date()
    others = db.scalars(select(W).options(defer(W.validation), defer(W.review_snapshot)).where(
        W.department_id == workspace.department_id, W.id != workspace.id, W.archived_at.is_(None),
        W.status.in_((*schedule.LIVE, 'published')), W.ends_on > today,
        # A change to this very rota has its days, not its context.
        or_(W.base_publication_id.is_(None), W.base_publication_id != pub.id),
        ~W.id.in_(select(m.PublicationChangeList.workspace_id)),
        W.id.in_(visible_ids(actor.identity_id, actor.permits('coordinator')))).order_by(W.starts_on, W.created_at, W.id)).all()
    near = {w.id for w in others if w.starts_on - SNAPSHOT_WINDOW_PADDING < last and first < w.ends_on + SNAPSHOT_WINDOW_PADDING}
    far = [w for w in others if w.id not in near and w.starts_on >= last]
    found = near | {w.id for w in far[:FAR_ROTAS] if first_day_read(db, w) < last}
    rows = [w for w in others if w.id in found]
    names = rota_names(db, actor.roles, actor.person_id, {w.id: w.name for w in rows})
    return {'rotas': [{'workspace_id': w.id, 'name': names[w.id], 'status': w.status,
                       'starts_on': w.starts_on.isoformat(), 'ends_on': w.ends_on.isoformat()} for w in rows],
            'unread': max(0, len(far) - FAR_ROTAS)}

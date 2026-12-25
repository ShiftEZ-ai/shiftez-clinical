"""The schedule in force, in one place: publication effective ranges and overlaps between rotas.

A current publication is in force on [starts_on, effective_until or ends_on). A session belongs to the rota in force on
the day it starts, so an overnight session that began the night before a replacement date stays with the old rota.
Every reader of published duties (validation context, calendars, feeds, the published rota, fairness and wish ledgers,
swaps) goes through `current_publications` and `in_force_shifts`. What counts for a person (checks, hours, fairness) also
reads archived rotas as far as they were worked: `counted_publications`.
"""
from contextlib import contextmanager
from datetime import date, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.orm import defer
from apps.api import models as m
from apps.api.errors import Problem, require
from packages.domain.overlap import MAX_DUTY_DURATION
from packages.domain.time import aware, local_midnight, zone_info

LIVE = ("draft", "submitted", "approved")  # rotas still being planned or reviewed


def planned_rotas(department_id, today):
    """What makes a rota one the department is planning: shared, not discarded, not published and not over yet."""
    from .workspace_access import shared_clause
    return (shared_clause(), m.Workspace.department_id == department_id, m.Workspace.archived_at.is_(None),
            m.Workspace.status.in_(LIVE), m.Workspace.ends_on > today)
DAY = timedelta(days=1)


def until(pub):
    """First day the publication is no longer in force."""
    return pub.effective_until or pub.ends_on


def planned_publication_interval(pub, before=None):
    """Return the publication's effective date range, clipped by a replacement draft."""
    end = until(pub)
    return pub.starts_on.isoformat(), (min(end, before) if before else end).isoformat()


def zone_of(db, department_id):
    return db.get(m.Organisation, db.get(m.Department, department_id).organisation_id).timezone


def in_force_shifts(pub, shifts, zone, before=None):
    """The publication's sessions (snapshot dicts or Shift rows) in force: starting before its effective end, or before
    `before` (the first day of a replacement that is being planned or checked)."""
    ends = [d for d in (pub.effective_until, before) if d]
    if not ends:
        return list(shifts)
    limit = local_midnight(min(ends), zone)
    return [s for s in shifts if aware(s["start"] if isinstance(s, dict) else s.start) < limit]


def in_force_clause(pub, zone, before=None):
    """`in_force_shifts` as a condition on Shift rows (for queries over many publications)."""
    ends = [d for d in (pub.effective_until, before) if d]
    same = m.Shift.workspace_id == pub.workspace_id
    return and_(same, m.Shift.start < local_midnight(min(ends), zone)) if ends else same


def frozen_wish_worked(snapshot):
    """Publication-time official work, or None for legacy evidence that predates its capture."""
    if 'wish_worked' not in snapshot:
        return None
    return {pid: {date.fromisoformat(day): set(types) for day, types in days.items()}
            for pid, days in snapshot['wish_worked'].items()}


def in_force_snapshot(db, pub):
    """The publication's snapshot as in force (duties and wishes trimmed). The stored snapshot never changes."""
    if not pub.effective_until:
        return pub.snapshot
    zone = pub.snapshot.get("timezone") or zone_of(db, pub.department_id)
    result = {**pub.snapshot, "shifts": in_force_shifts(pub, pub.snapshot.get("shifts", []), zone),
              "effective_until": pub.effective_until.isoformat()}
    if 'wishes' in result:
        from packages.domain.patterns import wish_evaluations, wish_shape, wish_worked
        from packages.domain.wish_reasons import pattern_reasons
        workspace = result.get('workspace') or {'starts_on': pub.starts_on.isoformat(),
                                               'ends_on': pub.ends_on.isoformat()}
        data = {'organisation': {'timezone': zone},
                'workspace': {**workspace, 'ends_on': result['effective_until']},
                'shifts': result['shifts'], 'wishes': result['wishes']}
        worked = frozen_wish_worked(result)
        if worked is None:
            worked = wish_worked(data)
        else:
            start, end = date.fromisoformat(workspace['starts_on']), pub.effective_until
            result['wish_worked'] = {pid: {day.isoformat(): sorted(types) for day, types in days.items()
                                           if start <= day < end} for pid, days in worked.items()}
        outcomes = wish_evaluations(data, worked)
        wishes = []
        for wish in result['wishes']:
            if wish['id'] not in outcomes:
                continue
            honoured, _, missed = outcomes[wish['id']]
            row = {**wish, 'outcome': 'granted' if honoured == 1 else 'declined' if honoured == 0 else 'partly'}
            if 'outcome_reasons' in wish:
                row['outcome_reasons'] = ([] if honoured == 1 else pattern_reasons(wish, data, worked)
                    if wish_shape(wish) is not None else [reason for reason in wish['outcome_reasons'] or []
                                                       if reason['day'] in {day.isoformat() for day in missed}])
            wishes.append(row)
        result['wishes'] = wishes
    return result


@contextmanager
def counting(db, workspace):
    """Read the schedule as if this archived rota were restored; nothing is written (`restore_check`)."""
    db.info['_counted_archived'] = workspace.id
    db.info.pop('_worked_publications', None)
    try:
        yield
    finally:
        db.info.pop('_counted_archived', None)
        db.info.pop('_worked_publications', None)


def _publications(db, department_ids, start, end, light, workspace_ids=None, *, archived=False):
    """`archived`: False leaves archived rotas out, True takes only them, None both."""
    P, W = m.Publication, m.Workspace
    query = select(P).join(W, W.id == P.workspace_id).where(
        P.department_id.in_(list(department_ids)), P.current.is_(True))
    if archived is not None:
        shown, counted = W.archived_at.is_(None), db.info.get('_counted_archived')
        if counted:
            shown = or_(shown, W.id == counted)
        query = query.where(not_(shown) if archived else shown)
    if workspace_ids is not None:
        query = query.where(P.workspace_id.in_(workspace_ids))
    if end:
        query = query.where(P.starts_on < end)
    if start:
        query = query.where(func.coalesce(P.effective_until, P.ends_on) > start)
    if light:
        query = query.options(defer(P.snapshot), defer(P.validation))
    return query.order_by(P.starts_on, P.sequence)


def current_publications(db, department_ids, start=None, end=None, light=False, workspace_ids=None, *, as_query=False):
    """In-force publications meeting [start, end), oldest first. `light` defers snapshots and validation.
    What people see and planners work with. What counts for a person's rest, hours and fairness: `counted_publications`."""
    query = _publications(db, department_ids, start, end, light, workspace_ids)
    return query if as_query else list(db.scalars(query))


class Worked:
    """A publication that was archived before its last day: in force until the end of that day, else unchanged."""

    def __init__(self, publication, effective_until):
        self._publication, self.effective_until = publication, effective_until

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self._publication, name)


def _counted(db, department_ids, start, end, light, *, archived, options=(), stream=False):
    """(publication as far as it counts, whether it is archived), oldest first: one query for both kinds."""
    D, O, W = m.Department, m.Organisation, m.Workspace
    query = (_publications(db, department_ids, start, end, light, archived=archived).join(D, D.id == m.Publication.department_id)
             .join(O, O.id == D.organisation_id).add_columns(W.archived_at, O.timezone, W.archive_state['worked'].as_boolean())
             .options(*options))
    restored = db.info.get('_counted_archived')
    for pub, archived_at, zone, worked in db.execute(query.execution_options(yield_per=1) if stream else query):
        if archived_at is None or pub.workspace_id == restored:
            yield pub, False
            continue
        stop = kept_until(pub, archived_at, zone, worked)
        if stop > max(pub.starts_on, start or pub.starts_on):
            yield (pub if stop == until(pub) else Worked(pub, stop)), True


def kept_until(pub, archived_at, zone, worked):
    """The first day that no longer belongs to an archived publication. It keeps the days it was worked: up to and
    including the department's day it was archived, none if a coordinator said it was not worked (planning.say_worked).
    Its other days are free, so no day ever belongs to two rotas (`free_archived_days`)."""
    if worked is False:
        return pub.starts_on
    return max(pub.starts_on, min(until(pub), aware(archived_at).astimezone(ZoneInfo(zone)).date() + DAY))


def _kept(db, department_id, start=None, end=None):
    """(archived publication, `kept_until`) of those whose days meet [start, end), oldest first."""
    D, O, W = m.Department, m.Organisation, m.Workspace
    query = _publications(db, [department_id], start, end, True, archived=True).join(D, D.id == m.Publication.department_id).join(
        O, O.id == D.organisation_id).add_columns(W.archived_at, O.timezone, W.archive_state['worked'].as_boolean())
    return [(pub, kept_until(pub, *rest)) for pub, *rest in db.execute(query)]


def counted_publications(db, department_ids, start=None, end=None, light=False):
    """The published duties that count for people, oldest first: rotas in force, and archived ones as far as they were
    worked.

    Until it was archived, people could see a rota and worked it, so those duties go on counting for their rest, hours,
    limits and fairness, up to and including the department's day it was archived (a night that began that day counts
    whole). Its later days are withdrawn and count nowhere, as does a rota archived before its first day, and
    one a coordinator said was not worked (issue 2146)."""
    return [pub for pub, _ in _counted(db, department_ids, start, end, light, archived=None)]


def counted_with_archived(db, department_ids, start=None, end=None):
    """`counted_publications` as (publication, whether its rota is archived)."""
    return list(_counted(db, department_ids, start, end, False, archived=None))


def stream_counted_publications(db, department_ids, start, end, *options):
    """`counted_publications` one large snapshot at a time."""
    return (pub for pub, _ in _counted(db, department_ids, start, end, False, archived=None, options=options, stream=True))


def worked_publications(db, department_ids, start=None, end=None, light=False):
    """Of `counted_publications`, only those of archived rotas."""
    return [pub for pub, _ in _counted(db, department_ids, start, end, light, archived=True)]


def running_publications(db, department_id, start, end=None, *, zone, light=False, person_id=None):
    """The publications a duty of which can run in [start, end): the current ones in force then, and one whose last day
    is over while a duty that began on it still runs. The one answer for every reader of what runs in a window; a duty
    stays with the rota it began in (in_force_clause), so it is never found twice. `person_id`: only that person's own
    duties keep an ended rota in view, for a reader who may see no others."""
    if start <= date.min + timedelta(days=3):
        return current_publications(db, [department_id], start, end, light=light)
    lo = local_midnight(start, zone)
    reach = (lo - MAX_DUTY_DURATION).astimezone(zone_info(zone)).date()
    found = current_publications(db, [department_id], reach, end, light=light)
    over = [p for p in found if until(p) <= start]
    running = set()
    if over:
        query = select(m.Shift.workspace_id).where(or_(*(in_force_clause(p, zone) for p in over)),
                                                   m.Shift.cancelled.is_(False), m.Shift.end > lo)
        if person_id is not None:
            query = query.where(m.Shift.id.in_(select(m.Assignment.shift_id).where(m.Assignment.person_id == person_id)))
        running = set(db.scalars(query.distinct()))
    return [p for p in found if until(p) > start or p.workspace_id in running]


def is_current(db, publication):
    """One loaded publication passes the `current_publications` selection: current, and its rota not archived."""
    return bool(publication.current) and db.get(m.Workspace, publication.workspace_id).archived_at is None


def current_ids(db, department_id):
    """The ids `current_publications` selects for one department, as a subquery."""
    return current_publications(db, [department_id], as_query=True).with_only_columns(m.Publication.id).order_by(None)


def window(db, workspace):
    """The days a rota would be in force: an amendment of a partly replaced rota ends where that one does."""
    base = db.get(m.Publication, workspace.base_publication_id) if workspace.base_publication_id else None
    end = min(workspace.ends_on, base.effective_until) if base is not None and base.effective_until else workspace.ends_on
    return workspace.starts_on, end


def acknowledged(workspace, pub):
    """The rota knowingly overlaps this publication: it amends it, or replaces it from its own first day."""
    return pub.id == workspace.base_publication_id or (
        pub.id == workspace.replaces_publication_id and pub.starts_on < workspace.starts_on < until(pub))


def takes_over(db, workspace, pub=None):
    """The archived rota this draft comes back in place of: it replaces it from its first day, for all of its days."""
    pub = pub or (db.get(m.Publication, workspace.replaces_publication_id) if workspace.replaces_publication_id else None)
    if (pub is None or pub.id != workspace.replaces_publication_id or not pub.current
            or (workspace.starts_on, workspace.ends_on) != (pub.starts_on, until(pub))
            or db.get(m.Workspace, pub.workspace_id).archived_at is None):
        return None
    return pub


def span(a, b, c, d):
    return {"starts_on": max(a, c).isoformat(), "ends_on": min(b, d).isoformat()}


def _competing_draft_clause(department_id, start, end):
    from .swaps import OPEN_STATES
    from .workspace_access import shared_clause

    W, S = m.Workspace, m.SwapRequest
    # A check can keep the change unarchived after the swap closes.
    closed_swap = select(S.id).where(S.workspace_id == W.id, S.department_id == W.department_id,
                                     S.status.not_in(OPEN_STATES)).exists()
    return and_(W.department_id == department_id, W.archived_at.is_(None), W.status.in_(LIVE), shared_clause(W),
                ~W.id.in_(select(m.PublicationChangeList.workspace_id)), ~closed_swap,
                W.starts_on < end, W.ends_on > start)


def overlaps(db, department_id, workspace):
    """What a rota (a saved draft, or the dates of one about to be created) overlaps, and the ways out.

    publications: current ones in force on its days (`relation`: amends / replaces / conflict); drafts: other rotas being
    planned for the same days (competing, allowed, comparable); conflict: an overlap nobody decided on yet, which
    publishing refuses; options: Start after it (default), Replace from a date, Change the published rota (amendment).
    """
    start, end = window(db, workspace)
    W = m.Workspace
    pubs = current_publications(db, [department_id], start, end, light=True)
    names = dict(db.execute(select(W.id, W.name).where(W.id.in_([p.workspace_id for p in pubs]))).all()) if pubs else {}
    rows = [{"id": p.id, "sequence": p.sequence, "name": names.get(p.workspace_id, f"Version {p.sequence}"),
             "workspace_id": p.workspace_id, "starts_on": p.starts_on.isoformat(), "ends_on": p.ends_on.isoformat(),
             "effective_until": p.effective_until.isoformat() if p.effective_until else None,
             "overlap": span(start, end, p.starts_on, until(p)),
             "relation": "amends" if p.id == workspace.base_publication_id else "replaces" if acknowledged(workspace, p) else "conflict"}
            for p in pubs]
    drafts = db.execute(select(W.id, W.name, W.status, W.starts_on, W.ends_on).where(
        _competing_draft_clause(department_id, start, end),
        W.id != (getattr(workspace, "id", None) or "")).order_by(W.starts_on, W.name))
    others = [{"id": i, "name": n, "status": st, "starts_on": a.isoformat(), "ends_on": b.isoformat(), "overlap": span(start, end, a, b)}
              for i, n, st, a, b in drafts]
    conflict = any(r["relation"] == "conflict" for r in rows)
    return {"starts_on": start.isoformat(), "ends_on": end.isoformat(), "publications": rows, "drafts": others,
            "conflict": conflict, "options": [] if workspace.base_publication_id else options(workspace, pubs)}


def archived_holds(db, actor, workspace):
    """Archived published rotas that keep days of this one (a saved rota, or a `candidate`), oldest first.

    Nobody reads an archived rota, but the days it was worked stay its own (`kept_until`). A new rota begins on
    `free_from`, or the archived one is changed first (`takes_over`, for the dates in `change`): `can_restore` says
    whether this person may, `ask` who else. A rota made from the archived one waits for its Restore: `free_from` None."""
    from . import planning
    from .common import neutral_rota_name
    from .workspace_access import access_record
    start, end = window(db, workspace)
    rows = []
    for pub, kept in _kept(db, workspace.department_id, start, end):
        if takes_over(db, workspace, pub):
            continue
        from_it = pub.id in (workspace.base_publication_id, workspace.replaces_publication_id)
        stop = until(pub) if from_it else kept
        if stop <= max(start, pub.starts_on):
            continue
        held = db.get(m.Workspace, pub.workspace_id, options=(defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
        rows.append({"id": pub.id, "sequence": pub.sequence, "name": neutral_rota_name(held.name), "workspace_id": held.id,
                     "revision": held.revision, "starts_on": pub.starts_on.isoformat(), "ends_on": pub.ends_on.isoformat(),
                     "effective_until": pub.effective_until.isoformat() if pub.effective_until else None,
                     "overlap": span(start, end, pub.starts_on, stop),
                     "free_from": None if from_it else kept.isoformat(),
                     "change": {"starts_on": pub.starts_on.isoformat(), "ends_on": until(pub).isoformat()},
                     "can_restore": "workspace.restore" in planning.allowed_actions(db, actor, held, published=True),
                     "ask": "Rota Coordinator" if access_record(db, held)["purpose"] == "integrated" else "coordinator"})
    return rows


def archived_days(db, department_id, today):
    """The days from today on that archived published rotas keep, as [starts_on, ends_on) spans, oldest first."""
    return [{"starts_on": pub.starts_on.isoformat(), "ends_on": kept.isoformat()}
            for pub, kept in _kept(db, department_id, today) if kept > max(today, pub.starts_on)]


def require_free_days(db, actor, workspace):
    """Refuse a rota for days an archived published rota keeps, before anybody plans, reviews or publishes it."""
    rows = archived_holds(db, actor, workspace)
    if not rows:
        return
    from packages.domain.rota_summary import human_date_range
    them = "it" if len(rows) == 1 else "them"
    asked = next((r["ask"] for r in rows if not r["can_restore"]), None)
    if any(r["free_from"] is None for r in rows):
        held = "; ".join(f"“{r['name']}” is archived" for r in rows)
        way = f"Ask a {asked} to restore {them} first." if asked else f"Restore {them} first."
    else:
        held = "; ".join(f"“{r['name']}” is archived and keeps {human_date_range(**r['overlap'])}" for r in rows) + ", which were worked"
        free = max(date.fromisoformat(r["free_from"]) for r in rows)
        way = f"Start on {human_date_range(free, free + DAY)}, or " + (
            f"ask a {asked} to change the archived rota first." if asked else "change the archived rota first.")
    raise Problem(409, "ARCHIVED_ROTA_KEEPS_DAYS", f"{held}. {way}", {"archived": rows})


def archived_taken(db, workspace):
    """What publishing this rota takes from archived ones for good, said before the press: each with the days that Restore
    could still bring back afterwards, `left` None when there are none (`free_archived_days`, `takes_over`)."""
    from .common import neutral_rota_name
    start, end = window(db, workspace)
    rows = []
    for pub, kept in _kept(db, workspace.department_id, start, end):
        first = max(start, pub.starts_on)
        if kept > first and not takes_over(db, workspace, pub):
            continue  # Refused instead: archived_holds.
        rows.append({"id": pub.id, "name": neutral_rota_name(db.get(m.Workspace, pub.workspace_id).name),
                     "left": None if first == pub.starts_on else {"starts_on": pub.starts_on.isoformat(), "ends_on": first.isoformat()}})
    return rows


def free_archived_days(db, workspace):
    """At publish: the archived rotas on this one's days end where it begins, or are no longer current. Returns them.

    Only here, in the transaction that publishes: until then Restore brings a rota back with all of its days. The
    database lets a publication end earlier, never later again (migration 0050)."""
    from .common import neutral_rota_name
    start, end = window(db, workspace)
    freed = []
    for pub, kept in _kept(db, workspace.department_id, start, end):
        if takes_over(db, workspace, pub):
            continue  # make_room supersedes it
        require(kept <= max(start, pub.starts_on), "ARCHIVED_ROTA_KEEPS_DAYS",
                "An archived rota was worked on some of these days; open the rota again to see which", 409)
        held = db.get(m.Workspace, pub.workspace_id)
        first = max(start, pub.starts_on)
        state = {**(held.archive_state or {}), "taken": {"name": neutral_rota_name(workspace.name), "from": first.isoformat()}}
        if first == pub.starts_on:
            pub.current, held.status, state["status"] = False, "superseded", "superseded"
        else:
            pub.effective_until = first
        held.archive_state, held.revision = state, held.revision + 1
        freed.append(pub)
    if freed:
        db.info.pop('_worked_publications', None)
        db.flush()  # before the new row: the database refuses two current rotas on one day
    return freed


def options(workspace, pubs):
    """The three ways to place a rota beside published ones, with the dates each would use."""
    if not pubs:
        return []
    last, earlier = pubs[-1], pubs[:-1]
    after = max(until(p) for p in pubs)
    # Replace from a date: the latest-starting rota stays in force until that date; earlier ones must have ended.
    earliest = max([last.starts_on + DAY] + [until(p) for p in earlier])
    latest = min(until(last), workspace.ends_on) - DAY
    suggested = min(max(workspace.starts_on, earliest), latest)
    return [
        {"choice": "start_after", "default": True, "available": after < workspace.ends_on,
         "starts_on": after.isoformat(), "ends_on": workspace.ends_on.isoformat(),
         "why": None if after < workspace.ends_on else "The published rota already covers every day of this one"},
        {"choice": "replace_from", "default": False, "available": earliest <= latest, "publication_id": last.id,
         "starts_on": suggested.isoformat(), "earliest": earliest.isoformat(), "latest": latest.isoformat(),
         "ends_on": workspace.ends_on.isoformat(),
         "why": None if earliest <= latest else "No day inside the published rota is left to replace from"},
        {"choice": "amend", "default": False, "available": len(pubs) == 1, "publication_id": last.id,
         "starts_on": last.starts_on.isoformat(), "ends_on": last.ends_on.isoformat(),
         "why": None if len(pubs) == 1 else "This rota overlaps more than one published rota; change them one at a time"},
    ]


def candidate(department_id, starts_on, ends_on, base_publication_id=None, replaces_publication_id=None):
    """The dates of a rota about to be created, shaped like a workspace for `overlaps` and `archived_holds`."""
    return SimpleNamespace(id=None, department_id=department_id, starts_on=starts_on, ends_on=ends_on,
                           base_publication_id=base_publication_id,
                           replaces_publication_id=replaces_publication_id)


def check_replacement(db, workspace):
    """A replacement trims exactly one rota: it started earlier and is still in force on this rota's first day, and no
    other published rota is in force on this rota's days."""
    pub = db.get(m.Publication, workspace.replaces_publication_id)
    require(pub is not None and pub.department_id == workspace.department_id, "NOT_FOUND", "Published rota not found", 404)
    require(workspace.base_publication_id is None, "REPLACEMENT_SCOPE", "A rota either changes a published one or replaces it from a date, not both")
    if takes_over(db, workspace, pub):
        return pub
    require(pub.current and pub.starts_on < workspace.starts_on < until(pub), "REPLACEMENT_SCOPE",
            "Replace from a day inside the published rota, after its first day", 409)
    others = [p for p in current_publications(db, [workspace.department_id], workspace.starts_on, workspace.ends_on, light=True) if p.id != pub.id]
    require(not others, "REPLACEMENT_SCOPE", "Another published rota is in force on these days; a replacement can replace one rota", 409)
    return pub


def make_room(db, workspace):
    """At publish: refuse an undecided overlap, then supersede the amended rota or trim the replaced one.
    Returns (superseded publication or None, trimmed publication or None, effective_until for the new publication)."""
    start, end = window(db, workspace)
    found = current_publications(db, [workspace.department_id], start, end, light=True)
    if workspace.base_publication_id:
        require([p.id for p in found] == [workspace.base_publication_id], "PUBLICATION_HEAD_CHANGED",
                "The published rota this changes was changed or replaced meanwhile; start again from the current one", 409,
                overlaps(db, workspace.department_id, workspace))
        old = found[0]
        if old.effective_until:
            # An amendment of a partly replaced rota stays within the days it is still in force.
            zone = zone_of(db, workspace.department_id)
            outside = db.scalar(select(func.count()).select_from(m.Shift).where(
                m.Shift.workspace_id == workspace.id, m.Shift.start >= local_midnight(old.effective_until, zone)))
            require(not outside, "REPLACED_DAYS", f"{outside} session{'s are' if outside != 1 else ' is'} on days a later rota "
                    f"replaced from {old.effective_until.isoformat()}; remove them before publishing", 409)
        old.current = False
        replaced = db.get(m.Workspace, old.workspace_id)
        replaced.status, replaced.revision = "superseded", replaced.revision + 1
        db.flush()  # before the new row: the database refuses two current rotas on one day
        return old, None, old.effective_until
    if archived := takes_over(db, workspace):
        require(not found, "OVERLAPPING_PUBLICATION", "These days already have a published rota; choose how this rota fits", 409,
                overlaps(db, workspace.department_id, workspace))
        archived.current = False
        held = db.get(m.Workspace, archived.workspace_id)
        # Restored later, it is an earlier version, never a second rota in force.
        held.status, held.revision = "superseded", held.revision + 1
        from .common import neutral_rota_name
        held.archive_state = {**(held.archive_state or {}), 'status': 'superseded',
                              'taken': {'name': neutral_rota_name(workspace.name), 'from': archived.starts_on.isoformat()}}
        db.info.pop('_worked_publications', None)
        db.flush()
        return archived, None, None
    if workspace.replaces_publication_id:
        require(any(p.id == workspace.replaces_publication_id for p in found), "PUBLICATION_HEAD_CHANGED",
                "The published rota this replaces was changed or replaced meanwhile; choose again", 409,
                overlaps(db, workspace.department_id, workspace))
        old = check_replacement(db, workspace)
        old.effective_until = workspace.starts_on
        db.flush()
        return None, old, None
    require(not found, "OVERLAPPING_PUBLICATION", "These days already have a published rota; choose how this rota fits", 409,
            overlaps(db, workspace.department_id, workspace))
    return None, None, None


def flags(db, department_id, rows):
    """Per rota in a list: competing drafts for the same days, published rotas it overlaps without a decision and, only
    where there are any, archived published rotas that keep its days (`archived_holds`).
    shortcut: compares every live rota with every other (tens per department); index by date if that grows."""
    live = [r for r in rows if r.status in LIVE and r.archived_at is None]
    if not live:
        return {}
    lo, hi = min(r.starts_on for r in live), max(r.ends_on for r in live)
    W = m.Workspace
    drafts = list(db.execute(select(W.id, W.starts_on, W.ends_on).where(
        _competing_draft_clause(department_id, lo, hi))))
    pubs = current_publications(db, [department_id], lo, hi, light=True)
    archived = [(pub, kept) for pub, kept in _kept(db, department_id, lo, hi) if kept > pub.starts_on]
    result = {}
    for r in live:
        start, end = window(db, r)
        result[r.id] = {"drafts": [i for i, a, b in drafts if i != r.id and a < end and start < b],
                        "publications": [p.id for p in pubs if p.starts_on < end and start < until(p) and not acknowledged(r, p)]}
        if held := [p.id for p, kept in archived if p.starts_on < end and start < kept and not takes_over(db, r, p)]:
            result[r.id]["archived"] = held
    return result

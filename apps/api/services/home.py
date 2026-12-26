"""Home: what needs this person, as counts and short lists.

Every figure is a COUNT or a LIMITed read scoped to the department and to the roles that may act on it, so Home costs
the same with one rota or years of publications. Rotas are read only while live (draft, submitted, approved).
The client owns the wording; each item is {key, count,...} in priority order (most urgent first). A few items carry a
`sample` (the first one or two, names and times only) so a row can say which without opening a list."""
from datetime import timedelta
from collections import OrderedDict
from copy import deepcopy
from math import ceil
from threading import Lock
from zoneinfo import ZoneInfo
from sqlalchemy import and_, case, func, literal, or_, select, union_all
from sqlalchemy.orm import aliased, load_only
from apps.api import models as m
from apps.api.auth import can_read_rules, department_person, require_role
from apps.api.serialization import record
from apps.api.snapshots import collection_fresh_checks, inactive_series_shift_ids
from packages.contracts.audit import NON_CHANGE_AUDIT_ACTIONS
from packages.contracts.schemas import PERMISSIONS, SELF_APPROVED_RECENT_DAYS
from packages.domain.time import aware
from packages.domain.finding_causes import DUTIES_DURING_APPROVED_LEAVE
from . import audit_log, availability, independence, reviews, schedule, scheduling_facts, published_operational
from .independence import person_key, my_actions, active_permissions
from .common import neutral_rota_name, rota_names
from .conditional_reads import EMPTY_ROW_REVISION_STAMP, row_revision_stamp
from apps.api.settings import Settings
from packages.domain.input_manifest import digest

def _recent_change_groups(db, scope, limit):
    """{newest event id: number of events} for the latest changes, reading back only until there are enough of them."""
    E = m.AuditEvent
    group = (func.coalesce(E.detail["batch_id"].as_string(), E.id), E.correlation_id, E.actor_id)
    size = 500
    while True:
        rows = db.execute(select(E.id, E.detail["batch_id"].as_string(), *group).where(*scope)
                          .order_by(E.created_at.desc(), E.seq.desc()).limit(size)).all()
        found = {}
        for ident, batch, *key in rows:
            found.setdefault(tuple(key), (ident, batch))
        if len(found) >= limit or len(rows) < size:
            break
        size *= 8
    found = dict(list(found.items())[:limit])
    batches = {key: ident for key, (ident, batch) in found.items() if batch is not None}
    counts = {}
    if batches:
        # A batch can reach further back than the events read above, so its events are counted, not assumed.
        columns = [set(values) for values in zip(*batches)]
        counts = {tuple(key): count for *key, count in db.execute(select(*group, func.count()).where(
            *scope, *(column.in_(values) for column, values in zip(group, columns))).group_by(*group))}
    return {ident: counts.get(key, 1) for key, (ident, _) in found.items()}


_HOME_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_HOME_CACHE_LOCK = Lock()
_HOME_CACHE_LIMIT = 128
_HOME_PROJECTION_VERSION = 25


def _pending_acknowledgements(actor, today):
    content, receipt = m.DepartmentContent, m.AnnouncementReceipt
    return select(content).outerjoin(receipt,
        and_(receipt.content_id == content.id, receipt.identity_id == actor.identity_id)).where(
            content.department_id == actor.department_id, content.kind == 'announcement', content.active.is_(True),
            content.starts_on <= today, or_(content.ends_on.is_(None), content.ends_on > today),
            content.importance == 'must_acknowledge', receipt.acknowledged_at.is_(None))


def _home_stamp(db, actor, now):
    """Return a bounded invalidation stamp without aggregating every history row."""
    row = db.execute(select(m.Department.revision, m.Department.catalogue_revision,
                            m.Organisation.revision, m.Organisation.input_revision,
                            m.Organisation.availability_revision, m.Organisation.timezone)
                    .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
                    .where(m.Department.id == actor.department_id)
                    ).one()
    # The audit timestamp closes the commit-to-notification gap.  Keep this
    # stamp process-independent so the durable Home projection is shared by
    # every API worker after a deploy.
    from .rota_summary import validation_job_stamp
    # Dated grants start and expire at the department's midnight.
    today = now.astimezone(ZoneInfo(row.timezone)).date()
    content = m.DepartmentContent
    pending = _pending_acknowledgements(actor, today).with_only_columns(content.id, content.revision)
    from .workspace_reads import collection_fingerprint_stamp
    rotas = collection_fingerprint_stamp(db, actor) if actor.permits(
        'coordinator', 'approver', 'programme_lead', 'auditor') else literal(None)
    from .swaps import open_stamp
    latest_audit, acknowledgement_stamp, rota_stamp, swap_stamp = db.execute(
        select(func.max(m.AuditEvent.created_at), row_revision_stamp(db, pending), rotas,
               open_stamp(db, actor.department_id))
        .where(m.AuditEvent.department_id == actor.department_id)).one()
    delegation_edge = review_refresh_at = None
    if actor.roles & reviews.REVIEW_ROLES:
        W, G, D = m.Workspace, m.ReviewDelegation, m.ReviewDecision
        used = select(D.delegation_id).join(W, and_(W.id == D.workspace_id,
            W.content_revision == D.content_revision)).where(W.department_id == actor.department_id,
            W.status == 'submitted', W.archived_at.is_(None), D.delegation_id.is_not(None))
        # A completed interval has a different stamp from the time before it started.
        edge = case((G.expires_at <= now, G.expires_at), (G.starts_at <= now, G.starts_at))
        # Viewers may know their own grant times. Other used grants only invalidate the cache here.
        future = case((G.delegate_id != actor.identity_id, None),
                      (G.starts_at > now, G.starts_at), (G.expires_at > now, G.expires_at))
        delegation_edge, review_refresh_at = db.execute(
            select(func.max(edge), func.min(future)).where(G.department_id == actor.department_id,
                G.revoked.is_(False), or_(G.delegate_id == actor.identity_id, G.id.in_(used)))).one()
    stamp = (*row, latest_audit, acknowledgement_stamp, rota_stamp, swap_stamp, today, delegation_edge, review_refresh_at,
             validation_job_stamp(db, department_id=actor.department_id))
    return stamp, review_refresh_at, acknowledgement_stamp != EMPTY_ROW_REVISION_STAMP


def rota_strip(db, actor, start, end, limit, offset):
    """The Home timeline needs dates and health, without saved edit/approval payloads."""
    from apps.api.auth import require_role
    from apps.api.errors import require
    require_role(actor, 'coordinator', 'approver', 'programme_lead', 'auditor')
    require(0 < (end - start).days <= 366, 'INVALID_RANGE', 'Choose a period of at most one year')
    W = m.Workspace
    rows = list(db.scalars(select(W).options(load_only(W.id, W.name, W.status, W.starts_on, W.ends_on,
        W.revision, W.content_revision, W.base_publication_id, W.department_id, W.accepted_issues,
        W.context_draft_id, W.submitted_fingerprint, W.archived_at)).where(
        W.department_id == actor.department_id, W.archived_at.is_(None), schedule.own_rota(),
        W.status.in_((*schedule.LIVE, 'published')), W.starts_on < end, W.ends_on > start)
        .order_by(W.starts_on, W.id).offset(offset).limit(limit + 1)))
    workspaces = []
    from .job_reads import proposals
    proposal_by_workspace = proposals(db, actor, rows[:limit])
    from .workspace_reads import stored_checks
    checks = stored_checks(db, rows[:limit])
    review_inputs, outdated = reviews.read_input_status(db, rows[:limit], checks=checks)
    fresh = collection_fresh_checks(db, rows[:limit], checks, review_inputs=review_inputs)
    from .rota_summary import NO_CHECK_JOB, checking_workspaces
    checking = checking_workspaces(db, [row.id for row in rows[:limit]])
    names = rota_names(db, actor.roles, actor.person_id, {row.id: row.name for row in rows[:limit]})
    for row in rows[:limit]:
        value = checks[row.id]['health']
        summary = value.get('summary', {})
        if summary:
            summary['fix_list']['summary'].update(checking.get(row.id, NO_CHECK_JOB))
            value = {**value, 'summary': {key: summary[key] for key in (
                'session_count', 'places_needed', 'places_filled', 'places_open', 'sessions_with_gaps',
                'other_gaps', 'issues', 'repair_counts', 'fix_list')}}
        value['fresh'] = row.id in fresh
        workspaces.append({**{key: getattr(row, key) for key in ('id', 'status', 'starts_on', 'ends_on', 'base_publication_id')},
                           'name': names[row.id], 'outdated': row.id in outdated,
                           'health': value, **({'proposal': proposal_by_workspace[row.id]} if row.id in proposal_by_workspace else {})})
    return {'workspaces': workspaces, 'limit': limit, 'offset': offset, 'has_more': len(rows) > limit}

def expiring_credentials(db, actor):
    """The Home card needs the nearest groups and the exact count for its 30-day window."""
    require_role(actor, 'credentialer')
    org = db.get(m.Organisation, actor.organisation_id)
    today = m.now().astimezone(ZoneInfo(org.timezone)).date()
    after = today + timedelta(days=31)  # ends_on is exclusive
    E, G = m.Eligibility, m.CapabilityGrant
    candidates = union_all(*(
        select(literal(kind).label('kind'), item.label('item_id'), model.ends_on, model.id, model.person_id)
        .where(model.department_id == actor.department_id, model.ends_on > today, model.ends_on <= after, live)
        for kind, model, item, live in (
            ('clinic', E, E.service_id, E.withdrawn.is_(False)),
            ('skill', G, G.capability_id, G.revoked.is_(False)),
        )
    )).subquery().c
    count = func.count()
    # The window sum counts all matches before the group limit.
    rows = db.execute(select(candidates.kind, candidates.item_id, candidates.ends_on, count,
                             func.min(candidates.person_id), func.sum(count).over())
                      .group_by(candidates.kind, candidates.item_id, candidates.ends_on)
                      .order_by(candidates.ends_on, candidates.kind, func.min(candidates.id)).limit(6)).all()
    return {'count': int(rows[0][5]) if rows else 0,
            'groups': [{'kind': kind, 'item_id': item_id, 'last_day': end - timedelta(days=1),
                        'count': size, 'person_id': person_id if size == 1 else None}
                       for kind, item_id, end, size, person_id, _ in rows]}


def _home_uncached(db, actor, *, max_days, now, has_pending_acknowledgements):
    org = db.get(m.Organisation, actor.organisation_id)
    review_expires_at = None
    today = now.astimezone(ZoneInfo(org.timezone)).date()
    dept = actor.department_id
    can = actor.permits
    items = []

    def add(priority, key, count, **extra):
        if count:
            items.append((priority, {"key": key, "count": count, **extra}))

    def count(cls, *where):
        return db.scalar(select(func.count()).select_from(cls).where(cls.department_id == dept, *where)) or 0

    rotas = None
    review_rotas = []
    review_workspace_id = None
    if can("coordinator", "approver", "programme_lead", "auditor"):
        W = m.Workspace
        rotas = count(W, W.archived_at.is_(None))
        # Live rotas only (a handful); their stored check says what is left without loading any session.
        # Drafts near today; a rota waiting for review or publishing whatever its month (the Schedule offers it too).
        # ponytail: rotas left submitted or approved are read without a date bound; cap them if a department keeps dozens.
        near_since = today - timedelta(days=max_days)
        near_until = today + timedelta(days=max_days)
        live = list(db.scalars(select(W).options(load_only(W.id, W.name, W.status, W.starts_on, W.ends_on,
            W.revision, W.content_revision, W.base_publication_id, W.submitted_fingerprint, W.submitted_at, W.review_snapshot,
            W.return_note, W.context_draft_id,
            W.archived_at, W.department_id, W.accepted_issues)).where(W.department_id == dept, W.archived_at.is_(None),
            W.status.in_(schedule.LIVE), schedule.own_rota(),
            or_(W.status.in_(('submitted', 'approved')),
                                              and_(W.ends_on > near_since, W.starts_on < near_until)))
            .order_by(W.starts_on, W.id)))
        drafts = [w for w in live if w.status == "draft"]
        names = rota_names(db, actor.roles, actor.person_id, {w.id: w.name for w in live})
        from .rota_summary import NO_CHECK_JOB, checking_workspaces
        checking = checking_workspaces(db, [w.id for w in live])
        from .workspace_reads import stored_checks
        checks = stored_checks(db, live)
        fresh = collection_fresh_checks(db, drafts, checks)
        _, outdated = reviews.read_input_status(db, live, checks=checks)
        review_rotas = [
            {'id': w.id, 'name': names[w.id], 'status': w.status,
             'starts_on': w.starts_on.isoformat(), 'ends_on': w.ends_on.isoformat(),
             'base_publication_id': w.base_publication_id, 'outdated': w.id in outdated}
            for w in live if w.status == 'submitted'
        ]

        def health(w):
            summary = checks[w.id].get('health', {}).get('summary')
            if not summary:
                return False, 0, 0, False
            summary['fix_list']['summary'].update(checking.get(w.id, NO_CHECK_JOB))
            return (w.id in fresh, summary['fix_list']['summary']['must'], summary['places_open'],
                    bool(summary['session_count']))

        def first(rows):
            if not rows:
                return {}
            row = rows[0]
            stored = checks[row.id]
            summary = stored.get('health', {}).get('summary')
            current = row.id in fresh
            return {"rota_id": rows[0].id, "rota_name": names[rows[0].id], "rotas": len(rows),
                    **({'checked': current} if row.status == 'draft' else {}),
                    "checked_at": stored['evaluated_at'],
                    **({'fix_list': {'summary': summary['fix_list']['summary']}}
                       if summary else {})}

        if can("coordinator"):
            checked = {w.id: health(w) for w in drafts}
            # Blocking counts are actionable only while their check is current.
            blocking = [w for w in drafts if checked[w.id][0] and checked[w.id][1]]
            for w in blocking:
                add(10, "blocking", checked[w.id][1], **first([w]))
            A, S, R, P = m.Assignment, m.Shift, m.RequestRecord, m.Person
            conflicts = availability.impact_duties(dept, R.start, R.end).join(R, R.person_id == A.person_id).where(
                S.workspace_id.in_([w.id for w in drafts]), W.status == "draft", R.department_id == dept, R.status == "approved",
                R.counts_as_unavailable.is_(True), R.end > now, A.end > now,
                ~published_operational.amendment_duplicate(db, dept, now))
            inactive_ids = inactive_series_shift_ids(db, select(S.id).where(S.workspace_id.in_([w.id for w in drafts]), S.end > now))
            if inactive_ids:
                conflicts = conflicts.where(S.id.not_in(inactive_ids))
            n = db.scalar(conflicts.with_only_columns(func.count(A.id.distinct()))) or 0
            add(15, "leave_conflicts", n, classification=DUTIES_DURING_APPROVED_LEAVE, sample=[{
                "person": person, "person_id": person_id, "assignment_id": assignment_id,
                "start": aware(start).isoformat(), "end": aware(end).isoformat(),
                "rota_id": rota_id, "rota_name": neutral_rota_name(rota_name), "shift_id": shift_id, "request_id": request_id,
            } for person, person_id, assignment_id, start, end, rota_id, rota_name, shift_id, request_id in db.execute(
                conflicts.with_only_columns(P.display_name, A.person_id, A.id, A.start, A.end, W.id, W.name, S.id, func.min(R.id))
                .join(P, P.id == A.person_id).group_by(A.id, P.display_name, A.start, A.end, W.id, W.name, S.id, S.start)
                .order_by(S.start, A.id).limit(5))] if n else [])
            stale = [w for w in live if w.id in outdated]
            add(30, "resubmit", len(stale), **first(stale))
            flags = schedule.flags(db, dept, live)
            overlapping = [w for w in live if (flags.get(w.id) or {}).get("drafts") or (flags.get(w.id) or {}).get("publications")]
            add(35, "overlap", len(overlapping), **first(overlapping))
            ready = [w for w in drafts if checked[w.id][0] and not checked[w.id][1] and not checked[w.id][2] and checked[w.id][3]]
            add(70, "ready_to_submit", len(ready), **first(ready))
            unchecked = [w for w in drafts if not checked[w.id][0]]
            for w in unchecked:
                add(75, "unchecked", 1, **first([w]))
            returned = [w for w in drafts if w.return_note]
            from .people import visible_identity_references
            returned_refs = visible_identity_references(
                db, actor, [(w.return_note or {}).get("by") for w in returned[:2]], include_unaffiliated=True)
            add(12, "returned", len(returned), sample=[{
                "rota_id": w.id, "rota_name": names[w.id],
                "returned_at": (w.return_note or {}).get("at"),
                "by": (returned_refs.get((w.return_note or {}).get("by")) or {}).get("display_name")
                      or (w.return_note or {}).get("by_name"),
                **({"by_person_id": pid}
                   if (pid := (returned_refs.get((w.return_note or {}).get("by")) or {}).get("person_id")) else {}),
                "reason": (w.return_note or {}).get("reason")
            } for w in returned[:2]])
        if can("approver", "programme_lead"):
            # Route seats and the shared independence predicate both govern actionable reviews.
            mine = []
            from apps.api.auth import held_roles
            context = {'held': held_roles(db, actor.identity_id, actor.department_id),
                       'permissions': active_permissions(db, actor.department_id), 'now': now}
            used_delegations = set()
            for w in live:
                if w.status != 'submitted' or w.id in outdated:
                    continue
                progress = reviews.viewer_progress(db, actor, w, stale_inputs=False, context=context)
                if progress['can_decide']:
                    mine.append(w)
                    used_delegations.update(reviewer['delegation_id'] for step in progress['steps']
                                            for reviewer in step['reviewers'] if reviewer.get('delegation_id'))
            if used_delegations:
                G = m.ReviewDelegation
                review_expires_at = db.scalar(select(func.min(G.expires_at)).where(
                    G.department_id == dept, G.id.in_(used_delegations), G.expires_at > now))
            review_workspace_id = mine[0].id if mine else None
            # ME-28: an amendment says what it is (its changes and their reasons), read from its one change list.
            amendment = {}
            if mine and mine[0].base_publication_id:
                from .published_changes import _disclosed_change, change_list
                lst = change_list(db, mine[0].base_publication_id)
                sent = [c for c in (lst.changes if lst else []) if c.get('workspace_id') == mine[0].id and c['status'] != 'withdrawn']
                reasons = {_disclosed_change(c, db, actor).get('absence_reason') for c in sent}
                amendment = {'amendment': {'changes': len(sent), 'reasons': sorted(reason for reason in reasons if reason)}}
            add(20, "reviews", len(mine), rota_ids=[w.id for w in mine], **first(mine), **amendment)
        if can("coordinator", "approver"):
            approved = [w for w in live if w.status == "approved" and w.id not in outdated]
            add(60, "to_publish", len(approved), **first(approved))
        if can("auditor") and not can("coordinator", "approver", "programme_lead"):
            submitted = [w for w in live if w.status == "submitted"]
            add(80, "in_review", len(submitted), **first(submitted))
    if can_read_rules(actor):
        # Everyone who may open the rules, so no such Home says "All clear" while a rule in force protects nobody.
        from .duty_relative import department_notices
        problems = department_notices(db, dept, today, waiting=False)
        # A rule is named once, but a limit that runs out by itself: two of them can stand in one rule.
        add(20, 'rule_problems', len({(n['rule_id'], n['effect'] in ('runs_out', 'ran_out') and n['line_id']) for n in problems}), sample=problems)

    from .published_changes import absence_attention
    absence = absence_attention(db, actor)
    if absence:
        # One approved absence already explains the operational overlap for its
        # session; keep one server-owned Home cause and Replace action.
        absence_sessions = absence.pop('session_filter')
        operational = published_operational.home_attention(db, actor, exclude_sessions=absence_sessions)
        if operational:
            items.append((15, operational))
        items.append((15, absence))
    else:
        operational = published_operational.home_attention(db, actor)
        if operational:
            items.append((15, operational))

    P, I = m.Person, m.Identity
    # Own decisions appear only with the same explicit permission enforced by the command.
    my_ids = {actor.identity_id, *(db.scalars(select(I.id).where(I.person_id == actor.person_id)) if actor.person_id else ())}
    R = m.RequestRecord
    pending_requests = availability.pending_request_decisions(db, actor)
    waiting = db.scalar(select(func.count()).select_from(pending_requests.subquery())) or 0
    add(25, "requests", waiting, sample=[{"person": n, "person_id": pid, "kind": k, "start": aware(a).isoformat(), "end": aware(b).isoformat()}
        for k, a, b, n, pid in db.execute(pending_requests.with_only_columns(R.kind, R.start, R.end, P.display_name, R.person_id)
            .join(P, P.id == R.person_id).order_by(R.start, R.id).limit(2))] if waiting else [])
    if can("approver"):
        pending = scheduling_facts.pending_query(db, actor, decidable=True)
        waiting_facts = db.scalar(select(func.count()).select_from(pending.subquery())) or 0
        add(26, "scheduling_facts", waiting_facts, sample=[scheduling_facts.approval_item(db, actor, row,
            lambda pid: db.get(P, pid).display_name) for row in db.scalars(pending.order_by(
                m.SchedulingFact.created_at, m.SchedulingFact.seq).limit(2))] if waiting_facts else [])
        Po, Pe = m.Policy, m.PolicyException
        self_actions = my_actions(db, actor)
        others = (Po.status == "proposed", *(() if 'rule.activate' in self_actions else (Po.created_by.not_in(my_ids),)))
        proposed = count(Po, *others)
        proposals = list(db.execute(select(Po.id, Po.name, Po.created_by, Po.definition).where(
            Po.department_id == dept, *others).order_by(Po.created_at, Po.seq).limit(50)).all()) if proposed else []
        sampled = proposals[:3]
        proposal_refs = {}
        if sampled:
            from .people import visible_identity_references
            proposal_refs = visible_identity_references(
                db, actor, [row.created_by for row in sampled], include_unaffiliated=True)
        combined_reach, sample_reaches = _proposed_rules_reach(db, actor, proposals, sample_limit=len(sampled)) if proposals else ("", [])
        add(65, "rules", proposed, sample=[{
            "name": row.name, "by": (proposal_refs.get(row.created_by) or {}).get("display_name"),
            **({"by_person_id": pid}
               if (pid := (proposal_refs.get(row.created_by) or {}).get("person_id")) else {}),
        } for row in sampled],
            reach=combined_reach,
            sample_reaches=sample_reaches,
            link_target=("#rules?source=" + proposals[0].id if proposed == 1 else "#rules?status=waiting") if proposals else None)
        exceptions = (Pe.department_id == dept, Pe.status == "proposed",
                      *(() if 'exception.approve' in self_actions else (independence.subject_independent(
                          db, actor, (Pe.person_id,), Pe.created_by, sql=True),)))
        exception = db.execute(select(Pe.id, Pe.policy_id).where(*exceptions)
                               .order_by(Pe.created_at, Pe.seq).limit(1)).first()
        add(66, "exceptions", count(Pe, *exceptions[1:]),
            link_target=f"#rules?source={exception.policy_id}&exception={exception.id}" if exception else None)
    if can("coordinator"):
        AP = m.AvailabilityPattern
        add(45, "patterns", count(AP, AP.status == "proposed", availability.decision_scope(db, actor, AP)))
        S = m.SwapRequest
        from . import swaps
        agreed = (S.status.in_(swaps.AGREED_STATES), swaps.live_until_clause() > now,
                  S.publication_id.in_(schedule.current_ids(db, dept)))
        if review_workspace_id:
            # The review row opens its first amendment. Other swaps still need their own entry.
            agreed += (or_(S.workspace_id.is_(None), S.workspace_id != review_workspace_id),)
        add(50, "swaps_to_apply", count(S, *agreed), sample=swap_sample(db, dept, agreed))
    if actor.person_id:
        # shortcut: open, unexpired swaps by stored status; one whose colleague lost access still counts until opened.
        S = m.SwapRequest
        for_me = (S.expires_at > now, S.publication_id.in_(schedule.current_ids(db, dept)),
                  or_(and_(S.status == "offered", S.recipient_person_id == actor.person_id),
                      and_(S.status == "counteroffered", S.proposer_person_id == actor.person_id)))
        add(15, "my_swaps", count(S, *for_me), sample=swap_sample(db, dept, for_me))

    if has_pending_acknowledgements:
        from . import audiences
        C = m.DepartmentContent
        acknowledgements = audiences.visible_content(db, actor, today, _pending_acknowledgements(actor, today))
        pending_count = db.scalar(select(func.count()).select_from(acknowledgements.subquery())) or 0
        add(12, "acknowledgements", pending_count, sample=[{"content_id": content_id, "name": name}
            for content_id, name in db.execute(acknowledgements.with_only_columns(C.id, C.name)
                .order_by(C.name, C.id).limit(2))] if pending_count else [])

    current = lambda cls: and_(cls.department_id == dept, cls.starts_on <= today, or_(cls.ends_on.is_(None), cls.ends_on > today))
    if can("admin", "credentialer"):
        from .people import current_relationship, department_people_on
        people = select(func.count()).select_from(m.Person).where(*department_people_on(actor, today))
        E = m.Eligibility
        eligible = select(E.id).where(E.person_id == m.Person.id, E.department_id == dept,
                                      *current_relationship(E, today)).exists()
        add(55, "no_eligibility", db.scalar(people.where(~eligible)) or 0)
    if can("admin", "coordinator"):
        from .people import current_people_counts
        add(56, "no_rank", current_people_counts(db, actor, today)['people_without_current_rank'])
    if can("admin"):
        add(57, "no_hours", count(m.Service, m.Service.active.is_(True), m.Service.calendar_id.is_(None)))
    if can(*PERMISSIONS["feedback.triage"]):
        add(58, "feedback", count(m.FeedbackReport, m.FeedbackReport.status == "new"))
    if can("programme_lead"):
        R = m.Rotation
        from .training import catalogue_scope
        add(85, "rotations_soon", count(R, or_(R.starts_on.between(today, today + timedelta(days=13)),
                                               R.ends_on.between(today + timedelta(days=1), today + timedelta(days=14))),
                                       catalogue_scope(db, actor, "rotations", R)))
    if can(*PERMISSIONS["system.operations"]):
        add(5, "failed_notifications", count(m.Outbox, m.Outbox.state == "failed"))
        add(6, "failed_runs", count(m.Job, m.Job.status == "failed", m.Job.completed_at > now - timedelta(days=1)))
    recent = []
    E = m.AuditEvent
    # Audit readers count the department's self-approved decisions; anyone else their own (what /api/audit lets them read).
    own = () if can(*PERMISSIONS["audit.read"]) else (E.actor_id == actor.identity_id,)
    add(90, "self_approved", count(E, E.created_at > now - timedelta(days=SELF_APPROVED_RECENT_DAYS), E.detail["self_approved"].as_string().is_not(None), *own))
    if can(*PERMISSIONS["audit.read"]):
        # Each command is one change, even when a batch writes one event per request. Separate later Undos of the
        # same batch by correlation; single-record events keep their own row. Count before taking the latest 40.
        newest = _recent_change_groups(db, (E.department_id == dept, E.action.not_in(NON_CHANGE_AUDIT_ACTIONS),
            audit_log.authentication_read_scope(actor),
            or_(E.detail["batch_id"].as_string().is_(None), E.detail["count"].as_integer().is_(None))), 40)
        actor_person = aliased(m.Person)
        recent = [{**record(e, exclude=("detail", "reason")), "actor_display_name": name, "actor_person_id": pid, "count": newest[e.id],
                   "action": ('request.undo' if e.action.endswith('.undo') else 'request.decide')
                             if e.detail.get('batch_id') else e.action} for e, name, pid in db.execute(
            select(E, audit_log.actor_display_name(E, actor_person), audit_log.actor_person_id(E, actor_person))
            .outerjoin(m.Identity, m.Identity.id == E.actor_id)
            .outerjoin(actor_person, and_(
                actor_person.id == m.Identity.person_id,
                department_person(actor.organisation_id, actor.department_id, person=actor_person)))
            .where(E.id.in_(newest))
            .order_by(E.created_at.desc(), E.seq.desc()))]

    mine = []
    if actor.person_id and can("staff", "coordinator", "approver"):
        # Personal rows and authorized open offers, with Requests' waiting-first order and every request kind.
        # Home only needs public summary words and dates: reasons, rota IDs and workflow metadata stay out.
        fields = {"id", "person_id", "source", "type", "stage", "status", "kind", "start", "end", "starts_on",
                  "ends_on", "first_day", "last_day", "duty_type", "open_offer", "proposer_name", "recipient_name",
                  "leave_type_id", "leave_type_name", "counts_as_unavailable", "effective_status", "decided_at",
                  "audience_pending", "audience_failed", "audience_count", "no_eligible_recipients",
                  "no_eligible_recipients_reason"}
        for row in availability.list_all(db, actor, personal=True, limit=5, include_details=False)["items"]:
            if row["source"] == "scheduling_fact":
                mine.append(row)  # Already the safe shared approval projection, including its structured fields and link.
                continue
            summary = {key: value for key, value in row.items() if key in fields}
            if row['source'] == 'request' and row.get('kind') == 'absence_report' and row.get('person_id') == actor.person_id:
                # Only the reporter gets this typed duty binding and explicitly submitted category.
                summary.update({key: row[key] for key in ('assignment_id', 'absence_category', 'created_at') if key in row})
            if row.get("offered_assignment"):
                summary["offered_assignment"] = {key: row["offered_assignment"][key] for key in ("start", "end")}
            mine.append(summary)

    return {"attention": [item for _, item in sorted(items, key=lambda x: x[0])], "rotas": rotas,
            "review_rotas": review_rotas, "my_requests": mine, "recent_changes": recent,
            **({'_review_expires_at': aware(review_expires_at).isoformat()} if review_expires_at else {})}


def home(db, actor, *, settings=None):
    """Render Home once per actor and revision stamp, shared across API workers.

    The stamp is cheap enough to compute on every request.  The existing
    workspace projection table supplies the durable cross-process cache; the
    bounded local cache remains only for a department that has no workspace yet.
    """
    now = m.now()
    settings = settings or Settings()
    max_days = settings.workspace_read_max_days
    revisions, review_refresh_at, has_pending_acknowledgements = _home_stamp(db, actor, now)
    stamp = (_HOME_PROJECTION_VERSION, revisions, settings.publish_test_people_only, actor.is_test)

    def build():
        return _home_uncached(db, actor, max_days=max_days, now=now,
                              has_pending_acknowledgements=has_pending_acknowledgements)

    def response(value):
        data = dict(value)
        deadlines = (review_refresh_at, data.pop('_review_expires_at', None))
        deadline = min((aware(at) for at in deadlines if at is not None), default=None)
        if deadline is not None:
            data['review_refresh_in_ms'] = max(0, ceil((deadline - m.now()).total_seconds() * 1000))
        return data

    from .read_projections import cached_department, department_anchor, department_audience
    audience = department_audience(db, actor, ('home', max_days))
    if (anchor := department_anchor(db, actor.department_id)) is not None:
        return response(cached_department(db, actor, 'home', digest([stamp, max_days]), build,
                                          anchor=anchor, audience=audience))
    key = (actor.department_id, audience, stamp)
    with _HOME_CACHE_LOCK:
        cached = _HOME_CACHE.get(key)
        if cached is not None:
            _HOME_CACHE.move_to_end(key)
            return response(deepcopy(cached))
    value = build()
    with _HOME_CACHE_LOCK:
        _HOME_CACHE[key] = deepcopy(value)
        _HOME_CACHE.move_to_end(key)
        while len(_HOME_CACHE) > _HOME_CACHE_LIMIT:
            _HOME_CACHE.popitem(last=False)
    return response(value)


def _compact_labels(labels, *, limit=2):
    unique = list(dict.fromkeys(label for label in labels if label))
    if not unique:
        return ""
    if len(unique) <= limit:
        return ", ".join(unique)
    return f"{', '.join(unique[:limit])} and {len(unique) - limit} more"


def _proposed_rules_reach(db, actor, proposals, *, sample_limit=3):
    """Concise reach summary across waiting rule proposals (tenant-scoped, batched, zero N+1)."""
    from packages.domain.rank_words import rank_text
    from packages.domain.rule_explainer import WHO_FIELDS, WHERE_FIELDS, _tree_values
    who_fields = WHO_FIELDS | {"eligible_service_ids"}
    where_fields = WHERE_FIELDS
    scope_aliases = {
        "person_id": "person_ids", "category_id": "category_ids", "programme_id": "programme_ids",
        "rotation_type_id": "rotation_type_ids", "cohort_id": "cohort_ids", "service_id": "service_ids",
        "location_id": "location_ids", "assignment_type_id": "assignment_type_ids",
    }
    who_order = ("person_ids", "category_ids", "tags", "programme_ids", "rotation_type_ids",
                 "cohort_ids", "capability_ids", "eligible_service_ids")
    where_order = ("service_ids", "location_ids", "assignment_type_ids")

    def extract_scope(scope, fields):
        out = {}
        for field in fields:
            raw = scope.get(field)
            if not raw:
                continue
            target = scope_aliases.get(field, field)
            bucket = out.setdefault(target, [])
            for item in (raw if isinstance(raw, (list, tuple, set)) else (raw,)):
                if item and item not in bucket:
                    bucket.append(item)
        for field, found in _tree_values(scope.get("conditions"), fields, positive_only=True).items():
            target = scope_aliases.get(field, field)
            bucket = out.setdefault(target, [])
            for item in found:
                if item and item not in bucket:
                    bucket.append(item)
        return out

    parsed = []
    ids_by_field = {}
    all_ids = set()

    def collect(values):
        for field, vals in values.items():
            if not vals:
                continue
            bucket = ids_by_field.setdefault(field, set())
            for value in vals:
                sval = str(value)
                bucket.add(sval)
                all_ids.add(sval)

    for row in proposals:
        definition = row.definition if isinstance(row.definition, dict) else {}
        rule = definition.get("rule") if isinstance(definition.get("rule"), dict) else {}
        any_everyone = False
        any_all_where = False
        who_vals = {field: [] for field in who_order}
        where_vals = {field: [] for field in where_order}
        if rule.get("kind") == "catalogue":
            lines = rule.get("lines") or []
            if not lines:
                any_everyone = True
                any_all_where = True
            for line in lines:
                if not isinstance(line, dict):
                    continue
                line_who = _tree_values(line.get("who"), who_fields, positive_only=True)
                line_where = _tree_values(line.get("where"), where_fields, positive_only=True)
                if not any(line_who.values()):
                    any_everyone = True
                else:
                    collect(line_who)
                    for field in who_order:
                        who_vals[field].extend(line_who.get(field, ()))
                if not any(line_where.values()):
                    any_all_where = True
                else:
                    collect(line_where)
                    for field in where_order:
                        where_vals[field].extend(line_where.get(field, ()))
        else:
            scope = definition.get("scope") if isinstance(definition.get("scope"), dict) else {}
            scoped_who = extract_scope(scope, who_fields)
            scoped_where = extract_scope(scope, where_fields)
            if not any(scoped_who.values()):
                any_everyone = True
            else:
                collect(scoped_who)
                for field in who_order:
                    who_vals[field].extend(scoped_who.get(field, ()))
            if not any(scoped_where.values()):
                any_all_where = True
            else:
                collect(scoped_where)
                for field in where_order:
                    where_vals[field].extend(scoped_where.get(field, ()))
        parsed.append((any_everyone, any_all_where, who_vals, where_vals))

    dept = actor.department_id
    tags = {tid: f"#{name}" for tid, name in db.execute(
        select(m.Tag.id, m.Tag.name).where(m.Tag.department_id == dept, m.Tag.id.in_(all_ids))
    ).all()} if all_ids else {}

    def lookup(model, field_keys, col=None, *, person_scoped=False):
        wanted = set()
        for fk in field_keys:
            wanted.update(ids_by_field.get(fk, ()))
        wanted -= tags.keys()
        if not wanted:
            return {}
        where = (department_person(actor.organisation_id, dept, person=model),) if person_scoped else (model.department_id == dept,)
        if model is m.Category:
            return {rid: rank_text({"name": name, "short_code": code}) for rid, name, code in db.execute(
                select(model.id, model.name, model.short_code).where(*where, model.id.in_(wanted))
            ).all()}
        name_col = col or model.name
        return {rid: name for rid, name in db.execute(
            select(model.id, name_col).where(*where, model.id.in_(wanted))
        ).all() if name}

    labels_by_field = {
        "person_ids": lookup(m.Person, ("person_ids",), m.Person.display_name, person_scoped=True),
        "category_ids": lookup(m.Category, ("category_ids",)),
        "programme_ids": lookup(m.Programme, ("programme_ids",)),
        "rotation_type_ids": lookup(m.RotationType, ("rotation_type_ids",)),
        "cohort_ids": lookup(m.Cohort, ("cohort_ids",)),
        "capability_ids": lookup(m.Capability, ("capability_ids",)),
        "service_ids": lookup(m.Service, ("service_ids", "eligible_service_ids")),
        "location_ids": lookup(m.Location, ("location_ids",)),
        "assignment_type_ids": lookup(m.AssignmentType, ("assignment_type_ids",)),
    }

    def resolve_list(vals_map, order):
        out = []
        for field in order:
            table = labels_by_field.get("service_ids" if field == "eligible_service_ids" else field, {})
            for value in vals_map[field]:
                sval = str(value)
                if sval in tags:
                    label = tags[sval]
                elif field == "tags":
                    label = sval if sval.startswith("#") else f"#{sval}"
                else:
                    label = table.get(sval)
                    if label and field == "eligible_service_ids":
                        label = f"Can work at {label}"
                if label and label not in out:
                    out.append(label)
        return out

    per_rule = []
    formatted = []
    for any_everyone, any_all_where, who_vals, where_vals in parsed:
        who_labels = resolve_list(who_vals, who_order)
        where_labels = resolve_list(where_vals, where_order)
        who_text = "Everyone" if (any_everyone or not who_labels) else _compact_labels(who_labels)
        where_text = "" if (any_all_where or not where_labels) else _compact_labels(where_labels)
        text = f"{who_text} · {where_text}" if where_text else who_text
        per_rule.append((any_everyone, any_all_where, who_labels, where_labels, text))
        formatted.append(text)

    if any(everyone and all_where for everyone, all_where, _, _, _ in per_rule):
        combined = "Everyone"
    elif per_rule and all(everyone or not who for everyone, _, who, _, _ in per_rule):
        all_wheres = [w for _, _, _, wheres, _ in per_rule for w in wheres]
        combined = f"Everyone · {_compact_labels(all_wheres)}" if all_wheres else "Everyone"
    else:
        combined = _compact_labels(formatted) or "Everyone"
    return combined, formatted[:sample_limit]


def swap_sample(db, dept, where):
    """The swap expiring first among `where`: both names and the offered duty's time (nothing from its message)."""
    S, A, P = m.SwapRequest, m.Assignment, m.Person
    rows = db.execute(select(S.proposer_person_id, S.recipient_person_id, A.start, A.end).join(A, A.id == S.first_assignment_id)
                      .where(S.department_id == dept, *where).order_by(S.expires_at, S.seq).limit(1)).all()
    if not rows:
        return []
    proposer, recipient, start, end = rows[0]
    names = dict(db.execute(select(P.id, P.display_name).where(P.id.in_((proposer, recipient)))).all())
    return [{"proposer": names.get(proposer), "recipient": names.get(recipient), "proposer_id": proposer,
             "recipient_id": recipient, "start": aware(start).isoformat(), "end": aware(end).isoformat()}]

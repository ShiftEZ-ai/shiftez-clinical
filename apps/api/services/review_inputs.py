"""Explain a changed review basis, and keep a review whose changed inputs reach no duty or rule of its rota.

`reviews.inputs_match` stays the fast answer: the same full inputs, or the same review inputs (advisory rules and
other objective inputs never send a review back). Only when the review inputs differ does this module compare
them one source at a time against the checkpoint saved at submission.

Reader first (DELIVERY.md § Rollback-safe stored formats): this release reads checkpoints and stale-review notices,
but `REVIEW_EXPLANATION_WRITES` keeps writing the previous formats (no checkpoint, no notice) until a separate writer
activation. Without a checkpoint every changed review goes back, as before, with a neutral reason.

A cause is neutral evidence (no person, no note). `reason_text` renders it for one reader under the department's
leave disclosure (services/leave_disclosure.py).
"""
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import load_only

from apps.api import input_changes, models as m
from apps.api.serialization import json_value
from packages.contracts import schemas as s
from packages.domain.input_manifest import digest, project, review_token
from packages.domain.time import aware
from packages.domain.validation_scope import AVAILABILITY_SOURCES, availability_reach, checked_availability

LIVE = frozenset({'submitted', 'approved'})
# Score context is not a rule input (issue 2470): a change to it keeps the review.
UNCHECKED_SOURCES = frozenset({'score_baseline'})
RULE_INPUTS = frozenset({'selectors', 'live_safety:live_safety'})
GENERIC_REASON = 'Rules, people or availability changed since it was submitted.'
UNKNOWN_REASON = 'Review inputs changed and their effect could not be verified.'
CHECKING_REASON = 'Review inputs changed. Checking whether the change reaches this rota.'
RULE_REASON = 'A rule affecting this rota changed.'
SOURCE_LABELS = {
    'policies': 'A rule', 'exceptions': 'A rule exception', 'people': 'A staff record',
    'memberships': 'A department membership', 'grants': 'A capability grant', 'eligibilities': 'A staff eligibility',
    'rotations': 'A rotation', 'shifts': 'A duty', 'types': 'A duty type',
    'availability_patterns': 'A weekly availability pattern', 'scheduling_facts': 'A scheduling fact',
    'event_occurrences': 'An event occurrence', 'closures': 'A closure', 'date_sets': 'A date set',
}
REQUEST_LABELS = {'meeting': 'Approved meeting', 'leave': 'Approved leave'}
DEPENDENCIES = frozenset({'staffing requirements', 'a staffing rule', 'a quota window', 'a leave-buffer restriction',
                          'the rotation leave policy'})
VERDICT = 'review_verdict'
# Bump when the comparison or a cause's shape changes: stored verdicts and their warm receipts are then recomputed.
VERDICT_VERSION = 3
CHECKPOINT_VERSION = 2
NOTICE = 'review_stale'
UNKNOWN = {'code': 'unknown'}
CHECKING = {'code': 'checking'}


def writes_enabled():
    """Read the writer constant at call time; tests switch it on for synthetic records only."""
    return s.REVIEW_EXPLANATION_WRITES


def _review_scope(db, workspace, data):
    scoped = dict(data)
    if workspace.base_publication_id:
        from .published_changes import validation_scope
        validation_scope(db, workspace, scoped)
    return scoped


def _explaining_source(manifest, key):
    """The source row a review input is the hash of; an aggregate (such as the live safety review digest) has none."""
    row = manifest['sources'].get(key)
    return row if row is not None and row['hash'] == manifest['review_inputs'].get(key) else None


def checkpoint(db, workspace, data):
    """The review inputs at submission, one hash per source, kept with the current review only.

    Availability facts are kept for people still active, so a later change can be judged on both sides. With the
    writer constant off this writes nothing (the previous format)."""
    if not writes_enabled():
        return None
    value = data['input_manifest']
    sources = {}
    for key in value['review_inputs']:
        row = _explaining_source(value, key)
        if row is None:
            continue
        info = project(row, ('id', 'kind', 'hash', 'source_kind', 'source_id'))
        if row['kind'] in AVAILABILITY_SOURCES and data['people'].get(row['facts'].get('person_id'), {}).get('active'):
            info['facts'] = row['facts']
        sources[key] = info
    return json_value({'version': CHECKPOINT_VERSION, 'review_token': value['review_token'],
                       'fingerprint': data['fingerprint'], 'content_revision': workspace.content_revision,
                       'format': value['format'],
                       'components': {key: value['components'][key] for key in ('content', 'toolchain')},
                       'inputs': value['review_inputs'], 'live_input': value.get('review_live_input'),
                       'sources': sources, 'audit_watermark': input_changes.watermark(db, workspace.department_id)})


def scrub_for_person(db, organisation_id, person_id):
    """Remove a leaver's availability facts from every saved review checkpoint in the organisation.

    A checkpoint that cannot be read is cleared instead: its review then goes back, and erasure never stops."""
    W, D = m.Workspace, m.Department
    workspaces = db.scalars(select(W).join(D).options(load_only(W.review_input_checkpoint)).where(
        D.organisation_id == organisation_id, W.review_input_checkpoint.is_not(None)).order_by(W.id).with_for_update(of=W))
    scrubbed = 0
    for workspace in workspaces:
        saved = workspace.review_input_checkpoint
        sources = saved.get('sources') if isinstance(saved, dict) else None
        if not isinstance(sources, dict) or not all(isinstance(row, dict) for row in sources.values()):
            workspace.review_input_checkpoint = None
            scrubbed += 1
            continue
        related = {key for key, row in sources.items()
                   if not isinstance(row.get('facts', {}), dict) or (row.get('facts') or {}).get('person_id') == person_id}
        if related:
            workspace.review_input_checkpoint = {**saved, 'sources': {
                key: {k: v for k, v in row.items() if k != 'facts'} if key in related else row
                for key, row in sources.items()}}
            scrubbed += 1
    return scrubbed


def _authenticated(before, workspace, value):
    """Raise ValueError unless the checkpoint reproduces the submitted review token and fingerprint."""
    if not isinstance(before, dict) or before.get('version') != CHECKPOINT_VERSION:
        raise ValueError('No current review checkpoint')
    if (not workspace.submitted_fingerprint or before['fingerprint'] != workspace.submitted_fingerprint
            or before['review_token'] != (workspace.review_snapshot or {}).get('input_fingerprint')
            or before['content_revision'] != workspace.content_revision or before['format'] != value['format']):
        raise ValueError('The checkpoint belongs to another submission')
    inputs = before['inputs']
    full = dict(inputs)
    if before['live_input'] is not None:
        full['live_safety:live_safety'] = before['live_input']
    if review_token(before['components'], full) != before['review_token']:
        raise ValueError('The checkpoint does not reproduce the submitted review token')
    for key, row in before['sources'].items():
        if (inputs.get(key) is None or row['hash'] != inputs[key] or f"{row['kind']}:{row['id']}" != key
                or 'facts' in row and digest(row['facts']) != row['hash']):
            raise ValueError('A checkpoint source does not match its submitted input')


def _side(data, before, after):
    # Rebuild the availability rows on one side of the change; indexes and caches are rebuilt from them.
    replaced = {(row['kind'], row['facts']['id']) for row in [*before.values(), *after.values()]}
    side = {key: value for key, value in data.items() if not (key.startswith('_') and key.endswith('_cache'))}
    side.pop('_person_rows', None)
    for kind in AVAILABILITY_SOURCES:
        side[kind] = [row for row in data.get(kind, ()) if (kind, row.get('id')) not in replaced] + [
            row['facts'] for row in before.values() if row['kind'] == kind]
    return side


def _availability_cause(db, workspace, data, old, new):
    """The first reach of the changed availability: its current impact first, then the impact it had."""
    for row in [*old.values(), *new.values()]:
        checked_availability(row)  # every changed row on either side has a known kind and interval
    current = _review_scope(db, workspace, data)
    prior = _review_scope(db, workspace, _side(data, old, new))
    reach, side = availability_reach(current, [new[key] for key in sorted(new)]), 'now'
    if reach is None:
        reach, side = availability_reach(prior, [old[key] for key in sorted(old)]), 'before'
    if reach is None:
        return None
    source, day, dependency, on_duty = reach
    key = f"{source['kind']}:{source['id']}"
    change = 'moved' if key in old and key in new else 'removed' if key in old else 'added'
    facts = source['facts']
    request_kind = None
    availability = db.get(m.Availability, facts['id'])
    if side == 'now' and availability is not None and availability.request_id:
        request = db.get(m.RequestRecord, availability.request_id)
        if (request and request.department_id == workspace.department_id and request.status == 'approved'
                and request.kind in REQUEST_LABELS):
            request_kind = request.kind
    return {'code': 'availability', 'kind': facts['kind'], 'availability_id': facts['id'], 'request_kind': request_kind,
            'day': day.isoformat(), 'on_duty': on_duty, 'dependency': dependency, 'change': change, 'side': side}


def _source_cause(changes, events, zone):
    for change in changes:
        ref = input_changes.source_ref(change)
        if ref[0] in SOURCE_LABELS and (event := events.get(ref)):
            return {'code': 'source', 'source': ref[0], 'change': change['change'],
                    'day': aware(event.created_at).astimezone(zone).date().isoformat()}
    return None


def _compare(db, workspace, data):
    """(cause, provenance) for a review whose review inputs changed; cause None keeps the review."""
    value = data['input_manifest']
    before = workspace.review_input_checkpoint
    try:
        _authenticated(before, workspace, value)
    except (AttributeError, KeyError, TypeError, ValueError):
        return UNKNOWN, None
    old_inputs, new_inputs = before['inputs'], value['review_inputs']
    changed = {key for key in old_inputs.keys() | new_inputs.keys()
               if old_inputs.get(key) != new_inputs.get(key)} - {f'{kind}:{kind}' for kind in UNCHECKED_SOURCES}
    if not changed and all(before['components'][key] == value['components'][key] for key in ('content', 'toolchain')):
        return None, None
    old_sources = {key: before['sources'][key] for key in changed if key in before['sources']}
    new_sources = {key: row for key in changed if (row := _explaining_source(value, key)) is not None}
    refs = {key: input_changes.source_ref(old_sources.get(key) or new_sources[key])
            for key in changed if key in old_sources or key in new_sources}
    events = input_changes.input_audits(db, set(refs.values()), workspace.department_id, before['audit_watermark'])
    # Who caused the change, for the test-people notice guard: every changed input, attributed or not.
    provenance = {'actor_ids': sorted({event.actor_id for event in events.values() if event.actor_id}),
                  'unattributed': sum(refs.get(key) not in events for key in changed)}
    availability = {key for key in changed if key.split(':', 1)[0] in AVAILABILITY_SOURCES}
    others = changed - availability
    cause = None
    try:
        # Both sides need complete evidence for every changed availability key; anything less is unknown.
        if any(key in old_inputs and 'facts' not in old_sources.get(key, {}) or
               key in new_inputs and 'facts' not in new_sources.get(key, {}) for key in availability):
            raise ValueError('Incomplete availability evidence')
        if availability:
            cause = _availability_cause(db, workspace, data,
                                        {key: old_sources[key] for key in availability & old_sources.keys()},
                                        {key: new_sources[key] for key in availability & new_sources.keys()})
    except (AssertionError, AttributeError, KeyError, TypeError, ValueError):
        cause = UNKNOWN
    if others or any(before['components'][key] != value['components'][key] for key in ('content', 'toolchain')):
        zone = ZoneInfo(data['organisation']['timezone'])
        changes = input_changes.source_differences({k: old_sources[k] for k in others & old_sources.keys()},
                                                   {k: new_sources[k] for k in others & new_sources.keys()})
        # A named availability reach stays the explanation when another input also changed.
        if cause is None or cause is UNKNOWN:
            cause = _source_cause(changes, events, zone) or (
                {'code': 'rule'} if others & RULE_INPUTS and cause is None else UNKNOWN)
    return cause, (provenance if cause is not None else None)


def comparison(db, workspace, data):
    """(cause, provenance) for these inputs, once per transaction."""
    cache = db.info.setdefault('_review_input_causes', {})
    key = (workspace.id, workspace.content_revision, workspace.submitted_fingerprint, data['fingerprint'],
           digest(workspace.review_input_checkpoint))
    if key not in cache:
        cache[key] = _compare(db, workspace, data)
    return cache[key]


def stale_cause(db, workspace, data):
    """Why a review whose review inputs changed must be resubmitted, or None when no change reaches its rota."""
    return comparison(db, workspace, data)[0]


def _render_day(day):
    return f'{day.day} {day:%B}'


def reason_text(db, cause, department_id, *, planning):
    """Render a cause for one reader. Leave type and leave-only dates follow the department's leave disclosure."""
    if cause is None:
        return None
    from datetime import date
    code = cause.get('code')
    if code == 'checking':
        return CHECKING_REASON
    if not planning:
        return GENERIC_REASON
    if code == 'rule':
        return RULE_REASON
    if code == 'source' and cause.get('source') in SOURCE_LABELS:
        return f"{SOURCE_LABELS[cause['source']]} was {cause['change']} on {_render_day(date.fromisoformat(cause['day']))}."
    if code != 'availability' or cause.get('dependency') not in DEPENDENCIES | {None}:
        return UNKNOWN_REASON
    from .leave_types import KIND_LABELS
    department = db.get(m.Department, department_id)
    availability = db.get(m.Availability, cause['availability_id'])
    disclose = bool(department and department.leave_reason_display != 'none' and availability is not None
                    and availability.department_id == department_id)
    label = (REQUEST_LABELS.get(cause.get('request_kind')) or KIND_LABELS.get(cause['kind'])) if disclose else None
    label = label or 'An availability change'
    # A duty's day is planning information; a day with no duty is the absence's own date.
    when = f" on {_render_day(date.fromisoformat(cause['day']))}" if cause['on_duty'] or disclose else ''
    dependency, side, change = cause['dependency'], cause['side'], cause['change']
    if side == 'before' and change == 'removed':
        return f'{label} was removed from a duty{when}.' if dependency is None else (
            f'{label} was removed and affected {dependency}{when}.')
    if side == 'before':
        return f'{label} was moved away from a duty{when}.' if dependency is None else (
            f'{label} was moved and no longer affects {dependency}{when}.')
    return f'{label} overlaps a duty{when}.' if dependency is None else f'{label} affects {dependency}{when}.'


def viewer_reason(db, actor, workspace, cause):
    return reason_text(db, cause, workspace.department_id, planning=actor.permits(*s.TEAM_READER_ROLES))


class _InputsMoved(Exception):
    """The rota's inputs moved during this read: answer without storing a verdict under the wrong stamp."""


def read_causes(db, workspaces, current):
    """The cause of each review whose review inputs changed; a review kept by reach has none.

    Verdicts are stored as read projections bound to both fingerprint pairs and the checkpoint. A single rota is
    rebuilt when needed; a list never rebuilds a snapshot per rota and shows a missing verdict as still checking."""
    if not workspaces:
        return {}
    from .read_projections import CANONICAL_AUDIENCE, cached

    W, C = m.Workspace, m.WorkspaceReadProjection
    by_id = {w.id: w for w in workspaces}
    saved = dict(db.execute(select(W.id, W.review_input_checkpoint).where(W.id.in_(list(by_id)))).all())
    stamps = {wid: digest([VERDICT_VERSION, w.submitted_fingerprint, (w.review_snapshot or {}).get('input_fingerprint'),
                           list(current[wid]), digest(saved.get(wid))]) for wid, w in by_id.items()}
    if len(by_id) > 1:
        values = {wid: value for wid, stamp, value in db.execute(select(C.workspace_id, C.stamp, C.value).where(
            C.workspace_id.in_(list(by_id)), C.audience == CANONICAL_AUDIENCE, C.kind == VERDICT))
            if stamp == stamps[wid] and value is not None}
        missing = CHECKING
    else:
        def build(wid):
            from apps.api.snapshots import domain_snapshot
            workspace = by_id[wid]
            data = db.info.get('read_snapshots', {}).get(wid)
            if data is None or 'review_inputs' not in data['input_manifest'] or not data['input_manifest'].get('sources'):
                data = domain_snapshot(db, workspace)
            if [data['input_manifest']['token'], data['input_manifest']['review_token']] != list(current[wid]):
                raise _InputsMoved
            cause, provenance = comparison(db, workspace, data)
            return {'cause': cause, 'provenance': provenance}
        try:
            values = cached(db, list(by_id), VERDICT, stamps, build, audience=CANONICAL_AUDIENCE)
        except _InputsMoved:
            values = {}
        missing = UNKNOWN
    result = {}
    for wid in by_id:
        value = values.get(wid)
        if value is None:
            result[wid] = {**missing}
        elif value['cause'] is not None:
            result[wid] = {**value['cause'], 'provenance': value['provenance']}
    return result


def _submission_key(workspace):
    return f'{NOTICE}:{workspace.id}:{workspace.content_revision}:{workspace.submitted_fingerprint}'


def sync_notice(db, workspace, cause, insert):
    """Tell the rota's coordinators once per stale episode that it must be resubmitted (delivery rechecks why).

    An episode ends when the review is current again: a later change starts a new episode with its own notice.
    A notice that found nothing to say at delivery (the change was undone first) is queued again, with a fresh
    send window and delivery switches. Writes nothing until writer activation."""
    if not writes_enabled() or cause is not None and cause.get('code') == 'checking':
        return
    O = m.Outbox
    prefix = _submission_key(workspace) + ':'
    rows = list(db.scalars(select(O).where(O.department_id == workspace.department_id, O.kind == NOTICE,
                                           O.event_key.startswith(prefix, autoescape=True)).order_by(O.created_at)))
    open_rows = [row for row in rows if not row.payload.get('closed')]
    if cause is None:
        for row in open_rows:
            if row.payload.get('reason'):
                row.payload = {**row.payload, 'closed': True}
        return
    if not open_rows:
        db.execute(insert(O).values(department_id=workspace.department_id, event_key=f'{prefix}{len(rows) + 1}',
                                    kind=NOTICE, payload={'workspace_id': workspace.id,
                                    'delivery_at_enqueue': m.delivery_switches(db, workspace.department_id)}
                                    ).on_conflict_do_nothing(index_elements=['event_key']))
        return
    for row in open_rows:
        if row.state == 'available_in_app' and not row.payload.get('reason'):
            row.payload = {'workspace_id': workspace.id,
                           'delivery_at_enqueue': m.delivery_switches(db, workspace.department_id)}
            row.state, row.attempts, row.last_error = 'queued', 0, None
            row.created_at = row.next_attempt_at = m.now()


def notice_targets(db, event, roles, identities=None):
    """Coordinators who can access the rota of a stale-review notice."""
    from .workspace_access import access_record

    workspace = db.get(m.Workspace, event.payload.get('workspace_id'))
    if workspace is None or workspace.department_id != event.department_id:
        return set()
    shared = access_record(db, workspace)['visibility'] == 'shared'
    targets = {ident for ident, held in roles.items() if 'coordinator' in held
               and (shared or ident == workspace.created_by)}
    if identities is None:
        identities = {identity.id: identity for identity in db.scalars(select(m.Identity).where(
            m.Identity.id.in_(targets), m.Identity.disabled.is_(False)))}
    return targets & identities.keys()


def notice(db, event, roles, identities):
    """Recheck the submission, the review and its audience before any channel sends. No cause: nothing to send."""
    from . import reviews

    workspace = db.get(m.Workspace, (event.payload or {}).get('workspace_id'))
    if (workspace is None or workspace.department_id != event.department_id or workspace.status not in LIVE
            or workspace.archived_at is not None or (event.payload or {}).get('closed')
            or not event.event_key.startswith(_submission_key(workspace) + ':')):
        return None, set()
    cause = reviews.read_input_status(db, [workspace])[1].get(workspace.id)
    if cause is None or cause.get('code') == 'checking':
        return None, set()
    return cause, notice_targets(db, event, roles, identities)

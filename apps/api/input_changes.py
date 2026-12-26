"""Sanitized source references on the existing command audit, including bulk histories."""
from sqlalchemy import and_, event, select, delete, func, column, JSON, true, inspect, case, literal
from sqlalchemy.orm import Session
from . import models as m
from .errors import require

KINDS = {m.Organisation: 'organisation', m.Department: 'department',
         m.Person: 'people', m.Membership: 'memberships', m.Eligibility: 'eligibilities',
         m.CapabilityGrant: 'grants', m.Availability: 'availability', m.StaffWish: 'wishes',
         m.WishOverride: 'wish_overrides', m.Policy: 'policies', m.PolicyException: 'exceptions',
         m.SchedulingFact: 'scheduling_facts', m.Shift: 'shifts', m.Assignment: 'assignments',
         m.Publication: 'publications', m.Rotation: 'rotations', m.ProgrammeMembership: 'programme_memberships',
         m.Mentorship: 'mentorships', m.AvailabilityPattern: 'availability_patterns',
         m.EventOccurrence: 'event_occurrences', m.TagMember: 'tag_members'}
POLICY_INPUT_FIELDS = ('definition', 'status', 'active', 'starts_on', 'ends_on')


def rules_changed(facts):
    """Classify live governed-rule drift, excluding display edits and generated person facts."""
    kind = KINDS[m.Policy]
    for fact in facts:
        if fact['kind'] == 'live_safety':
            def active(side):
                policies = {}
                for row in (fact.get(side) or {}).get(kind, []):
                    if row.get('status') == 'active' and row.get('active', True):
                        policies.setdefault(row['id'], {})[row.get('revision')] = tuple(
                            row.get(key) for key in POLICY_INPUT_FIELDS)
                return policies

            before, after = active('before'), active('after')
            if before.keys() != after.keys():
                return True
            for ident, previous in before.items():
                current = after[ident]
                if len(previous) == len(current) == 1 and (None in previous or None in current):
                    # A rota-local binding can expose the revision of an unchanged
                    # live rule. Its effect is checked separately on current inputs.
                    if next(iter(previous.values())) != next(iter(current.values())):
                        return True
                elif previous != current:
                    return True
    return False


_KIND_ALIASES = {'policy': 'policies', 'scheduling_fact': 'scheduling_facts', 'exception': 'exceptions',
                 'department_settings': 'department', 'organisation_settings': 'organisation'}
# Manifest sources that project a record the audit names differently.
_SOURCE_KIND_ALIASES = {'rotation_leave_availability': 'availability', 'types': 'assignment_types',
                        '_duty_capabilities': 'capabilities', '_duty_categories': 'categories', '_duty_programmes': 'programmes'}


def _actor_key(row):
    """The audit reference that names who changed this manifest source."""
    kind = row.get('source_kind', row['kind'])
    return _SOURCE_KIND_ALIASES.get(kind, kind), row.get('source_id', row['id'])


def _tracked_fields(row, kind):
    from packages.domain.input_manifest import FIELDS, SHIFT_FIELDS, PARTICIPANT_FIELDS
    if isinstance(row, m.Policy):
        return POLICY_INPUT_FIELDS
    if isinstance(row, m.Shift):
        return (*SHIFT_FIELDS, 'participants')  # As in `shift_input`: a session's people are part of its input.
    if isinstance(row, m.Assignment):
        return (*PARTICIPANT_FIELDS, 'shift_id')
    if isinstance(row, m.Availability):
        return FIELDS['rotation_leave_availability']  # The leave type decides rotation leave checks.
    return FIELDS.get(kind, ())


def _record_ref(refs, kind, ident, version):
    kind = _KIND_ALIASES.get(kind, kind)
    refs[kind, ident] = {'kind': kind, 'id': ident, 'revision': version}


def record_bulk_changes(db, *, deleted=(), updated=()):
    """Record Core bulk deletes and updates using the same classification as `collect`."""
    if not db.info.get('_track_input_changes'):
        return
    refs = db.info.setdefault('_input_changes', {})
    metadata_only = db.info.setdefault('_input_metadata_only', set())
    for row in deleted:
        if type(row) in KINDS:
            _record_ref(refs, KINDS[type(row)], row.id, row.revision)
    for row, changed_fields, version in updated:
        if type(row) not in KINDS:
            continue
        kind = KINDS[type(row)]
        fields = _tracked_fields(row, kind)
        if fields and not any(field in fields for field in changed_fields if field != 'id'):
            metadata_only.add((kind, row.id))
            continue
        metadata_only.discard((kind, row.id))
        _record_ref(refs, kind, row.id, version)


def bulk_delete(db, model, *criteria, **execution_options):
    """Execute a Core SQL bulk delete and record removed input refs when tracking is active."""
    statement = delete(model).where(*criteria)
    if execution_options:
        statement = statement.execution_options(**execution_options)
    if not db.info.get('_track_input_changes') or model not in KINDS:
        db.execute(statement)
        return None
    columns = (model.id, model.revision, model.wish_id) if model is m.WishOverride else (model.id, model.revision)
    result = db.execute(statement.returning(*columns))
    refs = db.info.setdefault('_input_changes', {})
    metadata_only = db.info.setdefault('_input_metadata_only', set())
    kind = KINDS[model]
    for row in sorted(result.all(), key=lambda item: item[0]):
        if model is m.WishOverride:
            ident, version, wish_id = row
            refs['wishes', wish_id] = {'kind': 'wishes', 'id': wish_id, 'revision': None}
        else:
            ident, version = row
        metadata_only.discard((kind, ident))
        _record_ref(refs, kind, ident, version)
    return None


@event.listens_for(Session, 'before_flush')
def collect(db, _context, _instances):
    if not db.info.get('_track_input_changes'):
        return
    refs = db.info.setdefault('_input_changes', {})
    metadata_only = db.info.setdefault('_input_metadata_only', set())
    rows = set(db.new) | set(db.dirty) | set(db.deleted)
    # Classify ORM edits before their history records, retaining the classification across flushes. One flush can hold
    # several versions of a record: in revision order the newest is the one named, whatever order the set gives.
    for row in sorted(rows, key=lambda row: (1, row.object_revision) if isinstance(row, m.DefinitionHistory) else (0, 0)):
        if isinstance(row, m.DefinitionHistory):
            kind, ident, version = row.kind, row.object_id, row.object_revision
        elif type(row) in KINDS:
            kind, ident, version = KINDS[type(row)], row.id, row.revision
            if isinstance(row, m.Department):
                from packages.domain.input_manifest import generation_input
                previous = inspect(row).attrs.generation_defaults.history.deleted
                if previous and generation_input(previous[0]) != generation_input(row.generation_defaults):
                    refs['generation_options', ident] = {'kind': 'generation_options', 'id': ident, 'revision': version}
            if row in db.dirty:
                fields = _tracked_fields(row, kind)
                # A later display-name edit must not take credit for an earlier scheduling change.
                if fields and not any(inspect(row).attrs[key].history.has_changes()
                                      for key in fields if key != 'id' and key in inspect(row).attrs):
                    metadata_only.add((kind, ident))
                    continue
                metadata_only.discard((kind, ident))
        else:
            continue
        if ident is None:
            row.id = ident = m.uid()
        kind = _KIND_ALIASES.get(kind, kind)
        if isinstance(row, m.DefinitionHistory) and (kind, ident) in metadata_only:
            continue
        if isinstance(row, m.WishOverride):
            refs['wishes', row.wish_id] = {'kind': 'wishes', 'id': row.wish_id, 'revision': None}
        _record_ref(refs, kind, ident, version)


# An event is recorded a moment after its time, so the last one recorded is always among the newest by time.
WATERMARK_EVENTS = 1_000


def watermark(db, department_id):
    """The insertion number of the department's last event, without looking up that of every event it ever had."""
    E = m.AuditEvent
    newest = select(E.id).where(E.department_id == department_id).order_by(E.created_at.desc()).limit(WATERMARK_EVENTS).subquery()
    return db.scalar(select(func.max(m.RecordInsertion.seq)).where(
        m.RecordInsertion.table_name == E.__tablename__, m.RecordInsertion.record_id.in_(select(newest.c.id)))) or 0


def comparison_sources(manifest):
    """Source rows are retained JSON, including the keys used for attribution lookups."""
    sources = manifest.get('sources') if isinstance(manifest, dict) else None
    require(isinstance(sources, dict) and sources and all(
        isinstance(row, dict) and all(isinstance(row.get(field), str) and row[field]
                                      for field in ('kind', 'id', 'hash'))
        and key == row['kind'] + ':' + row['id']
        and all(isinstance(row[field], str) for field in ('source_kind', 'source_id') if field in row)
        and (row.get('person_id') is None or isinstance(row['person_id'], str))
        and isinstance(row.get('facts'), dict) for key, row in sources.items()),
        'INPUT_COMPARISON_UNAVAILABLE', 'The saved scheduling inputs cannot be compared', 409)
    return sources


def require_comparable(condition):
    require(condition, 'INPUT_COMPARISON_UNAVAILABLE', 'The saved scheduling inputs cannot be compared', 409)


def comparison_person(ident):
    require_comparable(isinstance(ident, str) and bool(ident.strip()) and '\x00' not in ident)
    return ident


def comparison_people(source):
    """Collect person references in the retained manifest projection before pagination."""
    from packages.domain.input_manifest import FIELDS

    facts, kind = source['facts'], source['kind']
    if kind == 'people':
        ident = comparison_person(source['id'])
        require_comparable(facts.get('id') == ident and source.get('source_id', ident) == ident)
        require_comparable(all(row.get('person_id', ident) == ident for row in (source, facts)))
        yield ident
    if 'person_id' in FIELDS.get(kind, ()):
        require_comparable(source.get('person_id') == facts.get('person_id'))
    if source.get('person_id') is not None:
        yield comparison_person(source['person_id'])
    if kind == 'shifts':
        participants = facts.get('participants')
        require_comparable(isinstance(participants, list))
        for seat in participants:
            require_comparable(isinstance(seat, dict))
            yield comparison_person(seat.get('person_id'))
    if kind == 'tags':
        members = facts.get('members', {})
        require_comparable(isinstance(members, dict) and isinstance(members.get('people', []), list))
        yield from map(comparison_person, members.get('people', []))
    if kind == 'fairness_history':
        # Goal measurements are indexed by subject, then by partner for pair exposure.
        for goal in facts.values():
            if goal is None:
                continue
            require_comparable(isinstance(goal, dict))
            individuals, pairs = goal.get('people', {}), goal.get('pairs', {})
            require_comparable(isinstance(individuals, dict) and isinstance(pairs, dict))
            yield from map(comparison_person, individuals)
            for subject, partners in pairs.items():
                yield comparison_person(subject)
                require_comparable(isinstance(partners, dict))
                yield from map(comparison_person, partners)
    if kind == 'applied_planning_population':
        require_comparable(isinstance(facts.get('value'), list))
        yield from map(comparison_person, facts['value'])
    yield from nested_people(facts)


def nested_people(facts):
    # These keys also occur in projected duty participants, template lines,
    # recurrence defaults and person selectors inside the source facts.
    pending = [facts]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            for field in ('_balance_people', 'person_amounts'):
                if field in node:
                    require_comparable(isinstance(node[field], dict))
                    yield from map(comparison_person, node[field])
            for field in ('person_id', 'mentor_id', 'supervisor_person_id', 'partner_id', 'other_person_id'):
                if node.get(field) is not None:
                    yield comparison_person(node[field])
            for field in ('person_ids', 'population_people', 'default_person_ids', 'excluded_person_ids', 'included_person_ids',
                          'when_person_ids', 'supervisor_ids', 'usual_assignee_ids'):
                if node.get(field) is not None:
                    require_comparable(isinstance(node[field], list))
                    yield from map(comparison_person, node[field])
            if node.get('field') in ('person_ids', 'usual_assignee_ids') and 'values' in node:
                require_comparable(isinstance(node['values'], list))
                yield from map(comparison_person, node['values'])
            pending.extend(node.values())


def reconciliation_people(receipt):
    # Include placement conflicts, weekly links and validation details as well
    # as both sides of every changed fact, even outside the requested page.
    yield from nested_people(receipt)
    for fact in receipt.get('changed_facts', []):
        if fact.get('person_name') is not None:
            require_comparable(fact.get('person_id') is not None)
        if fact['kind'] == 'people':
            yield comparison_person(fact['id'])
        if fact['kind'] in ('people', 'tags', 'fairness_history', 'applied_planning_population'):
            for key in ('facts', 'before', 'after'):
                if fact.get(key) is not None:
                    yield from comparison_people({**fact, 'facts': fact[key]})


def department_names(db, department_id, people):
    from .auth import department_person
    if not people:
        return {}
    return dict(db.execute(select(m.Person.id, m.Person.display_name).select_from(m.Person)
        .join(m.Department, m.Department.id == department_id)
        .where(m.Person.id.in_(people), department_person(m.Department.organisation_id, department_id))).all())


def changed_facts(db, frozen, current, department_id, since):
    if frozen.get('input_manifest') is None:
        return []  # Legacy evidence cannot establish which facts changed or who changed them.
    require(type(since) is int and 0 <= since < 2**63,
            'INPUT_COMPARISON_UNAVAILABLE', 'The saved scheduling history cannot be verified', 409)
    before, after = (comparison_sources(x.get('input_manifest')) for x in (frozen, current))
    rows, people = [], set()
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if old and new and old['hash'] == new['hash']:
            continue
        # Both sides can supply retained facts, even when the label comes
        # from the current row. Validate before returning any of the batch.
        for source in (old, new):
            if source is None:
                continue
            people.update(comparison_people(source))
        ref = new or old
        rows.append({**{k: ref[k] for k in ('kind', 'id', 'source_id', 'source_kind', 'person_id', 'facts',
                    'first_day', 'last_day', 'starts_on', 'ends_on', 'start', 'end', 'wish_kind') if k in ref},
            'change': 'added' if old is None else 'removed' if new is None else 'changed',
            'before': (old or {}).get('facts'), 'after': (new or {}).get('facts'),
            'actor': None, 'attribution_complete': False})
    if not rows:
        return []
    keys = {_actor_key(row) for row in rows}
    actors = {}
    if db.bind.dialect.name == 'sqlite':
        entries = func.json_each(m.AuditEvent.detail, '$.input_changes').table_valued(column('value', JSON))
        kind, ident = func.json_extract(entries.c.value, '$.kind'), func.json_extract(entries.c.value, '$.id')
    else:
        source = m.AuditEvent.detail['input_changes']
        source = case((func.json_typeof(source) == 'array', source), else_=literal([], JSON))
        entries = func.json_array_elements(source).table_valued(column('ref', JSON)).render_derived()
        kind, ident = entries.c.ref['kind'].as_string(), entries.c.ref['id'].as_string()
    # Joined, not looked up for each event: the few insertions after `since` are found first, by their number.
    inserted = m.RecordInsertion
    ranked = select(kind.label('kind'), ident.label('id'), m.AuditEvent.actor_id,
        func.row_number().over(partition_by=(kind, ident), order_by=inserted.seq.desc()).label('position')).select_from(
            m.AuditEvent).join(inserted, and_(inserted.table_name == m.AuditEvent.__tablename__,
                inserted.record_id == m.AuditEvent.id)).join(entries, true()).where(
                m.AuditEvent.department_id == department_id,
                inserted.seq > since, ident.in_({key[1] for key in keys})).subquery()
    for kind, ident, actor in db.execute(select(ranked.c.kind, ranked.c.id, ranked.c.actor_id).where(ranked.c.position == 1)):
        if (kind, ident) in keys:
            actors[kind, ident] = actor
    ids = set(actors.values())
    names = dict(db.execute(select(m.Identity.id, m.Identity.display_name).where(m.Identity.id.in_(ids))).all()) if ids else {}
    person_names = department_names(db, department_id, people)
    require(person_names.keys() == people, 'INPUT_COMPARISON_UNAVAILABLE',
            'The saved scheduling inputs cannot be compared', 409)
    for row in rows:
        actor = actors.get(_actor_key(row))
        row['actor'] = {'id': actor, 'display_name': names.get(actor)} if actor else None
        row['attribution_complete'] = actor is not None
        if row.get('person_id'):
            row['person_name'] = person_names.get(row['person_id'])
    return rows

"""Sanitized source references on the existing command audit, including bulk histories."""
from sqlalchemy import event, select, func, column, JSON, true, inspect, case, literal
from sqlalchemy.orm import Session
from . import models as m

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


@event.listens_for(Session, 'before_flush')
def collect(db, _context, _instances):
    if not db.info.get('_track_input_changes'):
        return
    refs = db.info.setdefault('_input_changes', {})
    metadata_only = db.info.setdefault('_input_metadata_only', set())
    rows = set(db.new) | set(db.dirty) | set(db.deleted)
    # Classify ORM edits before their history records, retaining the classification across flushes.
    for row in sorted(rows, key=lambda row: isinstance(row, m.DefinitionHistory)):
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
                from packages.domain.input_manifest import FIELDS, SHIFT_FIELDS, PARTICIPANT_FIELDS
                fields = FIELDS.get(kind, ())
                if isinstance(row, m.Policy):
                    fields = POLICY_INPUT_FIELDS
                elif isinstance(row, m.Shift):
                    fields = SHIFT_FIELDS
                elif isinstance(row, m.Assignment):
                    fields = PARTICIPANT_FIELDS
                # A later display-name edit must not take credit for an earlier scheduling change.
                if fields and not any(inspect(row).attrs[key].history.has_changes()
                                      for key in fields if key not in {'id', 'revision'} and key in inspect(row).attrs):
                    metadata_only.add((kind, ident))
                    continue
                metadata_only.discard((kind, ident))
        else:
            continue
        if ident is None:
            row.id = ident = m.uid()
        kind = {'policy': 'policies', 'scheduling_fact': 'scheduling_facts', 'exception': 'exceptions',
                'department_settings': 'department', 'organisation_settings': 'organisation'}.get(kind, kind)
        if isinstance(row, m.DefinitionHistory) and (kind, ident) in metadata_only:
            continue
        if isinstance(row, m.WishOverride):
            refs['wishes', row.wish_id] = {'kind': 'wishes', 'id': row.wish_id, 'revision': None}
        refs[kind, ident] = {'kind': kind, 'id': ident, 'revision': version}


def watermark(db, department_id):
    return db.scalar(select(func.max(m.AuditEvent.seq)).where(m.AuditEvent.department_id == department_id)) or 0


def source_differences(before, after):
    rows = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if old and new and old['hash'] == new['hash']:
            continue
        ref = new or old
        rows.append({**{k: v for k, v in ref.items() if k not in {'hash', 'created_by', 'component'}},
            'change': 'added' if old is None else 'removed' if new is None else 'changed',
            'before': (old or {}).get('facts'), 'after': (new or {}).get('facts'),
            'actor': None, 'attribution_complete': False})
    return rows


def source_ref(row):
    kind = row.get('source_kind', row['kind'])
    return ('availability' if kind == 'rotation_leave_availability' else kind,
            row.get('source_id', row['id']))


def input_audits(db, keys, department_id, since):
    if not keys:
        return {}
    events = {}
    if db.bind.dialect.name == 'sqlite':
        entries = func.json_each(m.AuditEvent.detail, '$.input_changes').table_valued(column('value', JSON))
        kind, ident = func.json_extract(entries.c.value, '$.kind'), func.json_extract(entries.c.value, '$.id')
    else:
        source = m.AuditEvent.detail['input_changes']
        source = case((func.json_typeof(source) == 'array', source), else_=literal([], JSON))
        entries = func.json_array_elements(source).table_valued(column('ref', JSON)).render_derived()
        kind, ident = entries.c.ref['kind'].as_string(), entries.c.ref['id'].as_string()
    ranked = select(kind.label('kind'), ident.label('id'), m.AuditEvent.actor_id, m.AuditEvent.action,
        m.AuditEvent.created_at,
        func.row_number().over(partition_by=(kind, ident), order_by=m.AuditEvent.seq.desc()).label('position')).select_from(
            m.AuditEvent).join(entries, true()).where(m.AuditEvent.department_id == department_id,
                m.AuditEvent.seq > since, ident.in_({key[1] for key in keys})).subquery()
    fields = [ranked.c[key] for key in ('kind', 'id', 'actor_id', 'action', 'created_at')]
    for row in db.execute(select(*fields).where(ranked.c.position == 1)):
        if (row.kind, row.id) in keys:
            events[row.kind, row.id] = row
    return events


def changed_facts(db, frozen, current, department_id, since):
    if not frozen.get('input_manifest'):
        return []  # Legacy evidence cannot establish which facts changed or who changed them.
    before, after = (x.get('input_manifest', {}).get('sources', {}) for x in (frozen, current))
    rows = source_differences(before, after)
    actors = {key: event.actor_id for key, event in input_audits(
        db, {source_ref(row) for row in rows}, department_id, since).items()}
    ids = set(actors.values())
    names = dict(db.execute(select(m.Identity.id, m.Identity.display_name).where(m.Identity.id.in_(ids))).all()) if ids else {}
    people = {r['person_id'] for r in rows if r.get('person_id')}
    person_names = dict(db.execute(select(m.Person.id, m.Person.display_name).where(m.Person.id.in_(people))).all()) if people else {}
    for row in rows:
        actor = actors.get(source_ref(row))
        row['actor'] = {'id': actor, 'display_name': names.get(actor)} if actor else None
        row['attribution_complete'] = actor is not None
        if row.get('person_id'):
            row['person_name'] = person_names.get(row['person_id'])
    return rows

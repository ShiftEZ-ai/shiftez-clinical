"""Database adapter for the domain's current people facts; no stored values are changed."""
from unicodedata import normalize
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select

from apps.api import models as m
from apps.api.auth import department_person, person_access
from apps.api.errors import Problem
from apps.api.serialization import record
from packages.domain.people import current_people as project_people
from packages.domain.validation import person_active_on


def active_people_on(day):
    return func.coalesce(person_active_on(m.Person.active, m.Person.inactive_from, day), False)


def current_relationship(cls, day):
    return (cls.withdrawn.is_(False), cls.starts_on <= day, cls.ends_on.is_(None) | (cls.ends_on > day))


def current_memberships(day):
    membership = m.Membership
    return select(membership.id).where(membership.person_id == m.Person.id,
                                       *current_relationship(membership, day)).correlate(m.Person)


def current_rank_memberships(department_id, day):
    return current_memberships(day).where(m.Membership.department_id == department_id)


def current_department_member(department_id, day):
    return active_people_on(day) & current_rank_memberships(department_id, day).exists()


def department_people_on(actor, day):
    return m.Person.organisation_id == actor.organisation_id, current_department_member(actor.department_id, day)


def organisation_members_on(organisation_id, day):
    return current_memberships(day).join(m.Department, m.Department.id == m.Membership.department_id).where(
        m.Department.organisation_id == organisation_id).exists()


def shared_people_matches(actor, day, *name_filters):
    from .search import search_name_key

    P = m.Person
    in_department = current_rank_memberships(actor.department_id, day).exists()
    # Count namesakes before removing local choices or paging.
    matching = select(P.id, P.display_name.label('name'), in_department.label('local_member'),
        func.count().over(partition_by=search_name_key(P.display_name)).label('name_count')).where(
            P.organisation_id == actor.organisation_id, active_people_on(day),
            organisation_members_on(actor.organisation_id, day), *name_filters).subquery()
    return select(matching.c.id, matching.c.name, (matching.c.name_count > 1).label('ambiguous')).where(
        matching.c.local_member.is_(False))


def picker_people(db, actor, organisation, day, *, search, offset, limit):
    from .search import contains_literal, display_name_words, search_name_key

    P = m.Person
    words = display_name_words(search)
    sharing = organisation.share_people_between_departments
    if words:
        # A repeated word adds no letters: "a A" is one character of a name, below the two the search needs.
        if not sharing or sum(map(len, {normalize('NFC', word.lower()) for word in words})) < 2:
            return {'people': [], 'sharing': sharing, 'has_more': False}
        name_key = search_name_key(P.display_name)
        choices = shared_people_matches(actor, day, *(contains_literal(name_key, search_name_key(word)) for word in words))
    else:
        choices = select(P.id, P.display_name.label('name')).where(*department_people_on(actor, day))
    columns = choices.selected_columns
    people = db.execute(choices.order_by(func.lower(columns.name), columns.id)
                        .offset(offset).limit(limit + 1)).mappings().all()
    return {'people': [dict(row) for row in people[:limit]], 'sharing': sharing, 'has_more': len(people) > limit}


def saved_session_people(db, actor, shift_id):
    P, A = m.Person, m.Assignment
    assigned = select(A.id).where(A.shift_id == shift_id,
        or_(A.person_id == P.id, A.supervisor_person_id == P.id)).correlate(P).exists()
    return dict(db.execute(select(P.id, P.display_name).where(P.organisation_id == actor.organisation_id, assigned)).all())


def organisation_people_by_id(db, actor, person_ids):
    """Limit an ID lookup to the acting organisation."""
    P = m.Person
    rows = db.scalars(select(P).where(P.id.in_(person_ids), P.organisation_id == actor.organisation_id))
    return {row.id: row for row in rows if row not in db.deleted}


def picker_person_access(db, actor, person_id, organisation, day, *, saved=False, local_people=None):
    """Keep normal department authority and scope newly shared references to this use."""
    try:
        cached = local_people if local_people is not None and person_id in local_people else None
        person = person_access(db, actor, person_id, department_people=cached)
    except Problem as denied:
        if denied.code != 'NOT_FOUND' or not (saved or organisation.share_people_between_departments):
            raise
        person = organisation_people_by_id(db, actor, [person_id]).get(person_id)
        if person is None:
            raise
        if not saved:
            from .search import search_name_key
            matches = shared_people_matches(actor, day,
                search_name_key(m.Person.display_name) == search_name_key(person.display_name))
            match = db.execute(matches.where(matches.selected_columns.id == person_id)).one_or_none()
            if match is None or match.ambiguous:
                raise
        return person
    if local_people is not None:
        local_people[person_id] = person
    return person


def period_records(db, department_id, first, last):
    return {name: [record(r) for r in db.scalars(select(cls).where(cls.department_id == department_id,
                cls.starts_on < last, cls.ends_on.is_(None) | (cls.ends_on > first)))]
            for name, cls in {'memberships': m.Membership, 'eligibilities': m.Eligibility,
                              'grants': m.CapabilityGrant, 'rotations': m.Rotation,
                              'programme_memberships': m.ProgrammeMembership}.items()}


def imported_aliases(db, actor, person_ids=None):
    aliases = {}
    mapping_table = m.SourceMapping
    query = select(mapping_table).where(mapping_table.department_id == actor.department_id,
        mapping_table.target_kind == 'people', mapping_table.source_key.startswith('alias:'))
    if person_ids is not None:
        query = query.where(mapping_table.target_id.in_(person_ids))
    for mapping in db.scalars(query):
        aliases.setdefault(mapping.target_id, set()).add(mapping.source_key.removeprefix('alias:'))
    return aliases


def current_people(db, actor, day, *, person_ids=(), people=None):
    org = db.get(m.Organisation, actor.organisation_id)
    if people is None:
        people = {p.id: record(p) for p in db.scalars(select(m.Person).where(
            department_person(actor.organisation_id, actor.department_id),
            m.Person.id.in_(person_ids)))}
    data = {'organisation': {'timezone': org.timezone}, 'people': people}
    for name, cls in (('categories', m.Category), ('programmes', m.Programme),
                      ('rotation_types', m.RotationType), ('cohorts', m.Cohort)):
        from .training import catalogue_scope
        data[name] = {r.id: record(r) for r in db.scalars(select(cls).where(cls.department_id == actor.department_id,
            catalogue_scope(db, actor, name, cls)))}
    for name, cls in (('memberships', m.Membership), ('programme_memberships', m.ProgrammeMembership), ('rotations', m.Rotation)):
        data[name] = [record(r) for r in db.scalars(select(cls).where(cls.department_id == actor.department_id,
            cls.person_id.in_(people),
            *current_relationship(cls, day),
            catalogue_scope(db, actor, name, cls)))]
    result = project_people(data, day)
    members = {row['person_id'] for row in data['memberships']}
    active_members = [facts for person_id, facts in result['people'].items() if facts['active'] and person_id in members]
    result['current_member_ids'] = members
    result['active_people'] = len(active_members)
    result['people_without_current_rank'] = sum(not facts['current_category_ids'] for facts in active_members)
    return result


def current_people_counts(db, actor, day=None):
    """Count active department people and those without an effective rank here."""
    day = day or m.now().astimezone(ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)).date()
    category = m.Category
    has_rank = current_rank_memberships(actor.department_id, day).join(
        category, category.id == m.Membership.category_id).where(
        category.department_id == actor.department_id,
        category.active.is_(True),
        category.starts_on <= day,
        category.ends_on.is_(None) | (category.ends_on > day),
    ).exists()
    active, unranked = db.execute(select(func.count(), func.count().filter(~has_rank))
        .select_from(m.Person).where(*department_people_on(actor, day))).one()
    return {"active_people": active, "people_without_current_rank": unranked}


from .contacts import LEGACY_FIELDS as CONTACT_FIELDS


def visible_person(actor, person, contacts=()):
    """Fail closed for stored/legacy contacts: only the shared contact reader may supply values."""
    person = {key: value for key, value in person.items() if key not in CONTACT_FIELDS | {'contacts'}}
    if not actor.permits('admin', 'coordinator'):
        fields = {'id', 'revision', 'display_name', 'given_name', 'family_name', 'active', 'title', 'tags', 'display_title',
                  'current_category_ids', 'current_programme_ids', 'current_rotation_type_ids', 'current_cohort_ids',
                  'colour', 'short_code', 'rota_name', 'rota_aliases', 'aliases', 'employee_number_redacted', 'directory_order'}
        if actor.permits('approver'):
            fields.add('directory_section')
        person = {key: value for key, value in person.items() if key in fields}
    if contacts:
        person['contacts'] = list(contacts)
        person.update({c['legacy_field']: c['value'] for c in contacts if c.get('legacy_field')})
    return person


def visible_people(db, actor, people, *, directory=False):
    from .contacts import visible_contacts
    contacts = visible_contacts(db, actor, people)
    out = []
    for person in people:
        entry = visible_person(actor, person, contacts.get(person['id'], ()))
        if directory and 'directory_section' in person:
            entry['directory_section'] = person['directory_section']
        out.append(entry)
    return out


def visible_identity_names(db, actor, identity_ids):
    """Resolve department-affiliated actor names once, with the same person privacy projection as people reads."""
    identity_ids = {identity_id for identity_id in identity_ids if identity_id}
    if not identity_ids:
        return {}
    I, P, B = m.Identity, m.Person, m.RoleBinding
    department_binding = select(B.id).where(B.identity_id == I.id, B.department_id == actor.department_id).exists()
    rows = db.execute(select(I.id, I.display_name, I.person_id, P.id, P.display_name, P.organisation_id)
        .outerjoin(P, P.id == I.person_id)
        .where(I.id.in_(identity_ids),
               (I.id == actor.identity_id) | department_binding)).all()
    names = {}
    for identity_id, identity_name, person_id, linked_person_id, person_name, organisation_id in rows:
        if linked_person_id and organisation_id == actor.organisation_id:
            person = visible_person(actor, {'id': linked_person_id, 'display_name': person_name})
            names[identity_id] = person.get('display_name')
        else:
            names[identity_id] = identity_name
    return names


def add_visible_identity_names(rows, names):
    return [{**row, 'by_name': names.get(row.get('by'))} for row in (rows or [])]


def with_adjustment_names(db, actor, workspace_record):
    adjustments = workspace_record.get('rule_adjustments') or []
    overrides = workspace_record.get('target_overrides') or []
    names = visible_identity_names(db, actor, [row.get('by') for row in (*adjustments, *overrides)])
    workspace_record['rule_adjustments'] = add_visible_identity_names(adjustments, names)
    workspace_record['target_overrides'] = add_visible_identity_names(overrides, names)
    return workspace_record


def duty_ranks(db, department_id, shifts, zone):
    """Expose dated rank labels on authorised duties without disclosing membership/contact rows."""
    from datetime import timedelta
    from packages.domain.time import aware
    from packages.domain.supervision_teams import with_duty_ranks

    pending = [s for s in shifts if any('rank' not in p for p in s['participants'])]
    if not pending:
        return shifts
    people = {p['person_id'] for s in pending for p in s['participants'] if 'rank' not in p}
    days = [aware(s['start']).astimezone(ZoneInfo(zone)).date() for s in pending]
    first, end = min(days), max(days) + timedelta(days=1)
    M, C = m.Membership, m.Category
    memberships = [record(r) for r in db.scalars(select(M).where(M.department_id == department_id,
        M.person_id.in_(people), M.starts_on < end, M.ends_on.is_(None) | (M.ends_on > first)))]
    categories = {r.id: record(r) for r in db.scalars(select(C).where(C.department_id == department_id,
        C.id.in_({r['category_id'] for r in memberships})))} if memberships else {}
    return with_duty_ranks({'organisation': {'timezone': zone}, 'memberships': memberships,
                            'categories': categories}, shifts)

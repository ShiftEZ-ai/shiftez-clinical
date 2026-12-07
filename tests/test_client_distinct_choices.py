"""Same-named choices (two people with one name) told apart in the one shared field and picker, from the real compiled
dom.ts in Node (logic only): by their hint (a short code), else their group (a rank), else their place in a stable order
by id; unique labels stay as they are. Sample labels are synthetic, not human names."""
import json

from .test_client_staff_states import node

SAME = 'Member 001 (test)'


def told(client_modules, choices):
    return node(client_modules, 'dom.js', f"m.distinct({json.dumps(choices)}).map(c=>[c.value,c.label,c.hint??null])")


def test_same_named_people_are_told_apart_by_code_then_rank_then_order(client_modules):
    # By short code (the hint moves into the name, so it is not said twice); the repeats follow their ids.
    got = told(client_modules, [{'value': 'p2', 'label': SAME, 'hint': 'BB', 'group': 'Rank A'},
                                {'value': 'x', 'label': 'Member 002 (test)', 'hint': 'CC'},
                                {'value': 'p1', 'label': SAME, 'hint': 'AA', 'group': 'Rank A'}])
    assert got == [['p1', f'{SAME} · AA', None], ['x', 'Member 002 (test)', 'CC'], ['p2', f'{SAME} · BB', None]]
    # No code, or the same one: by rank.
    got = told(client_modules, [{'value': 'p2', 'label': SAME, 'group': 'Rank B'}, {'value': 'p1', 'label': SAME, 'group': 'Rank A'}])
    assert [g[1] for g in got] == [f'{SAME} · Rank A', f'{SAME} · Rank B'] and [g[0] for g in got] == ['p1', 'p2']
    # Nothing tells them apart: their place in the order by id, the same on every open.
    got = told(client_modules, [{'value': 'p2', 'label': SAME, 'group': 'Rank A'}, {'value': 'p1', 'label': SAME, 'group': 'Rank A'}])
    assert got == [['p1', f'{SAME} · 1', None], ['p2', f'{SAME} · 2', None]]


def test_unique_labels_are_unchanged_and_telling_apart_twice_changes_nothing(client_modules):
    unique = [{'value': 'a', 'label': 'Clinic A'}, {'value': 'b', 'label': 'Clinic B'}, {'value': '', 'label': 'Clinic A'}]
    assert node(client_modules, 'dom.js', f"(()=>{{const c={json.dumps(unique)};return m.distinct(c)===c;}})()") is True
    twice = [{'value': 'p2', 'label': SAME}, {'value': 'p1', 'label': SAME}]
    assert node(client_modules, 'dom.js', f"(()=>{{const once=m.distinct({json.dumps(twice)});return m.distinct(once)===once;}})()") is True


def test_combined_and_partial_disambiguation_uses_rank_and_code_before_numbers(client_modules):
    # Two share a rank with distinct codes, one has another rank with no code: all three separate without bare numbers.
    got = told(client_modules, [
        {'value': 'p3', 'label': SAME, 'group': 'Rank B'},
        {'value': 'p2', 'label': SAME, 'hint': 'BB', 'group': 'Rank A'},
        {'value': 'p1', 'label': SAME, 'hint': 'AA', 'group': 'Rank A'},
    ])
    assert got == [
        ['p1', f'{SAME} · Rank A · AA', None],
        ['p2', f'{SAME} · Rank A · BB', None],
        ['p3', f'{SAME} · Rank B', None],
    ]
    # Two are tied in Rank A with no codes while a third has Rank B: only the tied pair takes numbers.
    got = told(client_modules, [
        {'value': 'p3', 'label': SAME, 'group': 'Rank B'},
        {'value': 'p2', 'label': SAME, 'group': 'Rank A'},
        {'value': 'p1', 'label': SAME, 'group': 'Rank A'},
    ])
    assert got == [
        ['p1', f'{SAME} · Rank A · 1', None],
        ['p2', f'{SAME} · Rank A · 2', None],
        ['p3', f'{SAME} · Rank B', None],
    ]


def test_new_line_choices_leads_with_everyone_and_disambiguates_same_named_entries_and_kinds(client_modules):
    ctx = {
        'me': {'organisation': {'timezone': 'Etc/GMT-2'}, 'roles': ['coordinator']},
        'permits': True,
        'catalogues': {
            'categories': [
                {'id': 'r1', 'name': 'Rank A', 'active': True},
                {'id': 'r2', 'name': 'Rank B', 'active': True},
            ],
            'memberships': [
                {'id': 'm1', 'person_id': 'c1', 'category_id': 'r1', 'active': True},
                {'id': 'm2', 'person_id': 'c2', 'category_id': 'r2', 'active': True},
                {'id': 'm3', 'person_id': 'k1', 'category_id': 'r1', 'active': True},
                {'id': 'm4', 'person_id': 'k2', 'category_id': 'r2', 'active': True},
                {'id': 'm5', 'person_id': 't1', 'category_id': 'r1', 'active': True},
                {'id': 'm6', 'person_id': 't2', 'category_id': 'r1', 'active': True},
                {'id': 'm7', 'person_id': 'u1', 'category_id': 'r1', 'active': True},
            ],
            'people': [
                {'id': 'c2', 'display_name': 'Member Code (test)', 'short_code': 'BB', 'active': True},
                {'id': 'c1', 'display_name': 'Member Code (test)', 'short_code': 'AA', 'active': True},
                {'id': 'k2', 'display_name': 'Member Rank (test)', 'short_code': '', 'active': True},
                {'id': 'k1', 'display_name': 'Member Rank (test)', 'short_code': '', 'active': True},
                {'id': 't2', 'display_name': 'Member Tied (test)', 'short_code': '', 'active': True},
                {'id': 't1', 'display_name': 'Member Tied (test)', 'short_code': '', 'active': True},
                {'id': 'u1', 'display_name': 'Member Solo (test)', 'short_code': 'SO', 'active': True},
                {'id': 'u2', 'display_name': 'Member Solo (test)', 'short_code': 'XX', 'active': False},
            ],
            'services': [{'id': 's1', 'name': 'Shared Place', 'active': True}],
            'locations': [{'id': 'l1', 'name': 'Shared Place', 'active': True}],
            'tags': [{'id': 'g1', 'name': 'Priority', 'labels': ['people'], 'active': True}],
            'tag_members': [{'tag_id': 'g1', 'kind': 'people', 'member_id': 'u1'}],
        },
    }
    got = node(
        client_modules,
        'rule_catalogue.js',
        f"(()=>{{const ctx={json.dumps(ctx)};ctx.permits=()=>true;ctx.navigate=()=>undefined;"
        f"const cs=m.newLineChoices(ctx);return cs.map(c=>[c.value,c.label,c.group??null,c.hint??null]);}})()",
    )
    # First choice is Everyone with empty value and no group.
    assert got[0] == ['', 'Everyone', None, None]

    by_value = {v: (label, group, hint) for v, label, group, hint in got}
    # Same-named people with distinct short codes keep code in label, rank in hint, and kind label.
    assert by_value['person_ids|c1'] == ('Member Code (test) · AA · Person', 'Person', 'Rank A')
    assert by_value['person_ids|c2'] == ('Member Code (test) · BB · Person', 'Person', 'Rank B')
    assert by_value['usual_assignee_ids|c1'] == ('Member Code (test) · AA · Usual assignee', 'Usual assignee', 'Rank A')
    assert by_value['usual_assignee_ids|c2'] == ('Member Code (test) · BB · Usual assignee', 'Usual assignee', 'Rank B')
    # Same-named people without codes are told apart by rank, not bare numbers.
    assert by_value['person_ids|k1'] == ('Member Rank (test) · Rank A · Person', 'Person', None)
    assert by_value['person_ids|k2'] == ('Member Rank (test) · Rank B · Person', 'Person', None)
    assert by_value['usual_assignee_ids|k1'] == ('Member Rank (test) · Rank A · Usual assignee', 'Usual assignee', None)
    assert by_value['usual_assignee_ids|k2'] == ('Member Rank (test) · Rank B · Usual assignee', 'Usual assignee', None)
    # Tied people (same name, same rank, no code) number within each kind (1..2, never 1..4).
    assert by_value['person_ids|t1'] == ('Member Tied (test) · 1 · Person', 'Person', 'Rank A')
    assert by_value['person_ids|t2'] == ('Member Tied (test) · 2 · Person', 'Person', 'Rank A')
    assert by_value['usual_assignee_ids|t1'] == ('Member Tied (test) · 1 · Usual assignee', 'Usual assignee', 'Rank A')
    assert by_value['usual_assignee_ids|t2'] == ('Member Tied (test) · 2 · Usual assignee', 'Usual assignee', 'Rank A')
    # Inactive duplicate is excluded before disambiguation, so the active person stays unadorned by code/number.
    assert 'person_ids|u2' not in by_value
    assert by_value['person_ids|u1'] == ('Member Solo (test) · Person', 'Person', 'Rank A · SO')
    assert by_value['usual_assignee_ids|u1'] == ('Member Solo (test) · Usual assignee', 'Usual assignee', 'Rank A · SO')
    # Same-named clinic and location stay in their own sections and gain their kind labels.
    assert by_value['service_ids|s1'] == ('Shared Place · Clinic', 'Clinic', None)
    assert by_value['location_ids|l1'] == ('Shared Place · Location', 'Location', None)
    assert by_value['eligible_service_ids|s1'] == ('Can work at Shared Place', 'Can work at', None)
    # People tags appear once under Tags and once under Usual assignee, never duplicated as person_ids|g1.
    assert 'person_ids|g1' not in by_value
    assert by_value['tags|g1'] == ('#Priority · Tags', 'Tags', '1 person')
    assert by_value['usual_assignee_ids|g1'] == ('#Priority · Usual assignee', 'Usual assignee', '1 person')

    # Passing newLineChoices into distinct() is a no-op (all labels are already unique).
    idempotent = node(
        client_modules,
        'rule_catalogue.js',
        f"await (async()=>{{const d=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        f"const ctx={json.dumps(ctx)};ctx.permits=()=>true;ctx.navigate=()=>undefined;"
        f"const cs=m.newLineChoices(ctx);return d.distinct(cs)===cs;}})()",
    )
    assert idempotent is True

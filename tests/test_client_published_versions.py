"""Published versions ordering and rota-qualified Current status, run against the real compiled published_versions.ts
in Node: displayed period > department today > closest upcoming > most recent past, newest version first within a rota,
and every current version qualified to its own rota rather than an unqualified global 'Current'."""
import json

from .test_client_staff_states import node


def run_order(client_modules, rows, context):
    return node(
        client_modules,
        'published_versions.js',
        f"m.orderPublishedVersions({json.dumps(rows)}, {json.dumps(context)})",
    )


def test_displayed_period_and_today_rank_ahead_of_future_test_rota(client_modules):
    # API returns descending sequence order: a newer future test rota sits at index 0.
    rows = [
        {'id': 'future-test', 'name': 'Future test rota', 'sequence': 5, 'starts_on': '2027-03-01', 'ends_on': '2027-04-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
        {'id': 'oct-v2', 'name': 'October amendment', 'sequence': 4, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'effective_until': None, 'current': True, 'supersedes_id': 'oct-v1'},
        {'id': 'dec-v1', 'name': 'December rota', 'sequence': 3, 'starts_on': '2026-12-01', 'ends_on': '2027-01-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
        {'id': 'nov-v1', 'name': 'November rota', 'sequence': 2, 'starts_on': '2026-11-01', 'ends_on': '2026-12-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
        {'id': 'oct-v1', 'name': 'October rota', 'sequence': 1, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'effective_until': None, 'current': False, 'supersedes_id': None},
    ]

    # Displayed period in October wins first (with its superseded version grouped right underneath),
    # followed by today's rota in December, then upcoming future test rota, then older past rota.
    by_displayed = run_order(
        client_modules,
        rows,
        {
            'today': '2026-12-06',
            'displayedDays': ['2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08', '2026-10-09', '2026-10-10'],
            'displayedDay': '2026-10-05',
        },
    )
    assert [item['publication']['id'] for item in by_displayed] == ['oct-v2', 'oct-v1', 'dec-v1', 'future-test', 'nov-v1']

    # Every current version qualifies Current to its rota (never bare 'Current').
    assert [item['badgeLabel'] for item in by_displayed] == [
        'Current for this rota',
        'Superseded',
        'Current for this rota',
        'Current for this rota',
        'Current for this rota',
    ]
    assert [item['badgeTone'] for item in by_displayed] == ['ok', 'neutral', 'ok', 'ok', 'ok']
    assert [item['contextLabel'] for item in by_displayed] == ['In view', '', 'Covers today', '', '']
    assert by_displayed[0]['groupId'] == by_displayed[1]['groupId']
    assert by_displayed[0]['isGroupStart'] is True and by_displayed[1]['isGroupStart'] is False
    assert by_displayed[2]['isGroupStart'] is True and by_displayed[2]['groupIndex'] == 1

    # When the displayed period has no published rota, department today ranks ahead of the future test rota.
    by_today = run_order(
        client_modules,
        rows,
        {'today': '2026-12-06', 'displayedDays': ['2026-07-06'], 'displayedDay': '2026-07-06'},
    )
    assert [item['publication']['id'] for item in by_today] == ['dec-v1', 'future-test', 'nov-v1', 'oct-v2', 'oct-v1']
    assert by_today[0]['contextLabel'] == 'Covers today'
    assert by_today[0]['match'] == 'today'


def test_secondary_ordering_picks_closest_upcoming_then_most_recent_past(client_modules):
    rows = [
        {'id': 'far-future', 'name': 'Far future rota', 'sequence': 6, 'starts_on': '2027-06-01', 'ends_on': '2027-07-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
        {'id': 'older-past', 'name': 'July rota', 'sequence': 5, 'starts_on': '2026-07-01', 'ends_on': '2026-08-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
        {'id': 'recent-v2', 'name': 'September rota', 'sequence': 4, 'starts_on': '2026-09-01', 'ends_on': '2026-10-01', 'effective_until': None, 'current': True, 'supersedes_id': 'recent-v1'},
        {'id': 'near-future', 'name': 'November rota', 'sequence': 2, 'starts_on': '2026-11-01', 'ends_on': '2026-12-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
        {'id': 'recent-v1', 'name': 'September rota', 'sequence': 1, 'starts_on': '2026-09-01', 'ends_on': '2026-10-01', 'effective_until': None, 'current': False, 'supersedes_id': None},
    ]
    ordered = run_order(client_modules, rows, {'today': '2026-10-15'})
    assert [item['publication']['id'] for item in ordered] == [
        'near-future',
        'far-future',
        'recent-v2',
        'recent-v1',
        'older-past',
    ]
    assert [item['match'] for item in ordered] == ['upcoming', 'upcoming', 'past', 'past', 'past']


def test_effective_until_period_formatting_active_superseded_and_immutability(client_modules):
    rows = [
        {'id': 'later', 'name': 'Late October rota', 'sequence': 3, 'starts_on': '2026-10-15', 'ends_on': '2026-11-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
        {'id': 'early', 'name': 'Early October rota', 'sequence': 2, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'effective_until': '2026-10-15', 'current': True, 'supersedes_id': 'early-v1'},
        {'id': 'early-v1', 'name': 'Early October rota', 'sequence': 1, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'effective_until': '2026-10-15', 'current': False, 'supersedes_id': None},
    ]
    out = node(
        client_modules,
        'published_versions.js',
        f"(() => {{"
        f"const input = {json.dumps(rows)};"
        f"const snapshot = JSON.stringify(input);"
        f"const lateOrder = m.orderPublishedVersions(input, {{today: '2026-12-06', displayedDay: '2026-10-20'}});"
        f"const earlyOrder = m.orderPublishedVersions(input, {{today: '2026-12-06', displayedDay: '2026-10-10', activePublicationId: 'early-v1'}});"
        f"return {{"
        f"unchanged: JSON.stringify(input) === snapshot,"
        f"lateIds: lateOrder.map(x => x.publication.id),"
        f"earlyIds: earlyOrder.map(x => x.publication.id),"
        f"earlyContexts: earlyOrder.map(x => x.contextLabel),"
        f"periods: ["
        f"  m.publishedVersionPeriod({{starts_on: '2026-10-04', ends_on: '2026-10-05', effective_until: null}}, 'UTC'),"
        f"  m.publishedVersionPeriod({{starts_on: '2026-10-04', ends_on: '2026-10-14', effective_until: null}}, 'UTC'),"
        f"  m.publishedVersionPeriod({{starts_on: '2026-10-01', ends_on: '2026-11-01', effective_until: '2026-10-15'}}, 'UTC')"
        f"]"
        f"}};"
        f"}})()",
    )
    assert out['unchanged'] is True
    assert out['lateIds'] == ['later', 'early', 'early-v1']
    assert out['earlyIds'] == ['early', 'early-v1', 'later']
    assert out['earlyContexts'] == ['In view', 'Viewing now', '']
    assert out['periods'] == [
        '4 Oct 2026',
        '4 Oct 2026 – 13 Oct 2026',
        '1 Oct 2026 – 14 Oct 2026',
    ]


def test_an_archived_rota_stays_in_the_list_and_is_labelled_not_called_current(client_modules):
    rows = [
        {'id': 'kept', 'name': 'October rota', 'sequence': 2, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'effective_until': None, 'current': True, 'archived': True, 'supersedes_id': 'first'},
        {'id': 'first', 'name': 'October rota', 'sequence': 1, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'effective_until': None, 'current': False, 'archived': False, 'supersedes_id': None},
    ]
    context = {'today': '2026-10-05', 'displayedDays': ['2026-10-05'], 'displayedDay': '2026-10-05'}
    ordered = run_order(client_modules, rows, context)
    assert [(i['publication']['id'], i['badgeLabel'], i['badgeTone'], i['contextLabel'], i['currentForRota']) for i in ordered] == [
        ('kept', 'Archived', 'neutral', '', False), ('first', 'Superseded', 'neutral', '', False)]
    # Not current, it can be the version on screen, as any earlier one.
    assert run_order(client_modules, rows, {**context, 'activePublicationId': 'kept'})[0]['contextLabel'] == 'Viewing now'

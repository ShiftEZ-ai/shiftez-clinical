"""Overfilled schedule counts across Week, group totals, Coverage and Counts grids:
an overfilled session (7 people on a session needing 2) displays 7/2 with distinct overfill cues and a clamped bar,
while a mixed day (7/2 plus an empty 0/2 session) shows 7/4 and preserves short-staffing detection and styling."""
import re

import pytest
from playwright.sync_api import expect

from .legend_guard import assert_legend_matches
from .test_browser import browser, live_server, sign_in, pick_view  # noqa: F401
from .test_browser_schedule import at, checked, show, settled

pytestmark = pytest.mark.browser
VIEW = '#schedule-view'


def overfill_fixture(h):
    """Creates 7 eligible staff and a duty type requiring 2 people, then seeds a checked draft with:
    - Sun 4 Oct: 1 overfilled session (7/2) in service 0
    - Mon 5 Oct: mixed day — 1 overfilled session (7/2) in service 0 + 1 empty session (0/2) in service 1 => 7/4 short
    - Tue 6 Oct: 1 exact session (2/2) in service 0
    Also saves Counts-by-duty and Counts-by-person views to verify schedule_grid.ts."""
    services = h.seed['services'][:2]
    people = list(h.seed['people'][:3])
    for i in range(4):
        pid = h.configure('people', {'display_name': f'Overfill Staff {i + 1}'})['record']['id']
        h.command('coordinator', 'membership.create', {
            'person_id': pid, 'category_id': h.seed['category'], 'starts_on': '2020-01-01',
        })
        for sid in services:
            h.command('credentialer', 'eligibility.create', {
                'person_id': pid, 'service_id': sid, 'starts_on': '2026-01-01', 'ends_on': None,
            })
        people.append(pid)
    assert len(people) == 7

    needs_two = h.configure('assignment_types', {
        'name': 'Overfill Clinic',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2}]},
    })['record']['id']

    w = h.workspace('Overfill counts rota', '2026-10-04', '2026-10-11')
    # Sun 4 Oct: 7 assigned for 2 needed -> 7/2 overfilled.
    w = h.shift(w, *at(4), people=people, service=0, typ=needs_two)['workspace']
    # Mon 5 Oct: 7/2 in service 0 + 0/2 in service 1 -> 7/4 AND still short!
    w = h.shift(w, *at(5), people=people, service=0, typ=needs_two)['workspace']
    w = h.shift(w, *at(5, '13', '17'), people=[], service=1, typ=needs_two)['workspace']
    # Tue 6 Oct: exact 2/2 in service 0.
    w = h.shift(w, *at(6), people=people[:2], service=0, typ=needs_two)['workspace']

    for name, planner in (
        ('Overfill counts by duty', {'rows': 'type', 'cells': 'counts', 'group_by': 'none'}),
        ('Overfill counts by person', {'rows': 'person', 'cells': 'counts', 'group_by': 'none'}),
    ):
        h.command('coordinator', 'table_view.create', {
            'table_key': 'planner', 'name': name,
            'definition': {'planner': {'mode': 'timeline', 'range': 'week', **planner}},
        })
    return checked(h, w)


def test_overfilled_session_shows_real_count_and_preserves_short_on_mixed_day(browser, live_server, h):
    draft = overfill_fixture(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        # 1. Week view: day headers, progress bars, group totals and legend.
        show(page, f"schedule/week/2026-10-04?edit={draft['id']}")
        grid = page.locator(f'{VIEW} .wk-grid')
        expect(grid).to_be_visible()

        sun = grid.get_by_role('columnheader', name=re.compile(r'^4 Oct 2026'))
        mon = grid.get_by_role('columnheader', name=re.compile(r'^5 Oct 2026'))
        tue = grid.get_by_role('columnheader', name=re.compile(r'^6 Oct 2026'))

        # Sun 4 Oct: 7/2 overfilled, clamped 100% bar, explicit screen-reader wording.
        expect(sun.locator('.wk-cov')).to_have_text('7/2')
        expect(sun).to_have_class(re.compile(r'\bover\b'))
        expect(sun).not_to_have_class(re.compile(r'\bshort\b'))
        expect(sun).to_have_attribute('aria-label', re.compile(r'7 of 2 places filled · overfilled'))
        expect(sun.locator('.wk-bar')).to_have_class(re.compile(r'\bover\b'))
        assert sun.locator('.wk-bar > span').evaluate('n => n.style.width') == '100%'

        # Mon 5 Oct: 7/4 mixed day (7/2 + 0/2) stays short (never masked as overfilled or ok), 50% bar.
        expect(mon.locator('.wk-cov')).to_have_text('7/4')
        expect(mon).to_have_class(re.compile(r'\bshort\b'))
        expect(mon).not_to_have_class(re.compile(r'\bover\b'))
        expect(mon).to_have_attribute('aria-label', re.compile(r'7 of 4 places filled · 2 open places'))
        expect(mon.locator('.wk-bar')).to_have_class(re.compile(r'\bshort\b'))
        assert mon.locator('.wk-bar > span').evaluate('n => n.style.width') == '50%'

        # Tue 6 Oct: exact 2/2, neither short nor over.
        expect(tue.locator('.wk-cov')).to_have_text('2/2')
        expect(tue).not_to_have_class(re.compile(r'\b(short|over)\b'))
        assert tue.locator('.wk-bar > span').evaluate('n => n.style.width') == '100%'

        # Group totals show real uncapped counts and distinct words ('over', 'short', 'filled').
        expect(grid.locator('.wk-sum .over').filter(has_text='7/2 over')).to_have_count(2)
        expect(grid.locator('.wk-sum .short').filter(has_text='0/2 short')).to_have_count(1)
        expect(grid.locator('.wk-sum .ok').filter(has_text='2/2 filled')).to_have_count(1)
        assert_legend_matches(page, VIEW)

        # 2. Coverage view: overfilled cells show 7/2 with .over + legend entry; mixed-day total stays .short.
        show(page, f"schedule/coverage/2026-10-04?edit={draft['id']}")
        expect(page.locator(f'{VIEW} .coverage-table')).to_be_visible()
        expect(page.locator(f'{VIEW} .cov-cell.over')).to_have_count(2)
        expect(page.locator(f'{VIEW} .cov-cell.over').first).to_have_text('7/2')
        expect(page.locator(f'{VIEW} .cov-cell.over').nth(1)).to_have_text('7/2')
        # Mon 5 Oct merges both 08:00 and 13:00 rows into separate rows; the mixed-day cell is 7/4 short in All duties.
        mixed_total = page.locator(f'{VIEW} tr.cov-sum td.cov-total').nth(1)
        expect(mixed_total.locator('span.short')).to_have_text('7/4')
        assert_legend_matches(page, VIEW, expect_marks=['over', 'full', 'short', 'none'])

        # 3. Schedule grid Counts (by duty and by person): uncapped counts, short preserved on mixed day, legend valid.
        show(page, f"schedule/week/2026-10-04?edit={draft['id']}")
        pick_view(page, 'Overfill counts by duty')
        settled(page)
        expect(page.locator(f'{VIEW} .ct-grid .sg-count.over').filter(has_text='7/2')).to_have_count(1)
        expect(page.locator(f'{VIEW} .ct-grid .sg-count.short').filter(has_text='7/4')).to_have_count(1)
        expect(page.locator(f'{VIEW} .ct-grid .pg-hours.short').filter(has_text='16/8')).to_have_count(1)
        assert_legend_matches(page, VIEW, expect_marks=['fill'])

        pick_view(page, 'Overfill counts by person')
        settled(page)
        cover_row = page.locator(f'{VIEW} .ct-grid .tl-cover')
        expect(cover_row.locator('.sg-count.over').filter(has_text='7/2')).to_have_count(1)
        expect(cover_row.locator('.sg-count.short').filter(has_text='7/4')).to_have_count(1)
        assert_legend_matches(page, VIEW, expect_marks=['duties', 'short', 'over'])

        assert not errors, errors
    finally:
        context.close()

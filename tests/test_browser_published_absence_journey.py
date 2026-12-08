"""Issued-duty fixtures and a bounded fairness drill; collection is preparation only.

Home/Schedule absence controls must be wired against the final frontend commit before
their journeys are added. No invented warning selectors or simulated safety responses.
"""
import re

import pytest
from playwright.sync_api import expect

from .browser_acceptance_support import shot
from .test_browser import browser, live_server, sign_in, navigate, expect_loaded  # noqa: F401
from .test_browser import draft_chip, fix_pill
from .test_browser_fairness_dashboard import october, section
from .test_published_operational import absence, attention, frozen, two_person_duty_amendment

pytestmark = pytest.mark.browser


def assert_amendment_session(page, action, amendment, h, names):
    assert action['amendment_shift_state'] == 'matched'
    assert action['amendment_shift_id'] != action['shift_id']
    expect(page).to_have_url(re.compile('edit=' + amendment['id']))
    expect(page).to_have_url(re.compile('shift=' + action['amendment_shift_id']))
    expect(page).to_have_url(re.compile('panel=session'))
    expect_loaded(page, 'schedule')
    expect(page.get_by_role('button', name='Switch draft · ' + amendment['name'], exact=True)).to_be_visible()
    panel = page.locator('.wk-panel')
    expect(panel).to_be_visible()
    shift = next(s for s in h.detail(amendment)['shifts'] if s['id'] == action['amendment_shift_id'])
    people = panel.locator('.wk-session .wk-person')
    expect(people).to_have_count(len(shift['participants']))
    for person in shift['participants']:
        expect(people.get_by_text(names[person['person_id']], exact=True)).to_be_visible()
    expect(panel.get_by_role('button', name=re.compile('^Close the other session'))).to_have_count(0)
    expect(page.locator('.toast').filter(has_text=re.compile('^This session (was removed|moved to)'))).to_have_count(0)


@pytest.fixture
def published_absence_case(h, request):
    """Two issued people, then approved own absence and private other-person absence.

    Indirect parameter: leave or pattern. The ordinary distinct-person approval and
    publication helpers own setup; the issued records are captured before either absence.
    """
    kind = getattr(request, 'param', 'leave')
    assert kind in ('leave', 'pattern')
    own, other = h.seed['people'][:2]
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    created = h.shift(h.workspace('Fictional issued absence journey'), start, end, people=[own])
    own_shift = created['shift_id']
    created = h.shift(created['workspace'], start, end, people=[other], location=1)
    w = created['workspace']
    pub = h.publish(w)['publication_id']
    issued = frozen(h, pub)
    assert attention(h) == []
    absence(h, kind)
    h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'actual_absence',
        'start': '2026-10-06T09:00:00+02:00', 'end': '2026-10-06T10:00:00+02:00',
        'private_reason': 'PRIVATE_OTHER_ISSUED_ABSENCE'})
    team, = attention(h)
    # Cover is the coordinator's work (maintenance, SW3-C-01): staff Home has no row; they read their own warning on Schedule.
    assert team['count'] == 2 and attention(h, 'staff') == []
    assert team['action']['publication_id'] == pub
    assert frozen(h, pub) == issued
    names = {p['id']: p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people']}
    return {'workspace': w, 'publication_id': pub, 'shift_id': own_shift,
            'other_shift_id': created['shift_id'], 'person_id': own, 'other_person_id': other,
            'names': names, 'issued': issued, 'team_attention': team}


@pytest.mark.parametrize('published_absence_case,width,scheme', [
    pytest.param('leave', 1440, 'light', id='leave-1440-light'),
    pytest.param('pattern', 390, 'dark', id='pattern-390-dark'),
], indirect=['published_absence_case'])
def test_issued_absence_fairness_heading_uses_planned_metric_not_session_rows(
        browser, live_server, h, published_absence_case, width, scheme):
    case = published_absence_case
    name = case['names'][case['person_id']]
    context, page = sign_in(browser, live_server, 'coordinator',
                            viewport={'width': width, 'height': 1000}, color_scheme=scheme)
    try:
        navigate(page, 'insights/fairness')
        october(page)
        page.get_by_label('Measure', exact=True).select_option('hours')
        with page.expect_response(lambda r: '/api/fairness/sessions?' in r.url) as response:
            section(page, 'distribution').get_by_role('button',
                name=re.compile('^' + re.escape(name) + r': 4 h\b')).click()
        assert response.value.ok, response.value.text()
        result = response.value.json()
        assert result['metric_value'] == 4 and result['total'] == 1
        assert result['basis'] == 'published_plan' and result['unit'] == 'h'
        assert result['publications'][0]['publication_id'] == case['publication_id']
        drill = page.get_by_role('region', name='Hours · ' + name, exact=True)
        # The shared panel header owns the aggregate. Its table/subtotals alone cannot prove this.
        expect(drill.locator('.side-head-text > small')).to_contain_text(re.compile(r'^4 h\b'))
        expect(drill.locator('tbody tr')).to_have_count(1)
        shot(page, f'issued-absence-fairness-{width}-{scheme}', full_page=False)
        assert frozen(h, case['publication_id']) == case['issued']
    finally:
        context.close()


@pytest.mark.parametrize('published_absence_case,role,scheme', [
    pytest.param('leave', 'coordinator', 'light', id='leave-coordinator-1440-light'),
    pytest.param('pattern', 'admin', 'dark', id='pattern-admin-1440-dark'),
], indirect=['published_absence_case'])
def test_published_unavailability_home_schedule_amendment_preserves_issued_approval(
        browser, live_server, h, published_absence_case, role, scheme):
    case = published_absence_case
    context, page = sign_in(browser, live_server, role, color_scheme=scheme)
    try:
        navigate(page, 'home')
        row = page.locator('[data-need=published_absence_conflicts]')
        expect(row).to_be_visible()
        expect(row).to_contain_text('2')
        expect(page.locator('.home-clear')).to_have_count(0)
        shot(page, f'published-team-home-1440-{scheme}', full_page=False)
        navigate(page, f"schedule/week/2026-10-06?source={case['publication_id']}")
        warning = fix_pill(page, 'err')
        expect(warning).to_contain_text('2')
        # maintenance line 10: a published rota's footer is its own published status on one line: its health group with the
        # absences as ONE named button, never a draft's check pill (no "Needs a check", "Check again", checking words).
        footer = page.locator('.app-footer')
        expect(footer.get_by_role('group', name='Rota health', exact=True)).to_have_count(1)
        expect(footer.get_by_role('button', name='Published duties overlap unavailability', exact=True)).to_have_count(1)
        expect(warning).to_have_text(re.compile(r'^\s*2\s+unavailable on duty\s*$'))
        expect(footer.locator('.page-status')).not_to_contain_text(
            re.compile(r"Needs a check|Check again|Check stopped|Check hasn't started|Checking|Waiting to check"))
        warning.click()
        pop = page.locator('.issue-pop')
        expect(pop).to_contain_text('Recorded unavailability')
        # B1/D10/D13 (FE-B): a planner replaces the person in the published session's own panel, not through a
        # whole-month amendment; nothing is changed until the replacement is chosen and sent.
        replace = pop.get_by_role('button', name='Replace…', exact=True)
        expect(replace).to_have_count(2)
        expect(pop.get_by_role('button', name='Change published rota…', exact=True)).to_have_count(0)
        shot(page, f'published-team-warning-1440-{scheme}', full_page=False)
        with page.expect_response(lambda r: r.url.endswith('/api/commands')
                                  and (r.request.post_data_json or {}).get('kind') == 'publication.changes.prepare') as prepared_reply:
            replace.first.click()
        assert prepared_reply.value.ok, prepared_reply.value.text()
        expect(page.locator('.dock-panel').get_by_role('heading', name=re.compile('^Replace '))).to_be_visible()
        # Opening Replace prepares the publication's one change list (D12), a draft amendment of it: from now on every
        # entry point continues that amendment. The issued publication is untouched.
        assert frozen(h, case['publication_id']) == case['issued']
        prepared, = attention(h)
        amendment = h.get(role, '/api/workspaces/' + prepared['action']['amendment_workspace_id'])['workspace']
        assert amendment['base_publication_id'] == case['publication_id']
        assert frozen(h, case['publication_id']) == case['issued']
        team, = attention(h)
        assert team['count'] == 2 and team['action']['amendment_workspace_id'] == amendment['id']
        assert team['action']['amendment_shift_state'] == 'matched'
        assert team['action']['amendment_shift_id'] in {s['id'] for s in h.detail(amendment)['shifts']}
        assert not [i for i in h.get(role, '/api/home')['attention'] if i['key'] == 'leave_conflicts']
        navigate(page, 'home')
        row.get_by_role('button', name='Open amendment', exact=True).click()
        assert_amendment_session(page, team['action'], amendment, h, case['names'])
        shot(page, f'published-amendment-home-target-1440-{scheme}', full_page=False)
        # The published warning uses the same canonical destination as Home, for its own selected duty.
        publication = h.get(role, '/api/publications/' + case['publication_id'])
        target = publication['operational']['warnings'][0]['action']
        navigate(page, f"schedule/week/2026-10-06?source={case['publication_id']}")
        fix_pill(page, 'err').click()
        page.locator('.issue-pop').get_by_role('button', name='Open amendment', exact=True).first.click()
        assert_amendment_session(page, target, amendment, h, case['names'])
        shot(page, f'published-amendment-warning-target-1440-{scheme}', full_page=False)
        page.reload()
        assert_amendment_session(page, target, amendment, h, case['names'])
        shot(page, f'published-amendment-reloaded-1440-{scheme}', full_page=False)
        # Paging changes the explicit target; closing removes it so a reload respects the close.
        next_session = page.locator('.wk-panel').get_by_role('button', name='Next session', exact=True)
        direction = next_session if next_session.is_enabled() else page.locator('.wk-panel').get_by_role(
            'button', name='Previous session', exact=True)
        other = next(s['id'] for s in h.detail(amendment)['shifts'] if s['id'] != target['amendment_shift_id'])
        direction.click()
        assert_amendment_session(page, {**target, 'amendment_shift_id': other}, amendment, h, case['names'])
        page.locator('.wk-panel').get_by_role('button', name='Close panel', exact=True).click()
        expect(page.locator('.wk-panel')).to_have_count(0)
        expect(page).not_to_have_url(re.compile(r'[?&](shift|panel)='))
        page.reload()
        expect_loaded(page, 'schedule')
        expect(page.locator('.wk-panel')).to_have_count(0)
        assert frozen(h, case['publication_id']) == case['issued']
        publication = h.get(role, '/api/publications/' + case['publication_id'])
        assert publication['original_validation']['valid']
        assert publication['operational']['conflicting_assignments'] == 2
    finally:
        context.close()


@pytest.mark.parametrize('published_absence_case,scheme', [
    pytest.param('leave', 'light', id='leave-390-light'),
    pytest.param('pattern', 'dark', id='pattern-390-dark'),
], indirect=['published_absence_case'])
def test_staff_own_published_warning_is_private_readonly_on_phone(
        browser, live_server, h, published_absence_case, scheme):
    import json
    case = published_absence_case
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 390, 'height': 844}, color_scheme=scheme)
    try:
        navigate(page, 'home')
        # SW3-C-01: nothing here is for the doctor to do (cover is the coordinator's): not in Needs you.
        expect(page.locator('.home-needs .home-clear')).to_be_visible()
        expect(page.locator('[data-need=published_absence_conflicts]')).to_have_count(0)
        shot(page, f'published-own-home-390-{scheme}', full_page=False)
        navigate(page, 'schedule/week/2026-10-06')
        # Their own duty is information on the Schedule, not an error to fix.
        warning = page.locator('.app-footer .health-pill.info')
        expect(warning).to_contain_text('1')
        warning.click()
        pop = page.locator('.issue-pop')
        expect(pop).to_contain_text('Recorded unavailability')
        expect(pop.get_by_role('button', name=re.compile('Assign|Change|Edit|amend', re.I))).to_have_count(0)
        expect(page.locator('body')).not_to_contain_text(case['names'][case['other_person_id']])
        expect(page.locator('body')).not_to_contain_text('PRIVATE_OTHER_ISSUED_ABSENCE')
        for path in ['/api/home', '/api/publications/' + case['publication_id'], '/api/schedule/sessions?start=2026-10-04&end=2026-10-11']:
            body = json.dumps(h.get('staff', path))
            assert 'PRIVATE_OTHER_ISSUED_ABSENCE' not in body
            assert case['other_person_id'] not in body
        shot(page, f'published-own-schedule-warning-390-{scheme}', full_page=False)
        assert frozen(h, case['publication_id']) == case['issued']
    finally:
        context.close()


def test_amendment_names_approved_leave_and_open_cover_on_the_unchanged_duty(browser, live_server, h):
    _, amendment = two_person_duty_amendment(h)
    [duty] = h.detail(amendment)['shifts']
    person = h.seed['people'][0]
    absence(h, 'leave', start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00')
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={amendment['id']}")
        expect_loaded(page, 'schedule')
        expect(page.get_by_role('columnheader', name=re.compile(r'1 of 2 places filled'))).to_be_visible()
        page.locator(f"{draft_chip(person)}[data-shift='{duty['id']}']").hover()
        card = page.get_by_role('tooltip')
        expect(card).to_contain_text('1 broken rule')
        expect(card).not_to_contain_text('Rules: all pass')
    finally:
        context.close()


def test_amendment_open_cover_and_person_card_fit_in_the_phone_week(browser, live_server, h):
    _, amendment = two_person_duty_amendment(h)
    [duty] = h.detail(amendment)['shifts']
    person = h.seed['people'][0]
    absence(h, 'leave', start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00')
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 390, 'height': 844})
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={amendment['id']}")
        expect_loaded(page, 'schedule')
        page.get_by_role('radiogroup', name='Calendar layout').get_by_role('radio', name='Grid').click()
        expect(page.get_by_role('columnheader', name=re.compile(r'1 of 2 places filled'))).to_be_in_viewport()
        page.locator(f"{draft_chip(person)}[data-shift='{duty['id']}']").hover()
        card = page.get_by_role('tooltip').filter(has_text='1 broken rule')
        expect(card).to_be_in_viewport()
        expect(card).not_to_contain_text('Rules: all pass')
    finally:
        context.close()


@pytest.mark.parametrize('viewport,scheme', [
    pytest.param({'width': 1440, 'height': 900}, 'light', id='desktop-light'),
    pytest.param({'width': 390, 'height': 844}, 'dark', id='phone-dark'),
])
def test_staff_published_duty_panel_keeps_leave_warning_without_false_check_pass(
        browser, live_server, h, published_absence_case, viewport, scheme):
    """Issue 2823: staff coverage withholds planner findings, so opening an affected published duty
    keeps the leave warning and never claims the duty passes every check."""
    case = published_absence_case
    own_name = case['names'][case['person_id']]
    other_name = case['names'][case['other_person_id']]
    staff_live = h.get('staff', '/api/publications/' + case['publication_id'] + '/coverage')['evaluation']
    team_live = h.get('coordinator', '/api/publications/' + case['publication_id'] + '/coverage')['evaluation']
    assert staff_live['findings'] == []
    assert any(f['shift_id'] == case['shift_id'] and f['severity'] == 'error' for f in team_live['findings'])
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport, color_scheme=scheme)
    try:
        navigate(page, 'schedule/week/2026-10-06')
        grid = page.locator('#schedule-view[data-live-checked]')
        expect(grid).to_be_attached()
        if viewport['width'] >= 1024:
            duty = grid.locator(f'button.pchip[data-assignment][data-shift="{case["shift_id"]}"]').first
            expect(duty).to_be_visible()
            duty.hover()
            card = page.get_by_role('tooltip')
            expect(card).to_be_visible()
            expect(card).to_contain_text(own_name)
            expect(card).not_to_contain_text('Rules: all pass')
            expect(card).not_to_contain_text('Rules: not checked yet')
            duty.click()
        else:
            duty = grid.locator(f'button.ag-item[data-session="{case["shift_id"]}"]').first
            expect(duty).to_be_visible()
            duty.click()
        panel = page.locator('.dock-panel')
        expect(panel).to_be_visible()
        expect(panel.locator('.clash-note')).to_be_visible()
        expect(panel.locator('.clash-note')).to_contain_text('Someone on this session is away.')
        expect(panel.locator('.clash-note')).to_contain_text(own_name)
        expect(panel).not_to_contain_text('Passes every check')
        expect(panel).not_to_contain_text('Not checked yet')
        expect(panel.get_by_role('heading', name='Checks', exact=True)).to_have_count(0)
        expect(panel).not_to_contain_text(other_name)
        expect(panel).not_to_contain_text('PRIVATE_OTHER_ISSUED_ABSENCE')
    finally:
        context.close()
    if viewport['width'] >= 1024:
        # Coordinator checks stay intact on the same affected published duty.
        context, page = sign_in(browser, live_server, 'coordinator', viewport=viewport, color_scheme=scheme)
        try:
            navigate(page, 'schedule/week/2026-10-06?edit=none')
            grid = page.locator('#schedule-view[data-live-checked]')
            expect(grid).to_be_attached()
            grid.locator(f'button.pchip[data-assignment][data-shift="{case["shift_id"]}"]').first.click()
            panel = page.locator('.dock-panel')
            expect(panel).to_be_visible()
            expect(panel.locator('.clash-note')).to_contain_text('Someone on this session is away.')
            expect(panel.get_by_role('heading', name='Checks', exact=True)).to_be_visible()
            expect(panel.locator('.iss-row.error').first).to_be_visible()
            expect(panel).not_to_contain_text('Passes every check')
        finally:
            context.close()


def test_partial_leave_names_absence_and_broken_rule_in_draft_and_published_week(browser, live_server, h):
    leave_start, duty_end = '2026-10-04T12:00:00+02:00', '2026-10-04T16:00:00+02:00'
    pub, amendment = two_person_duty_amendment(h, end=duty_end)
    [draft_duty] = h.detail(amendment)['shifts']
    [issued_duty] = h.get('coordinator', f'/api/publications/{pub}')['snapshot']['shifts']
    absence(h, 'leave', start=leave_start, end=duty_end)

    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900},
                            color_scheme='light')
    try:
        person = h.seed['people'][0]
        for edit, duty in ((amendment['id'], draft_duty), ('none', issued_duty)):
            navigate(page, f'schedule/week/2026-10-04?edit={edit}')
            chip = page.locator(f"{draft_chip(person)}[data-shift='{duty['id']}']")
            expect(chip).to_be_visible()
            expect(chip).to_have_accessible_name(re.compile(r', absent, breaks a rule:'))
    finally:
        context.close()


def test_home_replace_opens_duty_day_and_assignment_across_month_end_without_amendment(browser, live_server, h):
    """Issue #2753: Replace from Home on a duty crossing midnight/month-end with leave starting in the next month
    opens the duty's own local day and preselects that assignment for replacement, with or without an amendment."""
    from zoneinfo import ZoneInfo
    from packages.domain.time import aware

    own = h.seed['people'][0]
    w = h.workspace('October month-end duty', '2026-10-25', '2026-11-08')
    created = h.shift(w, '2026-10-31T22:00:00+03:00', '2026-11-01T06:00:00+03:00', people=[own])
    pub = h.publish(created['workspace'])['publication_id']
    absence(h, 'leave', start='2026-11-01T00:00:00+03:00', end='2026-11-02T00:00:00+03:00')

    team, = attention(h, 'admin')
    assert team['count'] == 1
    assert aware(team['sample'][0]['start']).astimezone(ZoneInfo('Asia/Riyadh')).date().isoformat() == '2026-11-01'
    assert team['action']['date'] == '2026-10-31'
    assert team['action']['publication_id'] == pub
    assert team['action']['amendment_workspace_id'] is None
    assert team['sample'][0]['assignment_id']

    names = {p['id']: p['display_name'] for p in h.get('admin', '/api/catalogues')['people']}
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 1000}, color_scheme='light')
    try:
        navigate(page, 'home')
        row = page.locator('[data-need=published_absence_conflicts]')
        expect(row).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith('/api/commands')
                                  and (r.request.post_data_json or {}).get('kind') == 'publication.changes.prepare') as prepared:
            row.get_by_role('button', name='Replace', exact=True).click()
        assert prepared.value.ok, prepared.value.text()
        expect_loaded(page, 'schedule')
        expect(page).to_have_url(re.compile(r'#schedule/week/2026-10-31\?'))
        expect(page.get_by_role('grid', name=re.compile(r'Sun 25 Oct to Sat 31 Oct'))).to_be_visible()
        expect(page.get_by_role('columnheader', name=re.compile(r'^31 Oct 2026'))).to_be_visible()
        expect(page.locator('.dock-panel').get_by_role('heading', name=f"Replace {names[own]}", exact=True)).to_be_visible()
        expect(page.locator('.dock-panel .wk-cands')).to_contain_text('Can take over')
        expect(page.locator('.toast').filter(has_text=re.compile(r'not shown|not on this week'))).to_have_count(0)

        # Once the amendment exists, Home continues to open the duty's own local day (2026-10-31).
        updated, = attention(h, 'admin')
        amendment = h.get('admin', '/api/workspaces/' + updated['action']['amendment_workspace_id'])['workspace']
        navigate(page, 'home')
        row.get_by_role('button', name='Open amendment', exact=True).click()
        expect(page).to_have_url(re.compile(r'#schedule/week/2026-10-31\?'))
        assert_amendment_session(page, updated['action'], amendment, h, names)
    finally:
        context.close()


def _live_command(page, kind, payload, target=None, revision=None):
    import uuid
    reply = page.evaluate("""async ([kind, payload, key, target, revision]) => {
        const csrf = document.cookie.split('; ').find(c => c.startsWith('rota_csrf=')).split('=')[1];
        const r = await fetch('/api/commands', {method: 'POST', headers: {'Content-Type': 'application/json',
            'X-CSRF-Token': csrf, 'Idempotency-Key': key},
            body: JSON.stringify({kind, payload, target_id: target, expected_revision: revision})});
        return {status: r.status, body: await r.json()};}""", [kind, payload, str(uuid.uuid4()), target, revision])
    assert reply['status'] == 200, reply
    return reply['body']


def _wait_availability_pulse(page, since):
    page.wait_for_function("""([since]) => window.livePulses.slice(since)
        .some(p => (p.changes || []).some(c => c.scope === 'availability'))""", arg=[since], timeout=15000)
    page.clock.run_for(1000)


def test_open_staff_duty_panel_updates_live_on_newly_recorded_leave(browser, live_server, h):
    """Two-session live regression: when a coordinator records new Annual leave covering a published duty,
    an employee's already-open duty panel updates live without a reload (on phone 390px light and desktop
    1440px light) while keeping focus/scroll and strict leave privacy."""
    from .test_browser_live_scopes import RECORD_PULSES

    own, other = h.seed['people'][:2]
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    created = h.shift(h.workspace('Live duty panel leave'), start, end, people=[own])
    shift_id = created['shift_id']
    created = h.shift(created['workspace'], start, end, people=[other], location=1)
    h.publish(created['workspace'])
    names = {p['id']: p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people']}
    own_name, other_name = names[own], names[other]
    leave_types = h.get('coordinator', '/api/leave-types')['leave_types']
    annual = next(t for t in leave_types if t.get('short_code') == 'ANNUAL')
    sick = next(t for t in leave_types if t.get('short_code') == 'SICK')

    coord_ctx, coord = sign_in(browser, live_server, 'coordinator')
    staff_ctx, staff = sign_in(browser, live_server, 'staff', viewport={'width': 390, 'height': 844}, color_scheme='light')
    approver_ctx, approver = sign_in(browser, live_server, 'approver', viewport={'width': 1440, 'height': 900}, color_scheme='light')
    try:
        for ctx, pg in ((staff_ctx, staff), (approver_ctx, approver)):
            ctx.add_init_script(RECORD_PULSES)
            pg.reload()
            expect(pg.locator('#main[data-loaded-view]')).to_have_count(1, timeout=15000)

        navigate(staff, 'schedule/week/2026-10-06')
        expect(staff.locator('#schedule-view[data-live-checked]')).to_be_attached(timeout=15000)
        staff.wait_for_function('() => window.livePulses.length > 0', timeout=15000)
        staff_duty = staff.locator(f'button.ag-item[data-session="{shift_id}"]').first
        expect(staff_duty).to_be_visible()
        expect(staff_duty).not_to_contain_text('Your duty overlaps unavailability')
        staff_duty.click()
        staff_panel = staff.locator('.dock-panel')
        expect(staff_panel).to_be_visible()
        expect(staff_panel.locator('.clash-note')).to_have_count(0)
        expect(staff_panel).not_to_contain_text('Passes every check')

        navigate(approver, 'schedule/week/2026-10-06?edit=none')
        expect(approver.locator('#schedule-view[data-live-checked]')).to_be_attached(timeout=15000)
        approver.wait_for_function('() => window.livePulses.length > 0', timeout=15000)
        approver.locator(f'button.pchip[data-assignment][data-shift="{shift_id}"]').first.click()
        approver_panel = approver.locator('.dock-panel')
        expect(approver_panel).to_be_visible()
        expect(approver_panel.locator('.clash-note')).to_have_count(0)
        expect(approver_panel).to_contain_text('Passes every check')

        # Privacy: recording leave for a colleague on the same duty must not leak into staff's open panel.
        staff_since = staff.evaluate('window.livePulses.length')
        _live_command(coord, 'availability.record', {
            'person_id': other, 'kind': 'recorded_leave', 'leave_type_id': annual['id'],
            'start': '2026-10-06T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00',
            'private_reason': 'PRIVATE_OTHER_LIVE_LEAVE'})
        _wait_availability_pulse(staff, staff_since)
        expect(staff_panel).to_be_visible()
        expect(staff_panel.locator('.clash-note')).to_have_count(0)
        expect(staff_panel).not_to_contain_text('PRIVATE_OTHER_LIVE_LEAVE')
        expect(staff_panel).not_to_contain_text(other_name)
        expect(staff_panel).not_to_contain_text(annual['name'])
        expect(staff.locator(f'button.ag-item[data-session="{shift_id}"]').first).not_to_contain_text('Your duty overlaps unavailability')

        # First newly recorded Annual leave covering the employee's own duty: both open panels update live.
        staff_since = staff.evaluate('window.livePulses.length')
        approver_since = approver.evaluate('window.livePulses.length')
        recorded = _live_command(coord, 'availability.record', {
            'person_id': own, 'kind': 'recorded_leave', 'leave_type_id': annual['id'],
            'start': '2026-10-06T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00',
            'private_reason': 'PRIVATE_OWN_LIVE_LEAVE'})['record']
        _wait_availability_pulse(staff, staff_since)
        _wait_availability_pulse(approver, approver_since)

        expect(staff_panel.locator('.clash-note')).to_be_visible(timeout=15000)
        expect(staff_panel.locator('.clash-note')).to_contain_text('Someone on this session is away.')
        expect(staff_panel.locator('.clash-note')).to_contain_text(own_name)
        expect(staff_panel.locator('.clash-note')).to_contain_text(annual['name'])
        expect(staff_panel).not_to_contain_text('PRIVATE_OWN_LIVE_LEAVE')
        expect(staff_panel).not_to_contain_text('PRIVATE_OTHER_LIVE_LEAVE')
        expect(staff_panel).not_to_contain_text('Passes every check')
        expect(staff.locator(f'button.ag-item[data-session="{shift_id}"]').first).to_contain_text(
            'Your duty overlaps unavailability', timeout=15000)
        assert staff.evaluate("() => !!document.querySelector('.dock-panel')?.contains(document.activeElement)")

        expect(approver_panel.locator('.clash-note')).to_be_visible(timeout=15000)
        expect(approver_panel.locator('.clash-note')).to_contain_text(own_name)
        expect(approver_panel.locator('.clash-note')).to_contain_text(annual['name'])
        expect(approver_panel).not_to_contain_text('Passes every check', timeout=15000)
        expect(approver_panel.locator('.iss-row.error').first).to_be_visible(timeout=15000)
        assert approver.evaluate("() => !!document.querySelector('.dock-panel')?.contains(document.activeElement)")

        # Subsequent kind change and retract also update the still-open duty panel live.
        staff_since = staff.evaluate('window.livePulses.length')
        approver_since = approver.evaluate('window.livePulses.length')
        updated = _live_command(coord, 'availability.update', {
            'kind': 'actual_absence', 'leave_type_id': sick['id'], 'reason': 'Change leave kind'},
            target=recorded['id'], revision=recorded['revision'])['record']
        _wait_availability_pulse(staff, staff_since)
        _wait_availability_pulse(approver, approver_since)
        expect(staff_panel.locator('.clash-note')).to_contain_text(sick['name'], timeout=15000)
        expect(approver_panel.locator('.clash-note')).to_contain_text(sick['name'], timeout=15000)

        staff_since = staff.evaluate('window.livePulses.length')
        approver_since = approver.evaluate('window.livePulses.length')
        _live_command(coord, 'availability.retract', {'reason': 'Retract leave'},
                      target=updated['id'], revision=updated['revision'])
        _wait_availability_pulse(staff, staff_since)
        _wait_availability_pulse(approver, approver_since)
        expect(staff_panel.locator('.clash-note')).to_have_count(0, timeout=15000)
        expect(staff.locator(f'button.ag-item[data-session="{shift_id}"]').first).not_to_contain_text(
            'Your duty overlaps unavailability', timeout=15000)
        expect(approver_panel.locator('.clash-note')).to_have_count(0, timeout=15000)
        expect(approver_panel).to_contain_text('Passes every check', timeout=15000)
    finally:
        staff_ctx.close()
        approver_ctx.close()
        coord_ctx.close()

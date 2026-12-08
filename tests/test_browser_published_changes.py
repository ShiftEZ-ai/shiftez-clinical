"""Changes to a published rota (mockups B1, B2; D5, D10–D12): the published session's person menu and session actions,
Replace (pick → review → send) with Urgent only when an urgent route is active, the change list with Undo and a Send
that waits for the Must fix, the armed Close the session (SX-16: one name), the phone sheet and Send while offline.

The maintenance endpoints are not in this branch yet: `FakeChanges` fulfils `GET /api/publications/{id}/pending-changes`,
the `publication.*` commands (incl. `publication.changes.prepare`, whose hidden copy is answered by fill-options) in
the final contract's shapes (build/contracts/maintenance). Drop the fulfilment when maintenance lands; everything else is the real
app and API."""
import os
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import FINDING_MESSAGES
from packages.domain.time import now as clock_now
from .governance_support import identity
from .test_browser import browser, live_server, route_fetch, sign_in  # noqa: F401
from .test_browser_schedule import show

pytestmark = pytest.mark.browser
SHOTS = os.getenv('PUBLISHED_CHANGES_SHOTS')  # a folder: B1/B2 states per size and theme, for review against the mockups
PHONE = {'width': 390, 'height': 844}
DESKTOP = {'width': 1440, 'height': 900}


def local_today():
    return clock_now().astimezone(ZoneInfo('Etc/GMT-2')).date()


def published(h):
    """A published rota from today for two weeks: tomorrow afternoon Alex and Jordan, in three days Taylor."""
    a, b, c = h.seed['people']
    day = local_today()
    at = lambda d, hour: f'{d.isoformat()}T{hour:02}:00:00+02:00'
    w = h.workspace('Published changes rota', day.isoformat(), (day + timedelta(days=14)).isoformat())
    for d, people in ((day + timedelta(days=1), [a, b]), (day + timedelta(days=3), [c])):
        w = h.shift(w, start=at(d, 13), end=at(d, 16), people=[{'person_id': p, 'start': at(d, 13), 'end': at(d, 16)} for p in people])['workspace']
    h.publish(w)
    return day + timedelta(days=1), day + timedelta(days=3)


class FakeChanges:
    """maintenance in the documented shapes: one hidden change list, its revision, the urgent route and the commands sent."""
    def __init__(self, h, urgent=False, closes=False, reach=None):
        self.h, self.changes, self.revision, self.sent, self.prepared, self.closes = h, [], 1, [], 0, closes
        self.error_count = 0
        self.reach = reach  # the counts the read gives a role that may send; None: omitted, as for any other role
        self.route = {'active': urgent, 'approver_count': 3}
        a, b, c = h.seed['people']
        ok = lambda pid, name, hours: {'person_id': pid, 'display_name': name, 'status': 'ok', 'findings': [], 'week_hours': hours,
                                       'rota_hours': hours * 4, 'rest_before_hours': 18, 'can_lead': False, 'fills': True, 'override_allowed': True}
        blocked = lambda pid, name, kind, code, message, allowed: {'person_id': pid, 'display_name': name, 'status': 'blocked', 'week_hours': 0,
            'rota_hours': 0, 'rest_before_hours': None, 'fills': True, 'override_allowed': allowed,
            'findings': [{'kind': kind, 'code': code, 'severity': 'error', 'message': message}]}
        self.candidates = [ok(c, 'Staff 03(test)', 6), ok('p-sk', 'Keiko Stone', 9),
                           blocked('p-zr', 'Grace Xu', 'CLASH', 'TIME_OVERLAP', 'On duty 13:00–16:00 at another clinic', False),
                           blocked('p-aa', 'Keiko Underwood', 'LEAVE', 'UNAVAILABLE', 'Annual leave to Thursday', False),
                           blocked('p-ma', 'Grace Jensen', 'RULE', 'MIN_REST', 'Minimum rest: 9 h since the last duty, needs 11 h', True)]

    def set(self):
        return {'workspace': {'id': 'hidden', 'revision': self.revision, 'validation': {'error_count': self.error_count}} if self.changes else None,
                'changes': [{**c, 'reach': self.reach} for c in self.changes] if self.reach else self.changes, 'urgent_route': self.route}

    def install(self, page):
        self.shifts = self.copies()  # read now: a route callback only fulfils (conftest Harness.route_json)
        page.route('**/api/publications/*/pending-changes', lambda route: route.fulfill(json=self.set()))
        page.route('**/api/planner/fill-options', self.options)
        page.route('**/api/commands', self.command)

    def copies(self):
        """The hidden draft's sessions: the issued ones (the same slots), as `publication.changes.prepare` returns them."""
        day = local_today()
        window = self.h.get('coordinator', f'/api/schedule/sessions?start={day.isoformat()}&end={(day + timedelta(days=15)).isoformat()}')
        return [s for s in window['shifts'] if not s.get('context')]

    def options(self, route):
        body = route.request.post_data_json or {}
        if body.get('workspace_id') != 'hidden':
            return route.fallback()
        route.fulfill(json={'candidates': self.candidates, 'basis': 'People who pass every rule for this session, best first.'})

    def command(self, route):
        body = route.request.post_data_json or {}
        kind, payload = body.get('kind', ''), body.get('payload') or {}
        if not kind.startswith('publication.'):
            return route.fallback()
        if kind == 'publication.changes.prepare':  # reads (or starts) the hidden list; no change is made
            self.prepared += 1
            return route.fulfill(json={**self.set(), 'workspace': {'id': 'hidden', 'revision': self.revision}, 'shifts': self.shifts})
        self.sent.append((kind, payload, body.get('expected_revision')))
        self.revision += 1
        reply = {}
        if kind == 'publication.change':
            change = {'id': f'c{len(self.changes) + 1}', 'status': 'draft', 'workspace_id': 'hidden', 'created_at': clock_now().isoformat(), **payload}
            if payload['kind'] == 'absence':
                change['must_fix'] = [{'severity': 'error', 'code': 'MIN_PARTICIPANTS', 'message': '1 place open on this session',
                                       'shift_id': payload['shift_id']}]
                if self.closes:  # maintenance / D38: the only person's absence leaves nobody, but never closes the session
                    change['sessions'] = [{'id': payload['shift_id'], 'closed': False, 'closes_session': True,
                                           'open_places': 1, 'replace_available': True}]
            self.changes = [*self.changes, change]
            reply = {'change': change, 'validation': {'error_count': self.error_count, 'warning_count': 0,
                     'scope': 'published_changes'}, 'issues': {'added': []}}
        else:
            ids = ([c['id'] for c in self.changes if c['status'] == 'submitted'] if kind == 'publication.changes.withdraw'
                   else payload.get('change_ids') or ([payload['change_id']] if payload.get('change_id') else [c['id'] for c in self.changes if c['status'] == 'draft']))
            status = {'publication.change.undo': 'withdrawn', 'publication.changes.submit': 'submitted', 'publication.changes.withdraw': 'draft'}[kind]
            self.changes = [{**c, 'status': status, 'urgency': payload.get('urgency'), 'submitted_at': clock_now().isoformat()} if c['id'] in ids else c
                            for c in self.changes]
        route.fulfill(json={'workspace': {'id': 'hidden', 'revision': self.revision}, 'changes': self.changes, 'urgent_route': self.route, **reply})


def open_session(page, h, day, person=0):
    show(page, f'schedule/week/{day.isoformat()}')
    chip = page.locator(f'#schedule-view [data-person~="{h.seed["people"][person]}"]:visible').first
    expect(chip).to_be_visible()  # the grid has settled (a redraw replaces its chips)
    chip.click()
    panel = page.locator('.dock-panel')
    expect(panel).to_be_visible()
    return panel


def shot(page, name, size, theme):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, f'{name}--{size}-{theme}.png'))


def test_a_coordinator_changes_a_person_on_a_published_session_and_staff_cannot(browser, live_server, h):
    tomorrow, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        FakeChanges(h).install(page)
        panel = open_session(page, h, tomorrow)
        panel.get_by_role('button', name='Change Staff 01(test) on this session').click()
        menu = page.get_by_role('menu', name='Change Staff 01(test)')
        for item in ('Replace…', 'Swap with another duty…', 'Mark absent · Sick', 'Mark absent · Leave', 'Mark absent · Emergency', 'Mark absent · Other', 'Move to another session…'):
            expect(menu.get_by_role('menuitem', name=item)).to_be_visible()
        page.keyboard.press('Escape')
        expect(panel.get_by_role('button', name='Add a person')).to_be_visible()
        expect(panel.get_by_role('button', name='Close the session…')).to_be_visible()
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'staff', DESKTOP)
    try:
        panel = open_session(page, h, tomorrow)
        expect(panel.get_by_role('heading', level=3, name='People')).to_be_visible()
        expect(panel.get_by_role('button', name=re.compile('on this session$'))).to_have_count(0)
        expect(panel.get_by_role('button', name='Close the session…')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('urgent', [False, True], ids=['no-urgent-route', 'urgent-route'])
def test_replace_picks_reviews_and_sends_with_urgent_only_when_a_route_is_active(browser, live_server, h, urgent):
    tomorrow, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        fake = FakeChanges(h, urgent)
        fake.install(page)
        panel = open_session(page, h, tomorrow)
        panel.get_by_role('button', name='Change Staff 01(test) on this session').click()
        page.get_by_role('menuitem', name='Replace…').click()
        expect(panel.get_by_role('heading', name='Replace Staff 01(test)')).to_be_visible()
        expect(panel.get_by_role('button', name='Back to session')).to_be_visible()
        expect(panel.get_by_role('radio', name='Sick')).to_have_attribute('aria-checked', 'true')
        # One primary: the first who passes every rule; every Assign says whom.
        expect(panel.locator('.wk-cand .button.primary')).to_have_count(1)
        expect(panel.get_by_role('button', name='Assign Staff 03(test)')).to_have_class(re.compile('primary'))
        expect(panel.get_by_role('button', name='Assign Keiko Stone', exact=True)).to_be_visible()
        # A published change never breaks a rule on purpose (maintenance has no override): not even an overridable one.
        expect(panel.get_by_role('button', name=re.compile('^Break rule and assign'))).to_have_count(0)
        assert fake.prepared == 1  # candidates come from the hidden draft's copy of the session
        panel.get_by_role('radio', name='Leave').click()
        panel.get_by_role('button', name='Assign Staff 03(test)').click()
        # Review: was / now, the scoped check, the route, who is told; the change is in the list, not sent.
        expect(panel.get_by_text('Passes every check')).to_be_visible()
        scope = panel.get_by_role('button', name='What was checked')
        expect(scope).to_have_attribute('data-tip', re.compile('This checks the sessions you changed'))
        expect(scope).to_have_attribute('data-tip', re.compile('availability, eligibility, required skills, supervision, team lead or cover rules now affect'))
        expect(scope).to_have_attribute('data-tip', re.compile('All other sessions keep their published checks'))
        expect(panel.locator('.change-summary')).to_contain_text('Staff 01(test) · leave')
        expect(panel.locator('.change-summary')).to_contain_text('Staff 03(test)')
        expect(page.locator('.pc-chip')).to_have_text('1 change · not sent')
        expect(panel.get_by_role('radio', name=re.compile('^Urgent'))).to_have_count(1 if urgent else 0)
        expect(panel.get_by_text('Staff 03(test) and Staff 01(test) are told once it is approved.')).to_be_visible()
        kind, payload, _ = fake.sent[0]
        assert kind == 'publication.change' and payload['kind'] == 'replace' and payload['absence_reason'] == 'leave'  # the wire key (DL-035, AbsenceCategory); its label is 'Leave'
        assert payload['person_id'] == h.seed['people'][2]
        send = panel.get_by_role('button', name='Send for urgent approval' if urgent else 'Send for approval')
        send.click()
        expect(page.locator('.toast').filter(has_text='Staff 03(test) shows as waiting until it is approved')).to_be_visible()
        assert fake.sent[-1][0] == 'publication.changes.submit' and fake.sent[-1][1]['urgency'] == ('urgent' if urgent else 'routine')
        assert ('change_ids' in fake.sent[-1][1]) == urgent  # urgent goes alone; routine sends the whole list
        # Sent: the panel says so with Withdraw; the grid shows who leaves and who joins; the chip waits (gold).
        expect(panel.get_by_role('button', name='Withdraw')).to_be_visible()
        expect(panel.get_by_text(re.compile('^Waiting for approval'))).to_be_visible()
        expect(page.locator('.pc-chip')).to_have_text('1 change waiting')
        expect(page.locator(f'#schedule-view .pchip.pc-leaving[data-person="{h.seed["people"][0]}"]')).to_have_count(1)
        # The shared person pill carries its full, short and initials forms (one shows by width): read its name.
        expect(page.locator('#schedule-view .pchip.pc-joining')).to_have_attribute('data-tip', 'Staff 03(test)')
        page.locator('.toast').get_by_role('button', name='Undo').click()
        expect(page.locator('.pc-chip')).to_have_text('1 change · not sent')
        assert fake.sent[-1][0] == 'publication.changes.withdraw' and set(fake.sent[-1][1]) == {'reason'}
    finally:
        context.close()


def test_replace_review_names_must_fix_findings_and_blocks_sending(browser, live_server, h):
    tomorrow, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        fake = FakeChanges(h)
        fake.error_count = 2
        fake.install(page)
        panel = open_session(page, h, tomorrow)
        panel.get_by_role('button', name='Change Staff 01(test) on this session').click()
        page.get_by_role('menuitem', name='Replace…').click()
        panel.get_by_role('button', name='Assign Staff 03(test)').click()
        expect(panel.get_by_text('2 must-fix findings: fix these findings before sending the changes.', exact=True)).to_be_visible()
        expect(panel.get_by_role('button', name='Send for approval')).to_be_disabled()
        expect(panel.get_by_text('Passes every check')).to_have_count(0)
    finally:
        context.close()


def test_the_change_list_undoes_and_waits_for_the_open_place_before_sending(browser, live_server, h):
    tomorrow, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        fake = FakeChanges(h)
        fake.install(page)
        panel = open_session(page, h, tomorrow)
        # A closing started and left with Keep it open leaves nothing unsaved: the list then opens without the guard.
        panel.get_by_role('button', name='Close the session…').click()
        panel.get_by_label('Reason').fill('Typed, then kept')
        panel.get_by_role('button', name='Keep it open').click()
        panel.get_by_role('button', name='Change Staff 02(test) on this session').click()
        page.get_by_role('menuitem', name='Mark absent · Sick').click()
        expect(page.locator('.toast').filter(has_text='Staff 02(test) marked absent')).to_be_visible()
        page.locator('.pc-chip').click()
        expect(page.get_by_text('Not saved.')).to_have_count(0)
        changes = page.locator('.dock-panel.pc-panel')
        expect(changes.get_by_role('heading', name=re.compile('^Changes to '))).to_be_visible()
        row = changes.locator('.pc-changes li')
        expect(row).to_have_count(1)
        expect(row).to_contain_text('Absence')
        expect(row).to_contain_text('Staff 02(test) · absent')
        expect(row).to_contain_text('1 must fix')
        expect(row.get_by_role('button', name='Find someone')).to_be_visible()
        send = changes.get_by_role('button', name='Send 1 change for approval')
        expect(send).to_be_disabled()
        expect(changes.get_by_text('Fill the open place to send')).to_be_visible()
        row.get_by_role('button', name='Undo this change: Staff 02(test) · absent').click()
        expect(changes.get_by_text('No changes.')).to_be_visible()
        expect(page.locator('.pc-chip')).to_have_count(0)
        assert [k for k, _, _ in fake.sent] == ['publication.change', 'publication.change.undo']
        assert fake.sent[1][2] == 2  # the hidden list's revision binds the Undo
    finally:
        context.close()


def test_cancel_session_needs_a_reason_and_the_armed_confirm(browser, live_server, h):
    _, later = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        fake = FakeChanges(h, urgent=True)
        fake.install(page)
        panel = open_session(page, h, later, person=2)
        panel.get_by_role('button', name='Close the session…').click()
        expect(panel.get_by_text('Staff 03(test) is freed and told once it is approved. You can undo it.')).to_be_visible()
        expect(panel.get_by_role('radio', name=re.compile('^Routine'))).to_be_checked()  # a later day
        panel.get_by_label('Reason').fill('Clinic closed for an inspection')
        panel.get_by_role('button', name='Close session').click()
        confirm = panel.get_by_role('button', name=re.compile('^Confirm close'))
        expect(confirm).to_have_class(re.compile('armed'))
        assert fake.sent == []
        confirm.click()
        expect(page.locator('.toast').filter(has_text='Closing added to the changes')).to_be_visible()
        assert [(k, p['kind'], p['reason']) for k, p, _ in fake.sent] == [('publication.change', 'cancel', 'Clinic closed for an inspection')]
        expect(page.locator('.pc-chip')).to_have_text('1 change · not sent')
    finally:
        context.close()


def test_a_programme_lead_who_is_also_staff_sees_a_published_duty_must_fix_in_its_panel(browser, live_server, h):
    """Issue 2091: a programme lead reads the team's stored check, as the day header does. The live re-check answers an
    account without publications.read_team as a staff member (own duties, no findings): it never stands in for that
    check. (An admin inherits publications.read_team and reads the full live check.)"""
    tomorrow, _ = published(h)
    person = h.seed['people'][0]
    identity(h, 'lead_staff', ['programme_lead', 'staff'], person=person)
    words = FINDING_MESSAGES['NOT_ELIGIBLE']
    context, page = sign_in(browser, live_server, 'lead_staff', DESKTOP)
    try:
        def stored_finding(route):  # the issued check holds a Must fix on the person's published duty
            response = route_fetch(route)
            body = response.json()
            body['findings'] = [*body['findings'], *({'shift_id': s['id'], 'person_id': person, 'severity': 'error', 'code': 'NOT_ELIGIBLE',
                                                      'message': words} for s in body['shifts'] if any(p['person_id'] == person for p in s['participants']))]
            route.fulfill(response=response, json=body)
        live = []

        def live_check(route):
            live.append(route.request.url)
            route.fallback()
        page.route('**/api/schedule/sessions?**', stored_finding)
        page.route('**/api/publications/*/coverage', live_check)
        panel = open_session(page, h, tomorrow)
        expect(panel.get_by_role('heading', level=3, name='Checks')).to_be_visible()
        expect(panel).to_contain_text(words)
        expect(panel).not_to_contain_text('Passes every check')
        # On main the schedule asked for the staff-shaped re-check while drawing (before its chips), and the panel then
        # took its empty findings: the programme lead never asks for it.
        assert live == []
    finally:
        context.close()


@pytest.mark.parametrize('roles', [['admin', 'staff'], ['coordinator', 'staff'], ['coordinator', 'admin', 'staff']],
                         ids=['admin-staff', 'coordinator-staff', 'coordinator-admin-staff'])
def test_a_team_reader_who_is_also_staff_sees_the_day_headers_must_fix_in_the_duty_panel_on_a_phone(browser, live_server, h, roles):
    """Issue 2091 as reported: on a phone, a published duty whose two people are no longer eligible for its clinic. The
    day header says "2 issues. Must fix"; the duty panel's Checks lists the same two, never "Passes every check", for
    the coordinator and the same account with admin added (an admin reads the full live check, as the header does)."""
    tomorrow, _ = published(h)
    pair = h.seed['people'][:2]
    for person in pair:  # both of tomorrow's people lose the clinic's eligibility from that day: a real Must fix each
        with transaction(h.app.state.engine) as db:
            row = db.scalar(select(m.Eligibility).where(m.Eligibility.department_id == h.seed['department_id'],
                m.Eligibility.person_id == person, m.Eligibility.service_id == h.seed['services'][0]))
            target, revision = row.id, row.revision
        h.command('credentialer', 'eligibility.end', {'ends_on': tomorrow.isoformat(), 'reason': 'Authorisation ends before the duty'},
                  target, revision)
    username = '_'.join(roles)
    identity(h, username, roles, person=pair[0])
    context, page = sign_in(browser, live_server, username, PHONE)
    try:
        words = FINDING_MESSAGES['NOT_ELIGIBLE']
        show(page, f'schedule/week/{tomorrow.isoformat()}')
        # The day's heading first (the phone sheet then covers the day): both findings, Must fix.
        day = page.locator('#schedule-view h3').get_by_role('button', name=re.compile(r'\. 2 issues\. Must fix: ' + re.escape(words)))
        expect(day).to_have_count(1)
        panel = open_session(page, h, tomorrow)
        expect(panel.get_by_role('heading', level=3, name='Checks')).to_be_visible()
        expect(panel).not_to_contain_text('Passes every check')
        for name in ('Staff 01(test)', 'Staff 02(test)'):
            expect(panel.get_by_role('button', name=f'{words}: {name}', exact=True)).to_be_visible()
    finally:
        context.close()


def test_a_coordinator_replaces_someone_from_a_phone(browser, live_server, h):
    tomorrow, _ = published(h)
    # The phone scope is on (no "Continue anyway"): the published Schedule opens for a coordinator (D10).
    context, page = sign_in(browser, live_server, 'coordinator', PHONE, phone_notice=True)
    try:
        FakeChanges(h).install(page)
        show(page, f'schedule/week/{tomorrow.isoformat()}')
        expect(page.get_by_role('heading', name='Best on a desktop')).to_have_count(0)
        page.locator(f'#schedule-view [data-person~="{h.seed["people"][0]}"]').first.click()
        panel = page.locator('.dock-panel')
        panel.get_by_role('button', name='Change Staff 01(test) on this session').click()
        page.get_by_role('menuitem', name='Replace…').click()
        panel.get_by_role('button', name='Assign Staff 03(test)').click()
        expect(panel.get_by_role('button', name='Send for approval')).to_be_visible()
        assert page.evaluate('() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')
    finally:
        context.close()


REACH = 'Affected people outside the app: '


def review_urgent(page, h, day, fake):
    """Replace Staff 01(test) with Staff 03(test) on a session tomorrow: Review opens with Urgent chosen."""
    fake.install(page)
    panel = open_session(page, h, day)
    panel.get_by_role('button', name='Change Staff 01(test) on this session').click()
    page.get_by_role('menuitem', name='Replace…').click()
    panel.get_by_role('button', name='Assign Staff 03(test)').click()
    expect(panel.get_by_role('radio', name=re.compile('^Urgent'))).to_be_checked()
    return panel


@pytest.mark.parametrize('size', ['desktop', 'phone'])
def test_urgent_review_says_how_the_change_reaches_people_outside_the_app(browser, live_server, h, size):
    """Three people the change notifies: phone notifications installed and accepted, no channel, an expired subscription."""
    tomorrow, _ = published(h)
    # The phone scope is on, as a coordinator's phone has it (D10).
    context, page = sign_in(browser, live_server, 'coordinator', PHONE if size == 'phone' else DESKTOP, phone_notice=size == 'phone')
    try:
        panel = review_urgent(page, h, tomorrow, FakeChanges(h, urgent=True, reach={'outside': 1, 'inbox_only': 1, 'unknown': 1}))
        line = panel.locator('.pc-reach')
        expect(line).to_have_text(REACH + '1 by phone notification or email · 1 Inbox only · 1 may not get it')
        expect(line.locator('.badge.warn')).to_have_text(['1 Inbox only', '1 may not get it'])
        send = panel.get_by_role('button', name='Send for urgent approval')
        # Under the approval cards and before the primary, at both sizes; the phone has no sideways scroll.
        route, said, primary = (n.bounding_box() for n in (panel.locator('.pc-route'), line, send))
        assert route['y'] + route['height'] <= said['y'] and said['y'] + said['height'] <= primary['y']
        assert page.evaluate('() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')
        panel.locator('.pc-route .sd-option').filter(has_text='Routine').click()
        expect(line).to_be_hidden()
        expect(panel.get_by_role('button', name='Send for approval')).to_be_visible()
        panel.locator('.pc-route .sd-option').filter(has_text='Urgent').click()
        expect(line).to_have_text(REACH + '1 by phone notification or email · 1 Inbox only · 1 may not get it')
    finally:
        context.close()


def test_urgent_review_says_all_when_everyone_is_reached_and_nothing_without_counts(browser, live_server, h):
    tomorrow, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        panel = review_urgent(page, h, tomorrow, FakeChanges(h, urgent=True, reach={'outside': 3, 'inbox_only': 0, 'unknown': 0}))
        line = panel.locator('.pc-reach')
        expect(line).to_have_text(REACH + 'all 3 by phone notification or email')
        expect(line.locator('.badge')).to_have_count(0)
    finally:
        context.close()
    # A reader the server gives no counts to (a role that may not send) sees no line, Urgent or not.
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        panel = review_urgent(page, h, tomorrow, FakeChanges(h, urgent=True))
        expect(panel.get_by_role('button', name='Send for urgent approval')).to_be_visible()
        expect(panel.get_by_text(REACH)).to_have_count(0)
    finally:
        context.close()


def test_send_waits_while_offline_and_keeps_the_change(browser, live_server, h):
    tomorrow, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        FakeChanges(h, urgent=True).install(page)
        panel = open_session(page, h, tomorrow)
        panel.get_by_role('button', name='Change Staff 01(test) on this session').click()
        page.get_by_role('menuitem', name='Replace…').click()
        panel.get_by_role('button', name='Assign Staff 03(test)').click()
        send = panel.get_by_role('button', name='Send for urgent approval')
        expect(send).to_be_enabled()
        context.set_offline(True)
        expect(send).to_be_disabled()
        expect(panel.get_by_text('Offline. Your change is kept here; send it when the connection is back.')).to_be_visible()
        context.set_offline(False)
        expect(send).to_be_enabled()
    finally:
        context.close()


@pytest.mark.parametrize('theme', ['light', 'dark'])
@pytest.mark.parametrize('size', ['desktop', 'phone'])
def test_render_published_changes_states(browser, live_server, h, size, theme):
    """The B1/B2 states at each size and theme; PUBLISHED_CHANGES_SHOTS=<folder> keeps a screenshot of each."""
    tomorrow, later = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', PHONE if size == 'phone' else DESKTOP, color_scheme=theme)
    try:
        FakeChanges(h, urgent=True).install(page)
        panel = open_session(page, h, tomorrow)
        panel.get_by_role('button', name='Change Staff 01(test) on this session').click()
        shot(page, 'b2-published-changes--menu', size, theme)
        page.get_by_role('menuitem', name='Replace…').click()
        expect(panel.get_by_role('button', name='Assign Staff 03(test)')).to_be_visible()
        shot(page, 'b1-replace-on-published--pick', size, theme)
        panel.get_by_role('button', name='Assign Staff 03(test)').click()
        send = panel.get_by_role('button', name='Send for urgent approval')
        expect(send).to_be_visible()
        shot(page, 'b1-replace-on-published--review', size, theme)
        send.click()
        expect(panel.get_by_role('button', name='Withdraw')).to_be_visible()
        shot(page, 'b1-replace-on-published--sent', size, theme)
        page.locator('.toast').get_by_role('button', name='Dismiss message').click()
        panel.get_by_role('button', name='Close panel').click()
        panel = open_session(page, h, later, person=2)
        panel.get_by_role('button', name='Change Staff 03(test) on this session').click()
        page.get_by_role('menuitem', name='Mark absent · Sick').click()
        panel.get_by_role('button', name='Close the session…').click()
        panel.get_by_label('Reason').fill('Clinic closed for an inspection')
        panel.get_by_role('button', name='Close session').click()
        shot(page, 'b2-published-changes--cancel', size, theme)
        panel.get_by_role('button', name='Keep it open').click()
        if size == 'phone':  # the session sheet covers the top bar on a phone
            panel.get_by_role('button', name='Close panel').click()
        page.locator('.pc-chip').click()
        expect(page.locator('.pc-changes li')).to_have_count(2)
        shot(page, 'b2-published-changes--changes', size, theme)
    finally:
        context.close()

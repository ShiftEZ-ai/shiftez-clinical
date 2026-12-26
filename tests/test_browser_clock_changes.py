"""Clock changes in the duty and recurring session editors, using the organisation's timezone and real saves."""
from datetime import UTC, date, datetime, timedelta
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_audit_availability_dst import ZONE
from .test_browser import browser, live_server, form_submit, open_config, open_rota, open_session, route_fetch, save_dialog, sign_in, wait_held  # noqa: F401
from .test_browser_recurring_sessions import layout
from .test_series_overlap_api import candidate, preview, reviewed, value_of

pytestmark = pytest.mark.browser


def clock_type(h, zone=ZONE, *, fixed=False):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = zone
    return h.configure('assignment_types', {'name': 'Synthetic clock duty', 'starts_on': '2000-01-01',
                       'definition': {'maximum_duration_minutes': 60 if fixed else 480,
                       'default_timing': {'start_time': '01:30', 'end_time': '02:30'} if fixed else None}})['record']


def utc(value):
    return datetime.fromisoformat(value).astimezone(UTC)


@pytest.mark.parametrize(('day', 'local', 'choice', 'expected'), [
    ('2027-11-07', '01:30', 'First 01:30 (UTC-04:00)', '2027-11-07T05:30Z'),
    ('2027-11-07', '01:30', 'Second 01:30 (UTC-05:00)', '2027-11-07T06:30Z'),
    ('2027-03-14', '02:30', 'Use 03:00', '2027-03-14T07:00Z'),
    ('2027-03-14', '02:30', 'Enter another time', '2027-03-14T07:15Z'),
    ('2027-03-15', '08:00', None, '2027-03-15T12:00Z'),
])
def test_duty_clock_choice_saves_and_reopens_exact_instant(browser, live_server, h, day, local, choice, expected):
    typ = clock_type(h)
    w = h.workspace(start=day, end=(date.fromisoformat(day) + timedelta(days=2)).isoformat())
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        form = page.locator('.dock-panel')
        form.get_by_label('Duty type', exact=True).select_option(typ['id'])
        form.get_by_label('Location', exact=True).select_option(h.seed['locations'][0])
        form.get_by_role('group', name='Clinics', exact=True).get_by_role('checkbox').first.check()
        form.get_by_label('Session end', exact=True).fill(day + ('T04:30' if choice else 'T10:00'))
        start = form.get_by_label('Session start', exact=True)
        start.fill(day + 'T' + local)
        if choice:
            fold = local == '01:30'
            note = form.get_by_role('note').filter(has_text='Clocks go')
            expect(note).to_contain_text('Clocks go back on Sun 7 Nov, so 01:30 happens twice.' if fold else
                                         'Clocks go forward on Sun 14 Mar, so 02:30 doesn’t exist.')
            form_submit(form).click()
            expect(form.get_by_text('Choose which 01:30.' if fold else 'Choose a time that exists.', exact=True).first).to_be_visible()
            assert not h.detail(w)['shifts']
            if fold:
                for label in ['First 01:30 (UTC-04:00)', 'Second 01:30 (UTC-05:00)']:
                    expect(note.get_by_role('radio', name=label, exact=True)).to_have_attribute('aria-checked', 'false')
                note.get_by_role('radio', name=choice, exact=True).click()
            else:
                note.get_by_role('button', name=choice, exact=True).click()
                expect(form.get_by_role('spinbutton', name='Session start time')).to_be_focused()
                if choice == 'Enter another time':
                    time = form.get_by_role('spinbutton', name='Session start time', exact=True)
                    expect(time).to_be_focused()
                    time.fill('03:15')
        save_dialog(form, 'Save draft session')
        [saved] = h.detail(w)['shifts']
        assert utc(saved['start']) == utc(expected)
        page.reload()
        open_rota(page, w['id'])
        open_session(page)
        page.get_by_role('button', name='Edit session', exact=True).click()
        reopened = page.get_by_role('region', name='Edit session and participants', exact=True)
        if local == '01:30':
            expect(reopened.get_by_role('radio', name=choice, exact=True)).to_have_attribute('aria-checked', 'true')
        else:
            shown = '03:15' if choice == 'Enter another time' else '03:00' if choice else local
            expect(reopened.get_by_role('spinbutton', name='Session start time', exact=True)).to_have_value(shown)
        assert utc(h.detail(w)['shifts'][0]['start']) == utc(expected)
    finally:
        context.close()


def test_missing_day_replacement_names_its_date(browser, live_server, h):
    clock_type(h, 'Pacific/Apia')
    w = h.workspace()
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        form = page.locator('.dock-panel')
        form.get_by_label('Session start', exact=True).fill('2011-12-30T23:30')
        form.get_by_role('button', name='Use Sat 31 Dec 00:00', exact=True).click()
        expect(form.get_by_role('spinbutton', name='Session start time', exact=True)).to_have_value('00:00')
        expect(form.get_by_label('Session start', exact=True)).to_have_value(re.compile('31 Dec 2011'))
    finally:
        context.close()


def test_recurring_clock_dates_correct_exclude_reopen_and_restore(browser, live_server, h):
    typ = clock_type(h, fixed=True)
    value = candidate(h, weekday=6)
    value.update(starts_on='2027-03-07', ends_on='2027-03-08', assignment_type_id=typ['id'])
    value['definition'].update(timezone=ZONE, anchor=value['starts_on'], default_person_ids=[], usual_assignees_fixed=False,
                               days=[{'weekday': 6, 'start_time': '01:30', 'end_time': '02:30'}])
    first = reviewed(h, value)
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Recurring sessions')
        layout(page, 'Table')

        def edit():
            page.locator('tr[data-row]').filter(has_text=typ['name']).locator('td[data-col=name]').click()
            return page.get_by_role('dialog', name='Edit recurring session')

        def stored():
            return next(s for s in h.get('admin', '/api/catalogues')['recurring_series'] if s['id'] == first['id'])

        form = edit()
        form.get_by_label('Effective until (included)', exact=True).fill('2027-11-14')
        rows = form.get_by_role('region', name='Occurrence times')
        expect(rows).to_contain_text('2 dates fall on a clock change. Choose a time for each or exclude it.')
        spring = rows.get_by_role('listitem').filter(has_text='Sun 14 Mar')
        autumn = rows.get_by_role('listitem').filter(has_text='Sun 7 Nov')
        expect(spring).to_contain_text('Sun 14 Mar · 02:30 doesn’t exist')
        expect(autumn).to_contain_text('Sun 7 Nov · 01:30 happens twice')
        expect(rows.get_by_text('Sun 21 Mar · 01:30–02:30', exact=True)).to_be_visible()
        expect(form_submit(form)).to_be_disabled()
        spring.get_by_role('button', name=re.compile(r'^Choose time… ')).click()
        pop = page.get_by_role('dialog', name='Choose time for Sun 14 Mar')
        expect(pop).to_contain_text('Clocks go forward on Sun 14 Mar, so 02:30 doesn’t exist.')
        pop.get_by_role('button', name='Use 03:00', exact=True).click()
        pop.get_by_role('button', name='Apply time', exact=True).click()
        expect(pop).to_contain_text(f'These are not the full hours of the duty type {typ["name"]}, ')
        expect(pop).to_contain_text('Adjust the start or end, or exclude the date.')
        expect(form_submit(form)).to_be_disabled()
        pop.get_by_label('Occurrence start', exact=True).fill('2027-03-14T03:00')
        pop.get_by_label('Occurrence end', exact=True).fill('2027-03-14T04:00')
        pop.get_by_role('button', name='Apply time', exact=True).click()
        expect(rows).to_contain_text('1 date falls on a clock change. Choose a time for each or exclude it.')
        expect(spring).to_contain_text('Sun 14 Mar · 03:00–04:00')
        autumn.get_by_role('button', name='Exclude date Sun 7 Nov', exact=True).click()
        expect(form.get_by_role('group', name='Excluded dates').get_by_role('button', name=re.compile('^Remove'))).to_be_focused()
        expect(form_submit(form)).to_be_enabled()
        save_dialog(form)
        current = stored()
        assert current['definition']['excluded_dates'] == ['2027-11-07']
        assert utc(current['definition']['time_overrides']['2027-03-14']['end']) == utc('2027-03-14T08:00Z')
        unaffected = preview(h, value_of(current), current)['occurrences']

        form = edit()
        rows = form.get_by_role('region', name='Occurrence times')
        expect(rows.get_by_text('Sun 14 Mar · 03:00–04:00', exact=True)).to_be_visible()
        form.get_by_role('group', name='Excluded dates').get_by_role('button', name=re.compile('^Remove')).click()
        expect(form_submit(form)).to_be_disabled()
        autumn = rows.get_by_role('listitem').filter(has_text='Sun 7 Nov')
        autumn.get_by_role('button', name=re.compile(r'^Choose time… ')).click()
        pop = page.get_by_role('dialog', name='Choose time for Sun 7 Nov')
        expect(pop).to_contain_text('Clocks go back on Sun 7 Nov, so 01:30 happens twice.')
        second = 'Second 01:30 (UTC-05:00)'
        pop.get_by_role('radio', name=second, exact=True).click()
        pop.get_by_role('button', name='Apply time', exact=True).click()
        expect(form_submit(form)).to_be_enabled()
        save_dialog(form)
        current = stored()
        assert not current['definition']['excluded_dates']
        assert utc(current['definition']['time_overrides']['2027-11-07']['start']) == utc('2027-11-07T06:30Z')
        result = preview(h, value_of(current), current)
        assert not result.get('unresolved_times') and not result.get('invalid_duration_dates')
        assert [r for r in result['occurrences'] if r['occurrence_on'] != '2027-11-07'] == unaffected
        assert len(unaffected) == 36 and {r['occurrence_on'] for r in unaffected} >= {'2027-03-07', '2027-03-14', '2027-11-14'}
        form = edit()
        form.get_by_role('listitem').filter(has_text='Sun 7 Nov · 01:30–02:30').get_by_role('button', name=re.compile(r'^Choose time… ')).click()
        expect(page.get_by_role('dialog', name='Choose time for Sun 7 Nov').get_by_role(
            'radio', name=second, exact=True)).to_have_attribute('aria-checked', 'true')
    finally:
        context.close()


@pytest.mark.parametrize('staffed', [False, True])
def test_clock_change_during_save_requires_current_range_for_every_booking(browser, live_server, h, staffed):
    typ = clock_type(h)
    w = h.workspace(start='2027-11-07', end='2027-11-09')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        form = page.locator('.dock-panel')
        form.get_by_label('Duty type', exact=True).select_option(typ['id'])
        form.get_by_label('Location', exact=True).select_option(h.seed['locations'][0])
        form.get_by_role('group', name='Clinics', exact=True).get_by_role('checkbox').first.check()
        if staffed:
            form.get_by_role('button', name='Add participant').click()
            form.get_by_label('Participant', exact=True).select_option(h.seed['people'][0])
        form.get_by_label('Session start', exact=True).fill('2027-11-07T01:30')
        group = form.get_by_role('radiogroup', name=re.compile(r'Session start time.*Sun 7 Nov'))
        group.get_by_role('radio', name=re.compile('^First')).click()
        held, writes = [], []
        def hold(route):
            if parse_qs(urlsplit(route.request.url).query)['local'] == ['2027-11-07T03:30']:
                held.append((route, route_fetch(route)))
                page.evaluate('window.endHeld = true')
            else:
                route.continue_()
        page.route('**/api/time/resolve?**', hold)
        page.on('request', lambda r: writes.append(r.post_data_json) if r.url.endswith('/api/commands') else None)
        form.get_by_label('Session end', exact=True).fill('2027-11-07T03:30')
        page.wait_for_function('() => window.endHeld')
        form_submit(form).click()
        expect(form_submit(form)).to_be_disabled()
        second = group.get_by_role('radio', name=re.compile('^Second'))
        second.focus()
        second.press('Space')
        expect(second).to_have_attribute('aria-checked', 'true')
        route, reply = held[0]
        assert reply.ok
        if staffed:
            with page.expect_response(lambda r: r.url.endswith('/lead-context') and r.ok
                                      and utc(r.request.post_data_json['shift']['start']) == utc('2027-11-07T06:30Z')) as eligible:
                route.fulfill(response=reply)
            shift = eligible.value.request.post_data_json['shift']
            assert utc(shift['end']) == utc('2027-11-07T08:30Z')
            [participant] = shift['participants']
            assert participant['person_id'] == h.seed['people'][0]
            assert (participant['start'], participant['end']) == (shift['start'], shift['end'])
        else:
            route.fulfill(response=reply)
        expect(form_submit(form)).to_be_enabled()
        assert not [v for v in writes if v['kind'] == 'shift.create']
        assert not h.detail(w)['shifts']
        save_dialog(form, 'Save draft session')
        assert len([v for v in writes if v['kind'] == 'shift.create']) == 1
        [saved] = h.detail(w)['shifts']
        assert utc(saved['start']) == utc('2027-11-07T06:30Z') and utc(saved['end']) == utc('2027-11-07T08:30Z')
        assert len(saved['participants']) == int(staffed)
        for person in saved['participants']:
            assert (person['start'], person['end']) == (saved['start'], saved['end'])
        open_session(page)
        page.get_by_role('button', name='Edit session', exact=True).click()
        expect(page.get_by_role('radio', name='Second 01:30 (UTC-05:00)')).to_have_attribute('aria-checked', 'true')
    finally:
        context.close()


def test_new_duty_uses_workspace_revision_read_while_clock_resolution_is_pending(browser, live_server, h):
    typ = clock_type(h)
    day = '2027-11-08'
    w = h.workspace(start=day, end='2027-11-10')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        form = page.locator('.dock-panel')
        form.get_by_label('Duty type', exact=True).select_option(typ['id'])
        form.get_by_label('Location', exact=True).select_option(h.seed['locations'][0])
        form.get_by_role('group', name='Clinics', exact=True).get_by_role('checkbox').first.check()
        held = []

        def hold_end(route):
            if parse_qs(urlsplit(route.request.url).query)['local'] != [day + 'T13:30']:
                return route.continue_()
            held.append((route, route_fetch(route)))

        page.route('**/api/time/resolve?**', hold_end)
        form.get_by_label('Session start', exact=True).fill(day + 'T08:00')
        form.get_by_label('Session end', exact=True).fill(day + 'T13:30')
        wait_held(page, held)
        before = page.evaluate("""async id => (await window.importBundle('api.js')).knownRevision(id)""", w['id'])
        form_submit(form).click()
        expect(form_submit(form)).to_be_disabled()
        assert not h.detail(w)['shifts']
        peer = h.shift(h.detail(w)['workspace'], '2027-11-09T13:00Z', '2027-11-09T15:00Z',
                       typ=typ['id'], people=[])
        latest = peer['workspace']['revision']
        seen = page.evaluate("""async id => {
            const api = await window.importBundle('api.js');
            const reply = await api.get('/api/workspaces/' + id, {fresh: true});
            return [reply.workspace.revision, api.knownRevision(id)];
        }""", w['id'])
        assert latest > before and seen == [latest, latest]
        route, reply = held[0]
        assert reply.ok
        with page.expect_response(lambda r: r.url.endswith('/api/commands')
                                  and r.request.post_data_json['kind'] == 'shift.create') as accepted:
            route.fulfill(response=reply)
        assert accepted.value.ok
        assert accepted.value.request.post_data_json['expected_revision'] == latest
        expect(form).to_be_hidden()
        shifts = h.detail(w)['shifts']
        [saved] = [shift for shift in shifts if shift['id'] != peer['shift_id']]
        assert len(shifts) == 2
        assert utc(saved['start']) == utc(day + 'T13:00Z') and utc(saved['end']) == utc(day + 'T18:30Z')
    finally:
        context.close()


@pytest.mark.parametrize('restore_gap', [False, True], ids=['untouched-fold', 'restored-after-gap-suggestion'])
def test_participant_only_save_keeps_subminute_fold_and_ordinary_end(browser, live_server, h, restore_gap):
    typ = clock_type(h)
    day = '2027-03-14' if restore_gap else '2027-11-07'
    w = h.workspace(start=day, end=(date.fromisoformat(day) + timedelta(days=2)).isoformat())
    start, end = day+'T06:30:30.123456Z', day+'T08:00:29.654321Z'
    h.shift(w, start, end, typ=typ['id'])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        open_session(page)
        page.get_by_role('button', name='Edit session', exact=True).click()
        form = page.get_by_role('region', name='Edit session and participants')
        if restore_gap:
            start_field = form.get_by_label('Session start', exact=True)
            expect(form.get_by_role('spinbutton', name='Session start time')).to_have_value('01:30')
            start_field.fill(day+'T02:30')
            form.get_by_role('button', name='Use 03:00', exact=True).click()
            expect(form.get_by_role('spinbutton', name='Session start time')).to_have_value('03:00')
            start_field.fill(day+'T01:30')
        else:
            expect(form.get_by_role('radio', name='Second 01:30 (UTC-05:00)')).to_have_attribute('aria-checked', 'true')
        overtime = form.get_by_role('checkbox', name=re.compile('^Overtime'))
        overtime.check()
        save_dialog(form, 'Save draft session')
        [saved] = h.detail(w)['shifts']
        [person] = saved['participants']
        assert person['overtime']
        for row in (saved, person):
            assert (utc(row['start']), utc(row['end'])) == (utc(start), utc(end))
    finally:
        context.close()


@pytest.mark.parametrize('invalid_count', [1, 2])
def test_repair_stored_future_choices_in_series_zone_and_preserve_dormant_dates(browser, live_server, h, invalid_count):
    typ = clock_type(h, 'UTC')
    days = ['2027-11-07', '2032-11-07']
    labels = ['Sun 7 Nov 2027', 'Sun 7 Nov 2032']
    value = candidate(h, 'Synthetic ongoing New York duty', weekday=6)
    value.update(starts_on='2026-11-02', ends_on=None, assignment_type_id=typ['id'])
    value['definition'].update(timezone=ZONE, anchor=value['starts_on'], default_person_ids=[], usual_assignees_fixed=False,
        days=[{'weekday': 6, 'start_time': '01:30', 'end_time': '03:30'}],
        time_overrides={day: {'start': day+'T06:30:00Z'} for day in days})
    first = reviewed(h, value)
    ordinary = preview(h, value_of(first), first)['occurrences']
    assert ordinary and all(o['occurrence_on'] < days[0] for o in ordinary)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.RecurringSeries, first['id'])
        prior = dict(row.definition['time_overrides'])
        row.definition = {**row.definition, 'time_overrides': {**prior, **{
            day: {'start': day+'T06:31:00Z'} for day in days[:invalid_count]}}}
    def stored():
        return next(r for r in h.get('admin', '/api/catalogues')['recurring_series'] if r['id'] == first['id'])

    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Recurring sessions')
        layout(page, 'Table')
        def edit():
            page.locator('tr[data-row]').filter(has_text=typ['name']).locator('td[data-col=name]').click()
            return page.get_by_role('dialog', name='Edit recurring session')

        form = edit()
        rows = form.get_by_role('region', name='Occurrence times')
        for label in labels:
            expect(rows.get_by_role('button', name='Choose time… '+label, exact=True)).to_be_visible()
            expect(rows.get_by_role('button', name='Exclude date '+label, exact=True)).to_be_visible()
        for index, day in enumerate(days[:invalid_count]):
            row = rows.get_by_role('listitem').filter(has_text=labels[index])
            expect(row).to_contain_text('01:30 happens twice')
            expect(form_submit(form)).to_be_disabled()
            row.get_by_role('button', name='Choose time… '+labels[index], exact=True).click()
            pop = page.get_by_role('dialog', name='Choose time for '+labels[index], exact=True)
            expect(pop).to_contain_text('Clocks go back on '+labels[index])
            group = pop.get_by_role('radiogroup', name='Occurrence start time · '+labels[index]+' · Choose which 01:30', exact=True)
            group.get_by_role('radio', name='Second 01:30 (UTC-05:00)').click()
            pop.get_by_role('button', name='Apply time').click()
            expect(row).to_contain_text('01:30–03:30')
            assert stored()['revision'] == first['revision']
        form.get_by_label('Description', exact=True).fill('Updated description')
        save_dialog(form)
        current = stored()
        assert current['definition']['timezone'] == ZONE and current['description'] == 'Updated description'
        assert current['revision'] == first['revision'] + 1
        assert preview(h, value_of(current), current)['occurrences'] == ordinary
        choices = current['definition']['time_overrides']
        for day in days:
            assert utc(choices[day]['start']) == utc(day+'T06:30Z')
        if invalid_count == 1:
            assert choices[days[1]] == prior[days[1]]

        form = edit()
        rows = form.get_by_role('region', name='Occurrence times')
        expect(rows.get_by_role('button', name='Choose time… Sun 7 Nov 2027', exact=True)).to_be_visible()
        form.get_by_label('Effective until (included)', exact=True).fill('2027-10-30')
        expect(rows.get_by_text(re.compile('Sun 24 Oct'))).to_be_visible()
        expect(rows.get_by_role('button', name=re.compile('^Choose time'))).to_have_count(0)
        save_dialog(form)
        assert stored()['definition']['time_overrides'] == choices
    finally:
        context.close()


def open_clinic_session(page, h, series):
    service_id, = series['definition']['service_ids']
    clinic = next(s['name'] for s in h.get('admin', '/api/catalogues')['services'] if s['id'] == service_id)
    open_config(page, 'Recurring sessions')
    layout(page, 'Table')
    cells = page.locator('[data-table="catalogue-recurring_series"] tbody td[data-col=name]')
    cells.filter(has=page.get_by_role('heading', name=clinic, exact=True)).click()


def test_clash_close_action_names_the_year_and_targets_only_that_occurrence(browser, live_server, h):
    typ = clock_type(h)
    dates = ('2027-11-07', '2032-11-07')

    def sunday(name, service):
        value = candidate(h, name, weekday=6, service=service)
        value.update(starts_on='2026-11-02', ends_on=None, assignment_type_id=typ['id'])
        value['definition'].update(timezone=ZONE, anchor=value['starts_on'],
            days=[{'weekday': 6, 'start_time': '01:30', 'end_time': '03:30'}],
            time_overrides={day: {'start': day + 'T06:30Z'} for day in dates})
        return reviewed(h, value)

    peer = sunday('Synthetic peer on both dates', 1)
    focal = sunday('Synthetic recurring clash', 0)
    checked = preview(h, value_of(focal), focal)['conflicts']
    assert set(dates) <= {c['occurrence_on'] for c in checked if c['other_series_id'] == peer['id']}
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_clinic_session(page, h, focal)
        check = page.get_by_role('dialog', name='Edit recurring session').locator('.clash-check')
        actions = r'^Close the other session: Synthetic peer on both dates, Sun 7 Nov '
        for year in ('2027', '2032'):
            row = check.get_by_role('listitem').filter(has_text=f'Sun 7 Nov {year}')
            expect(row.get_by_role('button', name=re.compile(actions + year))).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.ok
                                  and r.request.post_data_json['kind'] == 'series.occurrence.cancel') as cancelled:
            check.get_by_role('button', name=re.compile(actions + '2032')).click()
        command = cancelled.value.request.post_data_json
        assert command['target_id'] == peer['id'] and command['payload']['occurrence_on'] == dates[1]
        rows = {r['id']: r for r in h.get('admin', '/api/catalogues')['recurring_series']}
        assert rows[peer['id']]['definition']['excluded_dates'] == [dates[1]]
        assert rows[focal['id']]['revision'] == focal['revision']
        remaining = preview(h, value_of(focal), focal)['conflicts']
        assert {c['occurrence_on'] for c in remaining if c['other_series_id'] == peer['id']}.intersection(dates) == {dates[0]}
    finally:
        context.close()


def test_duration_only_issue_names_weekly_hours_and_exclusion(browser, live_server, h):
    typ = clock_type(h, fixed=True)
    value = candidate(h, weekday=6)
    value.update(starts_on='2027-03-14', ends_on='2027-03-15', assignment_type_id=typ['id'])
    value['definition'].update(timezone=ZONE, anchor='2027-03-14', default_person_ids=[], usual_assignees_fixed=False,
                               days=[{'weekday': 6, 'start_time': '00:30', 'end_time': '01:30'}])
    first = reviewed(h, value)
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Recurring sessions')
        layout(page, 'Table')
        page.locator('tr[data-row]').filter(has_text=typ['name']).locator('td[data-col=name]').click()
        form = page.get_by_role('dialog', name='Edit recurring session')
        rows = form.get_by_role('region', name='Occurrence times')
        form.get_by_label('Sunday end', exact=True).fill('03:30')
        expect(rows).to_contain_text('Some dates do not fit the duty type. Change the weekly hours')
        expect(rows).not_to_contain_text('falls on a clock change')
        expect(rows.get_by_role('button', name='Exclude date Sun 14 Mar', exact=True)).to_be_visible()
        expect(rows.get_by_role('button', name=re.compile('Choose time'))).to_have_count(0)
        expect(form_submit(form)).to_be_disabled()
        assert next(r for r in h.get('admin', '/api/catalogues')['recurring_series'] if r['id'] == first['id'])['revision'] == first['revision']
        form.get_by_label('Sunday end', exact=True).fill('01:30')
        expect(form_submit(form)).to_be_enabled()
    finally:
        context.close()


def test_two_identically_displayed_endpoints_have_separate_keyboard_choices(browser, live_server, h):
    from .test_governed_leadership import activate, line, proposal

    typ = clock_type(h)
    person = h.seed['people'][0]
    activate(h, proposal(h, [line(typ['id'], [person])]))
    w = h.workspace(start='2027-11-07', end='2027-11-09')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        form = page.locator('.dock-panel')
        form.get_by_label('Duty type', exact=True).select_option(typ['id'])
        form.get_by_label('Location', exact=True).select_option(h.seed['locations'][0])
        form.get_by_role('group', name='Clinics', exact=True).get_by_role('checkbox').first.check()
        form.get_by_role('button', name='Add participant').click()
        form.get_by_label('Participant', exact=True).select_option(person)
        for endpoint in ('start', 'end'):
            form.get_by_label('Session '+endpoint, exact=True).fill('2027-11-07T01:30')
            group = form.get_by_role('radiogroup', name=f'Session {endpoint} time · Sun 7 Nov · Choose which 01:30', exact=True)
            radio = group.get_by_role('radio', name='First 01:30 (UTC-04:00)')
            radio.focus()
            if endpoint == 'end':
                radio.press('ArrowRight')
                radio = group.get_by_role('radio', name='Second 01:30 (UTC-05:00)')
                expect(radio).to_be_focused()
                with page.expect_response(lambda r: r.url.endswith('/lead-context') and r.ok
                                          and utc(r.request.post_data_json['shift']['end']) == utc('2027-11-07T06:30Z')) as eligible:
                    radio.press('Space')
                request = eligible.value.request.post_data_json
                assert request['person_ids'] == [person]
                duty = request['shift']
                assert utc(duty['start']) == utc('2027-11-07T05:30Z')
                participant, = duty['participants']
                assert (participant['start'], participant['end']) == (duty['start'], duty['end'])
                assert eligible.value.json()['people'][0]['can_lead']
            else:
                radio.press('Space')
            expect(radio).to_have_attribute('aria-checked', 'true')
        lead = form.get_by_role('radio', name=re.compile('^Team lead'))
        expect(lead).to_be_enabled()
        lead.check()
        save_dialog(form, 'Save draft session')
        [saved] = h.detail(w)['shifts']
        assert saved['participants'][0]['team_lead']
        assert (utc(saved['start']), utc(saved['end'])) == (utc('2027-11-07T05:30Z'), utc('2027-11-07T06:30Z'))
    finally:
        context.close()

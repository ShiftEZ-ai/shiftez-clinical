"""Named swap offers use the shared searchable picker across department-sized staff lists on keyboard and touch."""
from datetime import date, timedelta

import pytest
from playwright.sync_api import expect
from sqlalchemy import insert, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import domain_snapshot, snapshot_hash
from packages.domain.validation import evaluate
from .governance_support import identity
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_requests import day, new_request, no_horizontal_scroll, published

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
TOUCH_PHONE = {'width': 390, 'height': 900}
ZOE = 'Fictional Zo\u00eb Vance'
DUTY_ONE_BLOCKED = 'Fictional Duty-One Blocked'
ALWAYS_BLOCKED = 'Fictional Always Blocked'


def seed_department_swap_fixture(h):
    """Build a 150-staff department with two proposer duties and known eligible and ineligible colleagues."""
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])
    identity(h, 'staff_three', ['staff'], h.seed['people'][2])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Location, h.seed['locations'][0]).capacity = 1000
    w = h.workspace('Department swap picker rota', day(0), day(7))
    w = h.shift(w, f'{day(0)}T08:00:00+02:00', f'{day(0)}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        names = [f'Fictional colleague {i}' for i in range(1, 145)] + [ZOE, DUTY_ONE_BLOCKED, ALWAYS_BLOCKED]
        extra = [m.Person(organisation_id=h.seed['organisation_id'], display_name=name) for name in names]
        db.add_all(extra)
        db.flush()
        by_name = {person.display_name: person.id for person in extra}
        proposer = h.seed['people'][0]
        all_people = list(h.seed['people']) + [person.id for person in extra]
        assert len(all_people) == 150
        accounts = [m.Identity(issuer='local-development', subject=f'swap-picker-{idx}', person_id=person.id,
                               display_name=person.display_name) for idx, person in enumerate(extra)]
        db.add_all(accounts)
        db.flush()
        db.add_all(m.RoleBinding(identity_id=account.id, department_id=h.seed['department_id'],
                                 role='staff', starts_on=date(2020, 1, 1)) for account in accounts)
        for model in (m.Membership, m.Eligibility, m.CapabilityGrant):
            originals = list(db.execute(select(model.__table__).where(model.person_id == proposer)).mappings())
            db.execute(insert(model), [{**dict(row), 'id': m.uid(), 'person_id': person.id}
                                       for person in extra for row in originals])

        template = db.scalar(select(m.Shift).where(m.Shift.workspace_id == w['id']))
        duty1_id = db.scalar(select(m.Assignment.id).where(m.Assignment.shift_id == template.id))

        duty2_start = template.start + timedelta(days=3)
        duty2_end = template.end + timedelta(days=3)
        duty2_shift = m.Shift(
            workspace_id=w['id'], assignment_type_id=template.assignment_type_id,
            type_revision=template.type_revision, type_snapshot=template.type_snapshot,
            location_id=template.location_id, start=duty2_start, end=duty2_end,
        )
        db.add(duty2_shift)
        db.flush()
        db.add(m.ShiftService(shift_id=duty2_shift.id, service_id=h.seed['services'][0]))
        duty2_assignment = m.Assignment(shift_id=duty2_shift.id, person_id=proposer, start=duty2_start, end=duty2_end)
        db.add(duty2_assignment)
        db.flush()
        duty2_id = duty2_assignment.id

        return_start = template.start + timedelta(days=5)
        return_end = template.end + timedelta(days=5)
        shifts, assignments, services = [], [], []
        for person_id in all_people:
            if person_id in (proposer, by_name[ALWAYS_BLOCKED]):
                continue
            shift_id = m.uid()
            shifts.append({
                'id': shift_id, 'workspace_id': w['id'],
                'assignment_type_id': template.assignment_type_id,
                'type_revision': template.type_revision,
                'type_snapshot': template.type_snapshot,
                'location_id': template.location_id,
                'start': return_start, 'end': return_end,
            })
            assignments.append({'shift_id': shift_id, 'person_id': person_id, 'start': return_start, 'end': return_end})
            services.append({'shift_id': shift_id, 'service_id': h.seed['services'][0]})
        db.execute(insert(m.Shift), shifts)
        db.execute(insert(m.Assignment), assignments)
        db.execute(insert(m.ShiftService), services)

        db.flush()

        stored = db.get(m.Workspace, w['id'])
        snapshot = domain_snapshot(db, stored, include_fairness=False)
        validation = evaluate(snapshot)
        assert validation['error_count'] == 0, validation['findings']
        stored.status = 'published'
        publication = m.Publication(
            workspace_id=stored.id, department_id=stored.department_id, sequence=1,
            starts_on=stored.starts_on, ends_on=stored.ends_on, current=True,
            published_by=stored.created_by, snapshot=snapshot, validation=validation,
            fingerprint=snapshot_hash(snapshot),
        )
        db.add(publication)
        db.flush()
        db.add_all(m.PublicationPerson(publication_id=publication.id, person_id=pid) for pid in all_people)

    # Duty-One Blocked is unavailable on day(0) (Duty 1), but free and eligible for day(3) (Duty 2).
    h.command('coordinator', 'availability.record', {
        'person_id': by_name[DUTY_ONE_BLOCKED], 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': f'{day(0)}T00:00:00+02:00', 'end': f'{day(0)}T23:59:00+02:00',
        'private_reason': 'Synthetic leave blocking duty one',
    })
    return {'duty1_id': duty1_id, 'duty2_id': duty2_id, 'by_name': by_name}


def test_named_swap_colleague_picker_desktop_keyboard_and_one_tap_with_150_staff(browser, live_server, h):
    fixture = seed_department_swap_fixture(h)
    by_name = fixture['by_name']
    context, page = sign_in(browser, live_server, 'staff', DESKTOP)
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        duty = dialog.get_by_label('Your duty to swap', exact=True)
        swap_with = dialog.get_by_label('Swap with', exact=True)

        # Before a duty is chosen, ineligible colleagues must never be exposed in the field.
        expect(duty).to_have_value('')
        expect(swap_with).to_be_disabled()
        expect(swap_with.locator('option[value]:not([value=""])')).to_have_count(0)

        duty.select_option(fixture['duty1_id'])
        expect(swap_with).to_be_enabled()
        expect(swap_with).to_have_value('')
        # 149 colleagues total minus Duty-One Blocked and Always Blocked = 147 eligible colleagues.
        expect(swap_with.locator('option[value]:not([value=""])')).to_have_count(147)

        # One-tap flow without typing: open the shared picker and click an eligible colleague directly.
        swap_with.click()
        picker = page.locator('.picker')
        expect(picker).to_be_visible()
        expect(picker.get_by_role('option')).to_have_count(147)
        labels = picker.locator('.picker-label').all_inner_texts()
        assert labels.index('Fictional colleague 2') < labels.index('Fictional colleague 10')
        assert DUTY_ONE_BLOCKED not in labels and ALWAYS_BLOCKED not in labels
        picker.get_by_role('option', name='Fictional colleague 2', exact=True).click()
        expect(picker).to_have_count(0)
        expect(swap_with).to_have_value(by_name['Fictional colleague 2'])

        # Desktop keyboard: Enter opens search, ineligible names never match, ArrowDown + Enter picks.
        swap_with.focus()
        page.keyboard.press('Enter')
        expect(picker).to_be_visible()
        combo = picker.get_by_role('combobox', name='Search Swap with', exact=True)
        expect(combo).to_be_focused()
        page.keyboard.type('Blocked')
        expect(picker.get_by_role('option')).to_have_count(0)
        expect(picker.get_by_text('Nothing matches', exact=False)).to_be_visible()
        page.keyboard.press('Escape')  # clears search without closing picker
        expect(combo).to_have_value('')
        expect(picker).to_be_visible()
        page.keyboard.type('colleague 14')
        expect(picker.get_by_role('option')).to_have_count(7)  # 14, 114, 140..144
        page.keyboard.press('ArrowDown')
        page.keyboard.press('Enter')
        expect(picker).to_have_count(0)
        expect(swap_with).to_have_value(by_name['Fictional colleague 114'])
        expect(swap_with).to_be_focused()

        # Desktop keyboard: typing directly on the closed control starts accent-insensitive search.
        page.keyboard.type('zoe')
        expect(picker).to_be_visible()
        expect(combo).to_have_value('zoe')
        expect(picker.get_by_role('option')).to_have_count(1)
        expect(picker.get_by_role('option', name=ZOE, exact=True)).to_be_visible()
        page.keyboard.press('Enter')
        expect(picker).to_have_count(0)
        expect(swap_with).to_have_value(by_name[ZOE])

        dialog.get_by_role('button', name='Send offer', exact=True).click()
        expect(page.get_by_text('Offer sent.', exact=False)).to_be_visible()
    finally:
        context.close()

    [swap] = h.get('staff', '/api/swaps')['swaps']
    assert swap['first_assignment_id'] == fixture['duty1_id']
    assert swap['recipient_person_id'] == by_name[ZOE]


def test_named_swap_colleague_picker_touch_phone_excludes_ineligible_and_stale_recent_with_150_staff(browser, live_server, h):
    fixture = seed_department_swap_fixture(h)
    by_name = fixture['by_name']
    context, page = sign_in(browser, live_server, 'staff', TOUCH_PHONE, has_touch=True, is_mobile=True)
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        duty = dialog.get_by_label('Your duty to swap', exact=True)
        swap_with = dialog.get_by_label('Swap with', exact=True)

        # Pick Duty 2 first, where Duty-One Blocked IS allowed, so they enter Recent picks.
        duty.select_option(fixture['duty2_id'])
        expect(swap_with).to_be_enabled()
        swap_with.tap()
        sheet = page.locator('.picker.sheet')
        expect(sheet).to_be_visible()
        no_horizontal_scroll(page)
        box = sheet.bounding_box()
        assert box is not None
        assert box['x'] >= 0 and box['x'] + box['width'] <= TOUCH_PHONE['width'] + 1
        assert box['y'] >= 0 and box['y'] + box['height'] <= TOUCH_PHONE['height'] + 1

        combo = sheet.get_by_role('combobox', name='Search Swap with', exact=True)
        combo.fill('Duty-One Blocked')
        expect(sheet.get_by_role('option', name=DUTY_ONE_BLOCKED, exact=True)).to_be_visible()
        sheet.get_by_role('option', name=DUTY_ONE_BLOCKED, exact=True).tap()
        expect(sheet).to_have_count(0)
        expect(swap_with).to_have_value(by_name[DUTY_ONE_BLOCKED])

        # Reopen the sheet so Duty-One Blocked is visible in Recent, then switch duty while open:
        # stale colleagues must vanish and the sheet must close immediately.
        swap_with.tap()
        expect(sheet).to_be_visible()
        expect(sheet.locator('.picker-group').first).to_contain_text('Recent')
        expect(sheet.get_by_role('option', name=DUTY_ONE_BLOCKED, exact=True)).to_be_visible()
        duty.evaluate("""(sel, id) => {
            sel.value = id;
            sel.dispatchEvent(new Event('change', {bubbles: true}));
        }""", fixture['duty1_id'])
        expect(sheet).to_have_count(0)
        expect(swap_with).to_be_enabled()
        expect(swap_with).to_have_value('')

        # On Duty 1, Duty-One Blocked is NOT allowed: never in Recent, never in list, never in search.
        swap_with.tap()
        expect(sheet).to_be_visible()
        expect(sheet.get_by_role('option', name=DUTY_ONE_BLOCKED, exact=True)).to_have_count(0)
        expect(sheet.get_by_role('option', name=ALWAYS_BLOCKED, exact=True)).to_have_count(0)
        combo = sheet.get_by_role('combobox', name='Search Swap with', exact=True)
        combo.fill(DUTY_ONE_BLOCKED)
        expect(sheet.get_by_role('option')).to_have_count(0)
        combo.fill(ALWAYS_BLOCKED)
        expect(sheet.get_by_role('option')).to_have_count(0)
        combo.fill('colleague 137')
        expect(sheet.get_by_role('option')).to_have_count(1)
        sheet.get_by_role('option', name='Fictional colleague 137', exact=True).tap()
        expect(sheet).to_have_count(0)
        expect(swap_with).to_have_value(by_name['Fictional colleague 137'])

        no_horizontal_scroll(page)
        dialog.get_by_role('button', name='Send offer', exact=True).tap()
        expect(page.get_by_text('Offer sent.', exact=False)).to_be_visible()
    finally:
        context.close()

    [swap] = h.get('staff', '/api/swaps')['swaps']
    assert swap['first_assignment_id'] == fixture['duty1_id']
    assert swap['recipient_person_id'] == by_name['Fictional colleague 137']


def test_named_swap_colleague_picker_uses_shared_picker_on_touch_phone_for_short_eligible_list(browser, live_server, h):
    colleague = h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], colleague)
    published(h, days=2)
    context, page = sign_in(browser, live_server, 'staff', TOUCH_PHONE, has_touch=True, is_mobile=True)
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        swap_with = dialog.get_by_label('Swap with', exact=True)
        expect(swap_with).to_be_enabled()
        swap_with.tap()
        sheet = page.locator('.picker.sheet')
        expect(sheet).to_be_visible()
        expect(sheet.get_by_role('combobox', name='Search Swap with', exact=True)).to_be_visible()
        sheet.get_by_role('option').first.tap()
        expect(sheet).to_have_count(0)
        expect(swap_with).to_have_value(colleague)
        dialog.get_by_role('button', name='Send offer', exact=True).tap()
        expect(page.get_by_text('Offer sent.', exact=False)).to_be_visible()
    finally:
        context.close()

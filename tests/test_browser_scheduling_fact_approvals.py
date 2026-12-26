"""Pending person scheduling facts (quotas, targets, overtime offers, calendar protections) in the shared approvals:
Home's Needs you and the Requests collection, panel and decisions, per role, on desktop and phone."""
import os
import re
from datetime import date
from pathlib import Path

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import ROLE_NAMES
from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity
from .test_browser import browser, live_server, fonts_ready, navigate, toolbar, whole_list_if_waiting  # noqa: F401
from .test_browser_requests import rows, no_horizontal_scroll
from .test_browser_rule_catalogue_v2 import themed, facts_panel, choose, reason
from .test_browser_rule_checks import checked_rule_server  # noqa: F401
from .test_scheduling_facts_api import workload

pytestmark = pytest.mark.browser
SUMMARY = 'At most 3 duties per calendar week · Mandatory'  # the Rules' line sentence (D-094: never the server's summary)


def shot(page, name, width):
    """CATV2_SHOTS saves the Needs you and Requests captures for review."""
    fonts_ready(page)
    no_horizontal_scroll(page)
    if os.getenv('CATV2_SHOTS'):
        folder = Path(os.environ['CATV2_SHOTS'])
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(folder / f"fact-{name}-{'desktop' if width == 1440 else 'phone'}-light.png"), animations='disabled')


def propose(h, person, maximum=3):
    return h.command('coordinator', 'person.workload.propose', workload(h, maximum, person_id=person))['fact']


def listed(page, width):
    return page.locator('#main .dt-card') if width == 390 else rows(page)


@pytest.mark.parametrize('width', [1440, 390])
def test_coordinator_proposes_approver_approves_from_needs_you_then_undo(browser, live_server, h, width):
    person = h.seed['people'][1]
    coordinator, page = themed(browser, live_server, 'coordinator')
    approver, review = None, None
    try:
        # The coordinator proposes a personal quota on the person (desktop: People is an operator screen).
        panel = facts_panel(page, person)
        panel.get_by_role('button', name='Add a personal quota', exact=True).click()
        dialog = page.get_by_role('dialog', name='Add a personal quota', exact=True)
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label('Apply deficit limit', exact=True)).to_have_count(0)
        dialog.get_by_label('Maximum', exact=True).fill('3')
        choose(page, dialog, 'Period', 'Calendar week')
        reason(page, 'Part-time this term', 'Propose')
        expect(panel.locator('.ph-section').filter(has_text='Waiting for approval')).to_be_visible()
        [fact] = h.get('auditor', f'/api/people/{person}/scheduling-facts')['proposed']

        # The approver sees it in Needs you, with who proposed it, and opens it in Requests.
        approver, review = themed(browser, live_server, 'approver', width)
        need = review.locator('.home-needs li').filter(has_text='Person fact to approve')
        expect(need).to_contain_text('Staff 02(test)')
        expect(need).to_contain_text(SUMMARY)
        expect(need).to_contain_text('proposed by Coordinator · Demo')
        shot(review, 'needs-you', width)
        need.get_by_role('button', name='Review, Person fact to approve,').click()
        side = review.get_by_role('region', name='Personal workload')
        expect(side).to_contain_text(SUMMARY)
        expect(side).to_contain_text('proposed by Coordinator · Demo')
        expect(side.locator('.request-history')).to_contain_text('Proposed')
        shot(review, 'requests-panel', width)

        # Approve: the shared fact review, a reason, then the fact applies; Undo from the message takes it back.
        side.get_by_role('button', name='Approve', exact=True).click()
        reason(review, 'Agreed with the person', 'Approve')
        toast = review.locator('#toast-tray .toast', has_text='Change approved.')
        expect(toast).to_be_visible()
        facts = h.get('auditor', f'/api/people/{person}/scheduling-facts')
        assert [f['id'] for f in facts['active']] == [fact['id']] and not facts['proposed']
        assert 'scheduling_facts' not in {a['key'] for a in h.get('approver', '/api/home')['attention']}
        toast.get_by_role('button', name='Undo', exact=True).click()
        expect(review.locator('#toast-tray').get_by_text('Undone.', exact=False)).to_be_visible()
        assert not h.get('auditor', f'/api/people/{person}/scheduling-facts')['active']
    finally:
        coordinator.close()
        if approver:
            approver.close()


@pytest.mark.parametrize('role,width', [('approver', 1440), ('approver', 390), ('coordinator', 1440), ('coordinator', 390),
                                        ('programme_lead', 1440), ('auditor', 1440), ('staff', 1440), ('staff', 390)])
def test_each_role_sees_and_decides_only_what_it_may(browser, live_server, h, role, width):
    member, outsider = h.seed['people'][0], h.seed['people'][2]
    if role == 'programme_lead':
        identity(h, role, [role], person=h.seed['people'][1])
        programme = h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2026-01-01'})['record']
        with transaction(h.app.state.engine, write=True) as db:
            db.add_all([m.ProgrammeMembership(department_id=h.seed['department_id'], person_id=pid, programme_id=programme['id'],
                                              starts_on=date(2026, 1, 1), ends_on=date(2027, 1, 1)) for pid in h.seed['people'][:2]])
    propose(h, member)
    propose(h, outsider, 4)
    context, page = themed(browser, live_server, role, width)
    try:
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        navigate(page, 'requests')
        whole_list_if_waiting(page)  # a decided fact stays listed; Waiting for you drops it (998bbca16)
        cards = listed(page, width)
        facts = cards.filter(has_text='Personal workload')
        expect(page.locator('#main[data-loaded-view]')).to_have_count(1)
        if role == 'staff':
            # Staff never see colleagues' (or their own) fact approvals.
            expect(page.locator('#main').get_by_text('No requests yet')).to_be_visible()
            expect(facts).to_have_count(0)
            return
        expect(facts).to_have_count(1 if role == 'programme_lead' else 2)
        first = facts.filter(has_text='Staff 01(test)')
        expect(first).to_contain_text('proposed by Coordinator · Demo')
        if role == 'programme_lead':
            expect(cards.filter(has_text='Staff 03(test)')).to_have_count(0)
        decides = role == 'approver'
        expect(first.get_by_role('button', name=re.compile(r'^Approve\b'))).to_have_count(1 if decides else 0)
        first.locator('.request-title strong, .dt-card-title').first.click()
        side = page.get_by_role('region', name='Personal workload')
        expect(side).to_contain_text(SUMMARY)
        expect(side.get_by_role('button', name='Approve', exact=True)).to_have_count(1 if decides else 0)
        expect(side.get_by_role('button', name='Decline', exact=True)).to_have_count(1 if decides else 0)
        expect(side.locator('.request-status')).to_contain_text(
            'You proposed it; another approver decides' if role == 'coordinator' else 'An approver decides')
        if decides:
            side.get_by_role('button', name='Decline', exact=True).click()
            reason(page, 'Not this term', 'Decline')
            expect(page.locator('#toast-tray').get_by_text('Declined.', exact=False)).to_be_visible()
            expect(facts).to_have_count(2)  # All requests retains the authorised fact history.
            # Grouped by Status, rows and cards say the shared status once in the group heading.
            status_group = first.locator(
                'xpath=parent::div/preceding-sibling::div[contains(@class,"dt-card-group")][1]'
                if width == 390 else 'xpath=preceding-sibling::tr[contains(@class,"dt-group")][1]'
            )
            expect(status_group.locator('.dt-group-toggle')).to_have_attribute('data-group', 'Declined')
            if width == 390:
                side.get_by_role('button', name='Close panel', exact=True).click()
            expect(first.get_by_role('button', name=re.compile(r'^Approve\b'))).to_have_count(0)
            assert h.get('auditor', f'/api/people/{member}/scheduling-facts')['history'][0]['status'] == 'declined'
            toolbar(page, 'Saved views').get_by_role('menuitemradio', name=re.compile('^Waiting for approval')).click()
            expect(facts).to_have_count(1)
            expect(facts).to_contain_text('Staff 03(test)')
            expect(facts.filter(has_text='Staff 01(test)')).to_have_count(0)
        if width == 390:
            no_horizontal_scroll(page)
        assert not errors, errors
    finally:
        context.close()


def test_auditor_and_programme_lead_reach_requests_from_navigation(browser, live_server, h):
    propose(h, h.seed['people'][0])
    context, page = themed(browser, live_server, 'auditor')
    try:
        page.locator('#department-nav [data-route=requests]').click()
        expect(rows(page).filter(has_text='Personal workload')).to_have_count(1)
        expect(page.get_by_role('button', name='New request', exact=True)).to_have_count(0)
        expect(page.locator('#main input.bulk-check')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('width,theme', [(1440, 'light'), (390, 'dark')])
def test_pure_approver_discovers_terminal_calendar_protection_and_restores_it(browser, live_server, h, width, theme):
    from uuid import uuid4
    from .test_scheduling_facts_api import decide
    programme = h.configure('programmes', {'name': 'Fictional approval programme', 'starts_on': '2026-01-01'})['record']
    entry = h.configure('programme_calendar_entries', {'name': 'Fictional protected block', 'programme_id': programme['id'],
        'kind': 'academic_block', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})['record']
    fact = h.command('coordinator', 'calendar.protection.propose', {'kind': 'protected_time', 'calendar_entry_id': entry['id'],
        'catalogue_id': 'protected_time', 'line': {'id': str(uuid4()), 'weekdays': [1], 'start_time': '09:00', 'end_time': '11:00',
            'starts_on': entry['starts_on'], 'ends_on': entry['ends_on'], 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}},
        'reason': 'Fictional reviewed calendar protection'})['fact']
    fact = decide(h, fact)['fact']
    fact = decide(h, fact, action='retire')['fact']
    assert h.get('approver', '/api/me')['roles'] == ['approver']
    context, page = themed(browser, live_server, 'approver', width, theme)
    try:
        expect(page.locator('html')).to_have_attribute('data-theme', theme)
        assert [row['id'] for row in h.get('approver', '/api/requests/all?decided=true&type=other&status=withdrawn')['items']] == [fact['id']]
        navigate(page, 'requests?type=other&status=withdrawn')
        row = page.locator(f'#main [data-row="{fact["id"]}"]')
        expect(row).to_be_visible()
        # D-094: the requested days (ends_on exclusive) and weekdays, never "Proposed <date>" or the server's ISO text.
        if width == 1440:  # the table's Dates and Details columns; the phone card carries fewer properties
            expect(row).to_contain_text('4–10 Oct 2026')
            expect(row).to_contain_text('Tue 09:00–11:00')
        expect(row).not_to_contain_text(re.compile(r'\d{4}-\d{2}-\d{2}|Proposed \d|Tuesday'))
        row.locator('.request-title strong, .dt-card-title').first.click()
        page.get_by_role('button', name='Manage protection', exact=True).click()
        panel = page.get_by_role('region', name='Protected time', exact=True)
        expect(panel.locator('.badge').filter(has_text='Retired')).to_have_count(1)
        expect(panel.get_by_role('button', name='Add protection', exact=True)).to_have_count(0)
        panel.get_by_role('button', name='Restore', exact=True).click()
        reason(page, 'Restore independently approved fictional protection', 'Restore')
        expect(panel.locator('.badge').filter(has_text='Active')).to_have_count(1)
        saved = h.get('approver', f"/api/programme-calendar-entries/{entry['id']}/protections")['protections']
        assert len(saved) == 1 and saved[0]['id'] == fact['id'] and saved[0]['status'] == 'active'
        page.reload()
        navigate(page, f"requests?open={fact['id']}")
        expect(page.get_by_role('button', name='Manage protection', exact=True)).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('role', [role for role in ROLE_NAMES
                                  if role in {'staff', 'programme_lead'}])
def test_staff_and_lead_staff_person_filter_preserves_person_and_programme_scope(browser, live_server, h, role):
    member, colleague, outsider = h.seed['people']
    programme = h.configure('programmes', {'name': 'Fictional scoped programme', 'starts_on': '2026-01-01'})['record']
    for pid in (member, colleague):
        h.configure('programme_memberships', {'person_id': pid, 'programme_id': programme['id'],
            'starts_on': '2026-01-01', 'ends_on': '2027-01-01'})
    identity(h, 'lead-staff', ['programme_lead', 'staff'], person=member)
    records = {}
    for pid in (member, colleague, outsider):
        records[pid] = h.command('coordinator', 'request.create', {'person_id': pid, 'start': '2026-10-05T08:00:00+02:00',
            'end': '2026-10-05T12:00:00+02:00', 'private_reason': 'Fictional person filtering regression'})['record']['id']
    context, page = themed(browser, live_server, 'lead-staff' if role == 'programme_lead' else 'staff', 1440)
    try:
        for pid in (colleague, outsider, member):
            navigate(page, f'requests?person={pid}')
            if role == 'staff' and pid != member:
                expect(page.locator('#main')).to_contain_text('You can view only your own requests.')
            elif role == 'programme_lead' and pid == colleague:
                expect(page.locator(f'#main [data-row="{records[pid]}"]')).to_have_count(1)
                expect(page.locator(f'#main [data-row="{records[member]}"]')).to_have_count(0)
            elif pid == outsider:
                expect(page.locator('#main [data-row]')).to_have_count(0)
                expect(page.locator(f'#main [data-row="{records[member]}"]')).to_have_count(0)
            else:
                expect(page.locator(f'#main [data-row="{records[member]}"]')).to_have_count(1)
    finally:
        context.close()


@pytest.mark.parametrize('width,theme,proposed_solver_status', [
    (1440, 'light', 'INFEASIBLE'),
    (390, 'dark', 'UNKNOWN'),
], ids=['infeasible-desktop-light', 'unknown-phone-dark'])
def test_infeasible_rota_fact_approval_shows_new_mandatory_findings_before_acknowledgement(
    browser, checked_rule_server, h, monkeypatch, width, theme, proposed_solver_status,
):
    """#122: an infeasible rota fact check shows new mandatory findings inline before the existing
    acknowledgement alongside unresolved feasibility (INFEASIBLE or UNKNOWN), enforces acknowledgement
    and stale-input refusal, and approves only after explicit acknowledgement on fresh inputs."""
    from uuid import uuid4
    from apps.worker.main import process_one
    from packages.contracts.schemas import FINDING_MESSAGES
    from packages.domain import feasibility

    duty_type = h.configure('assignment_types', {'name': 'Existing staffing shortage', 'starts_on': '2026-01-01',
        'definition': {'requirements': [{'minimum': 20, 'maximum': 20}]}})['record']
    rota_name = 'ExistingShortageRotaWithVeryLongUnbreakableIdentifier0123456789' if width == 390 else 'Existing shortage rota'
    workspace = h.shift(h.workspace(rota_name), typ=duty_type['id'], people=[])['workspace']
    assigned = h.shift(workspace, start='2026-10-05T20:00:00+02:00', end='2026-10-06T08:00:00+02:00')
    workspace = assigned['workspace']
    fact = h.command('coordinator', 'calendar.protection.propose', {
        'kind': 'protected_time', 'catalogue_id': 'protected_time', 'person_id': h.seed['people'][0],
        'line': {'id': str(uuid4()), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}},
        'reason': 'Synthetic protection for an assigned person',
    })['fact']

    if proposed_solver_status == 'UNKNOWN':
        generate = feasibility.generate

        def proposed_timeout(data, *args, **kwargs):
            if any(row['id'] == fact['id'] for row in data['scheduling_facts']):
                return {'status': 'unknown_time_limit', 'solver_status': 'UNKNOWN'}
            return generate(data, *args, **kwargs)

        monkeypatch.setattr(feasibility, 'generate', proposed_timeout)

    before = h.detail(workspace)['shifts']
    context, page = themed(browser, checked_rule_server, 'approver', width, theme)
    try:
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        expect(page.locator('html')).to_have_attribute('data-theme', theme)
        need = page.locator('.home-needs li').filter(has_text='Person fact to approve')
        expect(need).to_be_visible()
        need.get_by_role('button', name='Review, Person fact to approve,').click()
        side = page.get_by_role('region', name='Calendar protection')
        expect(side).to_be_visible()
        side.get_by_role('button', name='Approve', exact=True).click()
        review = page.get_by_role('dialog', name='Review Calendar protection', exact=True)
        expect(review.get_by_text('Not checked', exact=True)).to_be_visible()
        approve = review.get_by_role('button', name='Approve', exact=True)
        expect(approve).to_be_enabled()
        expect(review.get_by_label('Use completed checks for approval', exact=True)).not_to_be_visible()
        review.get_by_role('button', name='Check rota', exact=True).click()
        expect(review.get_by_text('Waiting to check', exact=True)).to_be_visible()
        job = h.get('approver', '/api/jobs?workspace_id=' + workspace['id'])['jobs'][0]
        assert process_one(h.app.state.engine)
        checked = h.get('approver', '/api/jobs/' + job['id'])['job']
        result = checked['result']
        assert result['saved_assignments_compared'] is True
        assert 'findings' not in result['checks']['baseline'] and 'findings' not in result['checks']['proposed']
        assert result['checks']['baseline']['solver_status'] == 'INFEASIBLE'
        assert result['checks']['proposed']['solver_status'] == proposed_solver_status
        assert not result['full_feasibility_established']
        findings = result['new_or_worse_findings']
        # Overnight shift splits at midnight into evening (5 Oct 20:00–6 Oct 00:00) and morning (6 Oct 00:00–08:00).
        assert len(findings) == 4
        assert {finding['code'] for finding in findings} == {'RESTRICTION', 'COVERAGE_GAP'}

        review.get_by_role('button', name='Refresh checks', exact=True).click()
        summary = review.locator('.review-fact-summary')
        expect(summary).to_be_visible()
        # Fresh comparison uses the authoritative server marker, never the legacy fallback wording.
        expect(summary.locator('h3')).to_have_text(f'New mandatory findings on {rota_name} (4)')
        expect(summary).not_to_contain_text('did not compare saved assignments')
        expect(summary).not_to_contain_text('Problems from stored check')
        expect(summary).to_contain_text('saved assignments')
        # Unresolved feasibility status (verbatim solver status) is shown alongside the mandatory findings,
        # never dressed up as a green pass or "existing problems unchanged".
        expect(review.locator('table .review-result')).to_contain_text([proposed_solver_status])
        expect(review.locator('table .review-result.ok')).to_have_count(0)
        expect(review).not_to_contain_text('No new problems from this rule')
        expect(review).not_to_contain_text('Activate with the existing problems unchanged')
        expect(summary).to_contain_text(proposed_solver_status)
        for finding in findings:
            expected_text = FINDING_MESSAGES.get(finding['code'], finding['message'])
            expect(summary.locator('.review-findings')).to_contain_text(expected_text)
        # Overnight finding span keeps both start and end dates via shared spanLabel (never drops the end date).
        expect(summary.locator('.review-findings')).to_contain_text('5 Oct 2026 20:00 – 6 Oct 2026 00:00')
        expect(summary.locator('.review-findings')).not_to_contain_text('5 Oct 2026 20:00–00:00')
        expect(summary.locator('.review-findings')).to_contain_text('6 Oct 2026 00:00–08:00')

        review.get_by_label('Use completed checks for approval', exact=True).check()
        acknowledgement = review.get_by_label(
            'Activate even though some affected rotas are not checked or still have problems.', exact=True)
        expect(acknowledgement).to_be_visible()
        expect(acknowledgement).not_to_be_checked()
        # Mandatory findings appear before the acknowledgement in document order without opening a separate details dialog.
        before_ack = review.evaluate(
            """(dialog) => {
                const findings = dialog.querySelector('.review-fact-summary');
                const ack = dialog.querySelector('input[type="checkbox"]');
                return Boolean(findings && ack && (findings.compareDocumentPosition(ack) & Node.DOCUMENT_POSITION_FOLLOWING));
            }"""
        )
        assert before_ack

        # No horizontal overflow on desktop or phone (including 320px narrow mobile wrapping).
        no_horizontal_scroll(page)
        dialog_overflow = review.evaluate(
            '(d) => d.querySelector(".dialog-body").scrollWidth > d.querySelector(".dialog-body").clientWidth + 1'
            ' || d.querySelector(".review-fact-summary").scrollWidth > d.querySelector(".review-fact-summary").clientWidth + 1'
        )
        assert not dialog_overflow
        if width == 390:
            page.set_viewport_size({'width': 320, 'height': 844})
            no_horizontal_scroll(page)
            narrow_overflow = review.evaluate(
                '(d) => d.querySelector(".dialog-body").scrollWidth > d.querySelector(".dialog-body").clientWidth + 1'
                ' || d.querySelector(".review-fact-summary").scrollWidth > d.querySelector(".review-fact-summary").clientWidth + 1'
            )
            assert not narrow_overflow
            page.set_viewport_size({'width': width, 'height': 844})

        # Acknowledgement is still required by the server before activation.
        review.get_by_label('Reason', exact=True).fill('Independent review of infeasible rota fact')
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/api/commands')
                                  and r.request.post_data_json['kind'] == 'calendar.protection.activate') as refused:
            approve.click()
        assert refused.value.status == 409
        assert refused.value.json()['error']['code'] == 'RULE_CHECK_UNRESOLVED'
        assert refused.value.request.post_data_json['payload']['acknowledge_unresolved'] is False
        expect(review.get_by_text(
            'Not activated: Review and acknowledge the unresolved rota findings before activation',
            exact=True)).to_be_visible()
        assert h.detail(workspace)['shifts'] == before

        # Stale-input refusal: changing the rota after the check refuses approval and clears stale findings on refresh.
        acknowledgement.check()
        workspace = h.shift(workspace, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00',
                            people=[])['workspace']
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/api/commands')
                                  and r.request.post_data_json['kind'] == 'calendar.protection.activate') as stale:
            approve.click()
        assert stale.value.status == 409
        assert stale.value.json()['error']['code'] == 'RULE_CHECK_REQUIRED'
        expect(review.get_by_text(f'Not activated: {rota_name} needs a fresh check of this rule first.',
                                  exact=True)).to_be_visible()
        review.get_by_role('button', name='Refresh checks', exact=True).click()
        expect(review.get_by_text('Inputs changed — check again', exact=True)).to_be_visible()
        expect(summary).to_be_hidden()
        expect(approve).to_be_enabled()
        expect(review.get_by_label('Use completed checks for approval', exact=True)).not_to_be_visible()

        # Recheck fresh inputs, verify acknowledgement resets for the new findings, then approve cleanly.
        review.get_by_role('button', name='Check rota', exact=True).click()
        expect(review.get_by_text('Waiting to check', exact=True)).to_be_visible()
        assert process_one(h.app.state.engine)
        review.get_by_role('button', name='Refresh checks', exact=True).click()
        expect(summary).to_be_visible()
        for finding in findings:
            expected_text = FINDING_MESSAGES.get(finding['code'], finding['message'])
            expect(summary.locator('.review-findings')).to_contain_text(expected_text)
        review.get_by_label('Use completed checks for approval', exact=True).check()
        expect(acknowledgement).to_be_visible()
        expect(acknowledgement).not_to_be_checked()
        acknowledgement.check()
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/api/commands')
                                  and r.request.post_data_json['kind'] == 'calendar.protection.activate') as approved:
            approve.click()
        assert approved.value.status == 200
        assert approved.value.request.post_data_json['payload']['acknowledge_unresolved'] is True
        expect(review).to_have_count(0)
        expect(page.locator('#toast-tray .toast', has_text='Change approved.')).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


def test_infeasible_rota_workload_fact_formats_multiday_span_before_acknowledgement(browser, checked_rule_server, h):
    """Multi-day whole-day findings (e.g. calendar-week personal workload) reuse spanLabel cleanly
    without rendering 00:00–00:00."""
    from apps.worker.main import process_one

    duty_type = h.configure('assignment_types', {'name': 'Existing staffing shortage', 'starts_on': '2026-01-01',
        'definition': {'requirements': [{'minimum': 20, 'maximum': 20}]}})['record']
    workspace = h.shift(h.workspace('Weekly workload rota'), typ=duty_type['id'], people=[])['workspace']
    first = h.shift(workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00')
    workspace = h.shift(first['workspace'], start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00')['workspace']
    fact = h.command('coordinator', 'person.workload.propose', workload(h, 1, person_id=h.seed['people'][0]))['fact']
    job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'fact_changes': [{'fact_id': fact['id'], 'expected_revision': fact['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)

    context, page = themed(browser, checked_rule_server, 'approver', 1440, 'dark')
    try:
        expect(page.locator('html')).to_have_attribute('data-theme', 'dark')
        navigate(page, f'requests?open={fact["id"]}')
        side = page.get_by_role('region', name='Personal workload')
        side.get_by_role('button', name='Approve', exact=True).click()
        review = page.get_by_role('dialog', name='Review Personal workload', exact=True)
        summary = review.locator('.review-fact-summary')
        expect(summary).to_be_visible()
        expect(summary.locator('h3')).to_contain_text('New mandatory findings on Weekly workload rota')
        expect(summary).to_contain_text('The 1 new mandatory problem below shows what this change breaks on the saved assignments.')
        expect(summary).not_to_contain_text('did not compare saved assignments')
        expect(summary).not_to_contain_text('Problems from stored check')
        expect(summary).to_contain_text('INFEASIBLE')
        expect(summary.locator('.review-findings')).to_contain_text(re.compile(r'\d+–\d+ Oct 2026'))
        expect(summary.locator('.review-findings')).not_to_contain_text('00:00–00:00')
    finally:
        context.close()


@pytest.mark.parametrize('proposed_solver_status,theme', [
    ('INFEASIBLE', 'light'),
    ('UNKNOWN', 'dark'),
], ids=['infeasible-light', 'unknown-dark'])
def test_infeasible_rota_fact_approval_zero_saved_findings_shows_positive_comparison_and_requires_ack(
    browser, checked_rule_server, h, monkeypatch, proposed_solver_status, theme,
):
    """A fresh unresolved fact check with zero new mandatory findings on saved assignments trusts the
    authoritative empty server comparison, shows positive zero-findings wording (not legacy fallback),
    enforces acknowledgement, and clears stale checks before approval."""
    from uuid import uuid4
    from apps.worker.main import process_one
    from packages.domain import feasibility

    duty_type = h.configure('assignment_types', {'name': 'Existing staffing shortage', 'starts_on': '2026-01-01',
        'definition': {'requirements': [{'minimum': 20, 'maximum': 20}]}})['record']
    workspace = h.shift(h.workspace('Zero-finding shortage rota'), typ=duty_type['id'], people=[])['workspace']
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                        people=[h.seed['people'][0]])['workspace']
    fact = h.command('coordinator', 'calendar.protection.propose', {
        'kind': 'protected_time', 'catalogue_id': 'protected_time', 'person_id': h.seed['people'][1],
        'line': {'id': str(uuid4()), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}},
        'reason': 'Synthetic protection for an unassigned clinician on an infeasible rota',
    })['fact']

    if proposed_solver_status == 'UNKNOWN':
        generate = feasibility.generate

        def proposed_timeout(data, *args, **kwargs):
            if any(row['id'] == fact['id'] for row in data['scheduling_facts']):
                return {'status': 'unknown_time_limit', 'solver_status': 'UNKNOWN'}
            return generate(data, *args, **kwargs)

        monkeypatch.setattr(feasibility, 'generate', proposed_timeout)

    job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'fact_changes': [{'fact_id': fact['id'], 'expected_revision': fact['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    checked = h.get('approver', '/api/jobs/' + job['id'])['job']
    result = checked['result']
    assert result['saved_assignments_compared'] is True
    assert result['new_or_worse_findings'] == []
    assert 'findings' not in result['checks']['baseline'] and 'findings' not in result['checks']['proposed']
    assert result['checks']['proposed']['solver_status'] == proposed_solver_status
    assert not result['full_feasibility_established']

    context, page = themed(browser, checked_rule_server, 'approver', 1440, theme)
    try:
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        expect(page.locator('html')).to_have_attribute('data-theme', theme)
        navigate(page, f'requests?open={fact["id"]}')
        side = page.get_by_role('region', name='Calendar protection')
        side.get_by_role('button', name='Approve', exact=True).click()
        review = page.get_by_role('dialog', name='Review Calendar protection', exact=True)
        summary = review.locator('.review-fact-summary')
        expect(summary).to_be_visible()
        expect(summary.locator('h3')).to_have_text('Feasibility check on Zero-finding shortage rota')
        expect(summary).to_contain_text(proposed_solver_status)
        expect(summary).to_contain_text('No new mandatory problems were found on the saved assignments')
        expect(summary).not_to_contain_text('did not compare saved assignments')
        expect(summary).not_to_contain_text('Problems from stored check')
        expect(summary.locator('.review-findings')).to_have_count(0)
        expect(review.locator('table .review-result.ok')).to_have_count(0)

        review.get_by_label('Use completed checks for approval', exact=True).check()
        acknowledgement = review.get_by_label(
            'Activate even though some affected rotas are not checked or still have problems.', exact=True)
        expect(acknowledgement).to_be_visible()
        expect(acknowledgement).not_to_be_checked()
        review.get_by_label('Reason', exact=True).fill('Independent approval with zero saved-assignment findings')
        approve = review.get_by_role('button', name='Approve', exact=True)
        with page.expect_response(lambda r: r.url.endswith('/api/commands')
                                  and r.request.post_data_json['kind'] == 'calendar.protection.activate') as refused:
            approve.click()
        assert refused.value.status == 409
        assert refused.value.json()['error']['code'] == 'RULE_CHECK_UNRESOLVED'

        # Editing the rota invalidates the check and requires a fresh check before approval.
        h.shift(workspace, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00',
                people=[h.seed['people'][0]])
        review.get_by_role('button', name='Refresh checks', exact=True).click()
        expect(review.get_by_text('Inputs changed — check again', exact=True)).to_be_visible()
        expect(approve).to_be_enabled()
        expect(review.get_by_label('Use completed checks for approval', exact=True)).not_to_be_visible()
        review.get_by_role('button', name='Check rota', exact=True).click()
        expect(review.get_by_text('Waiting to check', exact=True)).to_be_visible()
        assert process_one(h.app.state.engine)
        review.get_by_role('button', name='Refresh checks', exact=True).click()
        expect(summary).to_contain_text('No new mandatory problems were found on the saved assignments')
        review.get_by_label('Use completed checks for approval', exact=True).check()
        expect(acknowledgement).not_to_be_checked()
        acknowledgement.check()
        with page.expect_response(lambda r: r.url.endswith('/api/commands')
                                  and r.request.post_data_json['kind'] == 'calendar.protection.activate') as approved:
            approve.click()
        assert approved.value.status == 200
        assert approved.value.request.post_data_json['payload']['acknowledge_unresolved'] is True
        assert not errors, errors
    finally:
        context.close()


@pytest.mark.parametrize('legacy_shape', ['missing-comparison', 'empty-without-saved-eval', 'explicit-false-with-phase-findings'])
def test_older_stored_unresolved_fact_check_result_preserves_unresolved_state(browser, checked_rule_server, h, legacy_shape):
    """Older stored fact-check results without saved-assignment comparison (or with an explicit false marker)
    still show unresolved feasibility, preserve valid older diagnostic evidence, never claim saved assignments
    had zero findings, and require acknowledgement."""
    from uuid import uuid4
    from apps.api.serialization import job_result_projection
    from apps.worker.main import process_one

    duty_type = h.configure('assignment_types', {'name': 'Legacy shortage', 'starts_on': '2026-01-01',
        'definition': {'requirements': [{'minimum': 20, 'maximum': 20}]}})['record']
    workspace = h.shift(h.workspace('Legacy shortage rota'), typ=duty_type['id'], people=[])['workspace']
    fact = h.command('coordinator', 'calendar.protection.propose', {
        'kind': 'protected_time', 'catalogue_id': 'protected_time', 'person_id': h.seed['people'][0],
        'line': {'id': str(uuid4()), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}},
        'reason': 'Synthetic legacy receipt check',
    })['fact']
    job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'fact_changes': [{'fact_id': fact['id'], 'expected_revision': fact['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    stored = h.get('approver', '/api/jobs/' + job['id'])['job']['result']
    legacy = dict(stored)
    legacy.pop('saved_assignments_compared', None)
    legacy['checks'] = {phase: {k: v for k, v in check.items() if k != 'findings'}
                        for phase, check in stored['checks'].items()}
    if legacy_shape == 'missing-comparison':
        legacy.pop('new_or_worse_findings', None)
        legacy.pop('comparison_complete', None)
        legacy.pop('unchanged_existing_count', None)
    else:
        if legacy_shape == 'explicit-false-with-phase-findings':
            legacy['saved_assignments_compared'] = False
        legacy['new_or_worse_findings'] = []
        legacy['comparison_complete'] = False
        # Even when diagnostics match so diff.added is empty, an empty legacy new_or_worse_findings
        # without saved_assignments_compared (or with explicit False) must not claim zero problems.
        legacy['checks']['proposed']['diagnostics'] = list(legacy['checks']['baseline'].get('diagnostics') or [])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        payload = db.get(m.JobFeasibilityResult, (job['id'], row.attempts))
        if payload is not None:
            db.delete(payload)
        row.result = legacy
        row.result_summary = job_result_projection('feasibility', legacy)

    context, page = themed(browser, checked_rule_server, 'approver', 1440, 'light')
    try:
        if legacy_shape == 'explicit-false-with-phase-findings':
            # Verify explicit saved_assignments_compared=false wins even if phase findings arrays are present.
            def inject_phase_findings(body):
                for phase in ('baseline', 'proposed'):
                    body['job']['result']['checks'][phase]['findings'] = []
                return body

            path = '/api/jobs/' + job['id']
            page.route('**' + path, h.route_json('approver', path, inject_phase_findings))
        expect(page.locator('html')).to_have_attribute('data-theme', 'light')
        navigate(page, f'requests?open={fact["id"]}')
        side = page.get_by_role('region', name='Calendar protection')
        side.get_by_role('button', name='Approve', exact=True).click()
        review = page.get_by_role('dialog', name='Review Calendar protection', exact=True)
        summary = review.locator('.review-fact-summary')
        expect(review.locator('table .review-result')).to_contain_text(['Feasibility unresolved'])
        expect(review.locator('table .review-result.ok')).to_have_count(0)
        expect(summary).to_contain_text('did not compare saved assignments')
        if legacy_shape == 'missing-comparison':
            expect(summary.locator('h3')).to_have_text('Problems from stored check on Legacy shortage rota (1)')
            expect(summary.locator('.review-findings')).to_contain_text('Legacy shortage')
        else:
            expect(summary.locator('h3')).to_have_text('Feasibility check on Legacy shortage rota')
            expect(summary.locator('.review-findings')).to_have_count(0)
        expect(review).not_to_contain_text('No new mandatory problems were found on the saved assignments')
        expect(review).not_to_contain_text('No new problems from this rule')
        review.get_by_label('Use completed checks for approval', exact=True).check()
        expect(review.get_by_label(
            'Activate even though some affected rotas are not checked or still have problems.',
            exact=True)).to_be_visible()
    finally:
        context.close()

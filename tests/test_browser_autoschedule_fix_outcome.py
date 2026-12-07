"""The auto-schedule result in Fix-list terms (mockups A3/A4; owner decisions D1, D3, D9): better or worse in must-fix
causes, a proven clash of two rules with only the governed choices the server offers (never a cap change for a safety
kind), and a proposal the rota changed under, checked again, applying only what still fits.

The backend contracts (maintenance fix_list_before/after, maintenance conflict, maintenance currency/reconciliation) are injected into the
job read as their contracts describe them, so the rendering is checked before those branches are merged."""
import json
import re
import uuid
from urllib.parse import parse_qs, urlsplit
import pytest
from playwright.sync_api import expect
from apps.api import live
from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, route_fetch
from .test_browser_autoschedule_review import _open, _run, FOUR, DESKTOP
from .browser_acceptance_support import shot

pytestmark = pytest.mark.browser
SUMMARY = {'checked_at': '2026-11-02T09:00:00Z', 'places_filled': 509, 'places_total': 516, 'could': 5}
CLASH_CAUSE = {'id': 'cause-clash', 'level': 'must', 'checks': 20, 'sentence': 'Weekend Urgent Care needs more seniors than the caps allow',
               'meta': '7 places open · rules clash', 'action': {'kind': 'clash', 'scope': {}}, 'evidence': None, 'score_gain': None,
               'rule_lines': [], 'finding_keys': [], 'acknowledgeable': False}
RULES = [{'kind': 'policy', 'rule_id': 'rule-kind', 'revision': 1, 'name': 'People of a kind per session', 'line': 6, 'slot': 'minimum',
          'rule_kind': 'requirement', 'safety': True, 'person_ids': [], 'session_ids': [], 'starts_on': '2026-12-04', 'ends_on': '2026-12-19'},
         {'kind': 'policy', 'rule_id': 'rule-cap', 'revision': 1, 'name': 'Duties per period', 'line': 30, 'slot': 'maximum',
          'rule_kind': 'block_quota', 'safety': False, 'person_ids': ['p1'], 'session_ids': [], 'starts_on': '2026-12-01', 'ends_on': '2026-12-31'}]
CONFLICT = {'strict_status': 'INFEASIBLE', 'explanation_status': 'INFEASIBLE', 'proven': True, 'code': 'CONFLICTING_REQUIREMENTS',
            'message': 'These requirements cannot all be met.', 'requirements': RULES,
            'causes': [{'key': 'k', 'message': 'These requirements cannot all be met.', 'requirements': RULES,
                        'evidence': {'required_places': 24, 'maximum_possible': 23, 'complete': True,
                                     'message': '12 weekend shifts need 24 senior places; at 2 each, 23 are possible.'},
                        'decisions': [{'kind': 'open_rule', 'rule_id': 'rule-kind', 'line': 6},
                                      {'kind': 'open_rule', 'rule_id': 'rule-cap', 'line': 30},
                                      {'kind': 'propose_cap_change', 'rule_id': 'rule-cap', 'line_id': 'line-31', 'line': 30, 'slot': 'maximum', 'person_ids': ['p1'],
                                       'starts_on': '2026-12-01', 'ends_on': '2026-12-31', 'requires_approval': True},
                                      # never offered: the server must not send it for a safety kind, and the client refuses it too (D7)
                                      {'kind': 'propose_cap_change', 'rule_id': 'rule-kind', 'line': 6, 'person_ids': ['p1'], 'requires_approval': True},
                                      {'kind': 'review_eligibility', 'person_ids': ['p1', 'p2'], 'session_ids': ['s1']}]}]}


def _inject(page, extra):
    """Every single-job read carries `extra(job)` merged in (the contract fields the backend branches add)."""
    def edit(route):
        reply = route_fetch(route)
        body = reply.json()
        job = body.get('job') or {}
        if job.get('kind') == 'generation' and job.get('result'):
            extra(job)
        route.fulfill(response=reply, body=json.dumps(body))
    page.route(re.compile(r'/api/jobs/[^/?]+$'), edit)


def _workspace(h, name):
    w = h.shift(h.workspace(name), start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    return h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[])['workspace']


def test_receipt_labels_the_incomplete_proposal_separately_from_the_solved_model(browser, live_server, h):
    w = _workspace(h, 'Proposal receipt')
    context, page, panel = _open(browser, live_server, h, w, DESKTOP, 'light')
    try:
        _inject(page, lambda job: job['result'].update(
            solver_status='OPTIMAL', search_stop={'reason': 'model_proven'},
            generation_outcome={'status': 'UNKNOWN', 'candidate': 'with_gaps', 'optimality_proven': False}))
        _run(page, h, panel)
        receipt = panel.locator('.solver-receipt')
        expect(receipt).to_contain_text('Solver status: UNKNOWN')
        expect(receipt).not_to_contain_text('Proposal status:')
        expect(receipt).to_contain_text('Stop reason: search finished, then the checks changed the proposal')
        expect(receipt).not_to_contain_text('proven best')
        expect(receipt.get_by_role('button', name='About Solver status')).to_have_attribute(
            'data-tip', re.compile('model ended OPTIMAL'))
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('view,scheme', FOUR)
def test_a_better_run_says_causes_cleared_and_what_is_still_to_fix(browser, live_server, h, view, scheme):
    w = _workspace(h, 'FM better run')
    context, page, panel = _open(browser, live_server, h, w, view, scheme)
    try:
        _inject(page, lambda job: job['result'].update(
            fix_list_before={'summary': {**SUMMARY, 'must': 3, 'places_open': 7}},
            fix_list_after={'summary': {**SUMMARY, 'must': 1, 'places_open': 7}, 'causes': [CLASH_CAUSE]},
            open_places_before=7, open_places_after=7))
        _run(page, h, panel)
        review = panel.get_by_role('region', name='Review')
        expect(review.get_by_role('status').first).to_have_text(re.compile(r'^Better: 2 of 3 must-fix causes cleared.*Still to fix: Weekend Urgent Care needs more seniors'), timeout=15000)
        stats = review.get_by_role('group', name='Result')
        expect(stats.locator('.auto-stat').filter(has_text='Must fix')).to_have_text(re.compile(r'Must fix\s*1\s*−2 from 3'))
        expect(stats.locator('.auto-stat').filter(has_text='Open places')).to_contain_text('±0')
        expect(stats).not_to_contain_text('Blocking')
        still = review.get_by_role('region', name='Still to fix')
        expect(still.get_by_role('button', name='See the clash', exact=True)).to_be_visible()
        expect(panel.locator('.auto-foot .button.primary')).to_have_text('Apply 2 changes')  # one primary
        shot(page, f"fe-a-a3-better-{view['width']}-{scheme}")
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_a_worse_run_makes_discard_the_primary(browser, live_server, h):
    w = _workspace(h, 'FM worse run')
    context, page, panel = _open(browser, live_server, h, w, DESKTOP, 'light')
    try:
        _inject(page, lambda job: job['result'].update(
            fix_list_before={'summary': {**SUMMARY, 'must': 3, 'places_open': 7}},
            fix_list_after={'summary': {**SUMMARY, 'must': 4, 'places_open': 8}, 'causes': []},
            open_places_before=7, open_places_after=8))
        _run(page, h, panel)
        review = panel.get_by_role('region', name='Review')
        expect(review.get_by_role('status').first).to_contain_text('Worse: 1 new must-fix cause', timeout=15000)
        expect(panel.locator('.auto-foot .button.primary')).to_have_text('Discard')
        expect(panel.get_by_role('button', name='Apply 2 changes', exact=True)).not_to_have_class(re.compile(r'\bprimary\b'))
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def _clash(people):
    """CONFLICT with real people: two cap decisions (one per person) and the people whose eligibility can be reviewed."""
    a, b = people[:2]
    conflict = json.loads(json.dumps(CONFLICT))
    decisions = conflict['causes'][0]['decisions']
    for d in decisions:
        d['person_ids'] = [a if x == 'p1' else b for x in d.get('person_ids', [])]
    cap = next(d for d in decisions if d['kind'] == 'propose_cap_change' and d['rule_id'] == 'rule-cap')
    decisions.append({**cap, 'person_ids': [b]})
    next(d for d in decisions if d['kind'] == 'review_eligibility')['person_ids'] = [a, b]
    return conflict


@pytest.mark.parametrize('view,scheme', FOUR)
def test_a_clash_relaxes_the_cap_for_this_rota_inline_with_its_effect(browser, live_server, h, view, scheme):
    """R4 (D1, D3, D7, D16): the non-safety cap is relaxed for this rota inline, people ranked by fit, a required reason
    and the effect shown before anything applies; no "Keep the gaps and submit" for a safety rule, said once why."""
    w = _workspace(h, 'FM clash run')
    a, b = h.seed['people'][:2]
    conflict = _clash([a, b])
    context, page, panel = _open(browser, live_server, h, w, view, scheme)
    seeds = []

    def seed(route):
        sent = json.loads(route.request.post_data)
        seeds.append(sent)
        route.fulfill(json={'scope': 'rota', 'needs_approval': False, 'adjustment': {'policy_id': 'rule-cap', 'line_id': 'line-31', 'number': 'max',
            'person_id': sent['person_id'], 'starts_on': '2026-12-01', 'ends_on': '2027-01-01', 'mode': 'set', 'amount': 2}})

    def effect(route):  # maintenance adjustment-effect: nothing saved; with fit_person_ids, the server's ranking
        sent = json.loads(route.request.post_data)
        fit = [{'person_id': b, 'display_name': 'B', 'eligible_open_places': 3, 'shift_ids': [], 'cleared_checks': 20, 'new_must_checks': 0},
               {'person_id': a, 'display_name': 'A', 'eligible_open_places': 2, 'shift_ids': [], 'cleared_checks': 20, 'new_must_checks': 0}]
        route.fulfill(json={'revision': w['revision'], 'preview': True, 'committed': False,
            'effect': {'status': 'ready', 'clears': 20, 'adds': 0, 'effect': 'clears', 'summary': ''},
            **({'ranked_fit': {'candidates': fit, 'excluded': [], 'complete': True, 'optimal': False, 'basis': ''}} if sent.get('fit_person_ids') else {})})
    try:
        page.route(re.compile(r'/api/policies/[^/]+/relax$'), seed)
        page.route(re.compile(r'/api/workspaces/[^/]+/adjustment-effect$'), effect)
        # A proven clash leaves places open: its candidate has gaps (isClash reads a valid candidate as no clash).
        _inject(page, lambda job: job['result'].update(conflict=conflict, status='candidate_with_gaps',
            validation={**job['result']['validation'], 'valid': False, 'error_count': CLASH_CAUSE['checks']},
            generation_outcome={'status': 'INFEASIBLE', 'candidate': 'with_gaps', 'strict_status': 'INFEASIBLE', 'optimality_proven': False},
            fix_list_before={'summary': {**SUMMARY, 'must': 3, 'places_open': 7}},
            fix_list_after={'summary': {**SUMMARY, 'must': 1, 'places_open': 7}, 'causes': [CLASH_CAUSE]},
            open_places_before=7, open_places_after=7))
        _run(page, h, panel)
        review = panel.get_by_role('region', name='Review')
        expect(review.get_by_role('status').first).to_have_text(re.compile(r'^Two rules can’t both be met.*7 places stay open'), timeout=15000)
        clash = review.get_by_role('region', name='Clash')
        expect(clash.locator('.clash-rule')).to_have_count(2)
        expect(clash.locator('.clash-rule').first).to_contain_text('line 7')  # zero-based line 6, said as people count
        # Each date stays whole inside its card, wrapping only between dates (#2270; WCAG 2.2 SC 1.4.10).
        expect(clash.locator('.clash-dates').first).to_have_text('Fri 4 Dec 2026 – Sat 19 Dec 2026')
        cut = clash.evaluate("""c=>[...c.querySelectorAll('.clash-dates>span')].filter(d=>{const r=d.getBoundingClientRect(),
            card=d.closest('.clash-rule').getBoundingClientRect();return r.right>card.right+0.5||r.left<card.left-0.5;}).length""")
        assert cut == 0
        expect(clash).to_contain_text('24 places needed, 23 possible.')
        relax = clash.locator('li.relax')
        expect(relax).to_have_count(1)  # the non-safety maximum only (D7): never the safety rule
        expect(relax).to_contain_text('≤ 3 instead of ≤ 2 for one person')
        radios = relax.get_by_role('radio')
        expect(radios).to_have_count(2)
        expect(radios.first).to_be_checked()  # best fit first
        expect(relax.locator('.relax-person').first).to_contain_text('3 open places they can take · clears 20')
        effect = relax.get_by_role('status')
        expect(effect).to_have_text('Clears 20 checks · no new must fix · approved with the rota')
        go = relax.get_by_role('button', name='Relax for this rota', exact=True)
        expect(go).to_be_disabled()  # a reason is required
        relax.get_by_label('Reason').fill('One extra weekend covers December’s 24 senior places.')
        expect(go).to_be_enabled()
        expect(clash.get_by_role('button', name='Open People', exact=True)).to_be_visible()  # the server's review_eligibility people
        expect(clash).to_contain_text('A permanent change goes through approval')
        expect(clash).not_to_contain_text('Keep the')  # minimum cover is a safety kind (D3)
        expect(clash.locator('.clash-safety')).to_have_text('People of a kind per session is a safety rule, so these places can’t be submitted open.')
        expect(panel).not_to_contain_text('Pending owner decision')
        expect(review.get_by_role('group', name='Result').locator('.auto-stat').filter(has_text='Changes')).to_be_visible()
        shot(page, f"fe-a-r4-clash-relax-{view['width']}-{scheme}")
        if view['width'] > 400 and scheme == 'light':
            assert seeds[-1]['person_id'] == b and seeds[-1]['binding_line_id'] == 'line-31'
            go.click()
            # A relax is a draft edit: the waiting proposal asks first, as every draft edit does.
            with page.expect_request(lambda r: r.method == 'POST' and '/api/commands' in r.url) as sent:
                page.get_by_role('dialog', name='Edit the draft now?').get_by_role('button', name='Edit anyway', exact=True).click()
            body = json.loads(sent.value.post_data)
            payload = body.get('payload', body)
            assert body.get('kind') == 'workspace.rule_adjust'
            assert payload == {'policy_id': 'rule-cap', 'line_id': 'line-31', 'number': 'max', 'person_id': b, 'starts_on': '2026-12-01',
                               'ends_on': '2027-01-01', 'mode': 'set', 'amount': 3, 'reason': 'One extra weekend covers December’s 24 senior places.'}
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('view,scheme', FOUR)
def test_inputs_changed_during_the_run_applies_what_still_fits(browser, live_server, h, view, scheme):
    w = _workspace(h, 'FM changed run')
    person = h.seed['people'][0]

    def changed(job):
        job['currency'] = 'revalidation_required'
        additions = job['result'].get('additions') or []
        job['reconciliation'] = {'status': 'partial', 'addition_indexes': [0], 'removal_indexes': [],
            'conflicting_placements': [{'shift_id': additions[1]['shift_id'], 'addition_indexes': [1], 'removal_indexes': [], 'code': 'MANDATORY_CONFLICT', 'findings': []}],
            'changed_facts': [{'kind': 'wish', 'change': 'added', 'person_id': person, 'person_name': 'Felix Parker',
                               'starts_on': '2026-10-06', 'ends_on': '2026-10-06', 'actor': {'id': 'x', 'display_name': 'Felix Parker'}}],
            'changed_fact_count': 1}
    context, page, panel = _open(browser, live_server, h, w, view, scheme)
    try:
        _inject(page, changed)
        _run(page, h, panel)
        review = panel.get_by_role('region', name='Review')
        expect(review.get_by_role('status').first).to_have_text(re.compile(r'^The rota changed during the run'), timeout=15000)
        expect(review.get_by_role('list', name='What changed')).to_have_text('Felix Parker added a wish: Tue 6 Oct 2026')
        expect(review).to_contain_text('1 of 2 changes still fit')
        expect(review).to_contain_text('1 is left out')
        expect(review).not_to_contain_text('Ready to apply')  # one outcome: what still fits, never the stale proposal's
        expect(panel.get_by_role('button', name='Run again with the changes', exact=True)).to_be_visible()
        apply = panel.locator('.auto-foot .button.primary')
        expect(apply).to_have_text('Apply 1 change')
        shot(page, f"fe-a-a4-changed-{view['width']}-{scheme}")
        if view['width'] > 400 and scheme == 'light':
            with page.expect_request(lambda r: r.method == 'POST' and '/api/commands' in r.url) as sent:
                apply.click()
            payload = json.loads(sent.value.post_data)
            body = payload.get('payload', payload)
            assert body['addition_indexes'] == [0] and body['removal_indexes'] == []
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


# The inbox signal must cross from the test process to the live server process.
@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_finished_runs_message_is_skipped_while_its_rotas_panel_is_open(browser, live_server, h):
    w, other = _workspace(h, 'Run message rota'), _workspace(h, 'Run message other rota')
    recipient = h.get('coordinator', '/api/me')['identity_id']
    same_rota_title = 'Conflicting requirements for the open rota'
    other_rota_title = 'Auto-schedule found conflicting requirements'
    context, page, panel = _open(browser, live_server, h, w, DESKTOP, 'dark')
    try:
        # Opening the inbox sets the unread baseline even if the stream's first pulse has not arrived.
        bell = page.locator('.topbar .bell')
        bell.click()
        menu = page.locator('.note-pop')
        expect(menu.get_by_role('button', name='Open inbox', exact=True)).to_be_visible()
        bell.click()
        expect(menu).to_be_hidden()
        expect(panel).to_be_visible()
        toasts = page.locator('#toast-tray .toast')
        for workspace, title, said in ((w, same_rota_title, 0), (other, other_rota_title, 1)):
            # Wait for the rise's full notification read (the badge's reads carry a query) before testing for an absent toast.
            with page.expect_request_finished(
                    lambda r: urlsplit(r.url).path == '/api/notifications' and not urlsplit(r.url).query) as read:
                with transaction(h.app.state.engine, write=True) as db:
                    event = m.Outbox(department_id=h.seed['department_id'], event_key=str(uuid.uuid4()), kind='generation_finished',
                                     payload={'job_id': str(uuid.uuid4()), 'workspace_id': workspace['id'], 'outcome': 'infeasible'},
                                     state='available_in_app', next_attempt_at=m.now())
                    db.add(event)
                    db.flush()
                    db.add(m.Notification(outbox_id=event.id, identity_id=recipient, title=title,
                                          message='Open Auto-schedule to review the run.'))
                    live.signal(db, event.department_id, scope='inbox', id=event.id)
            reply = read.value.response()
            assert reply and reply.ok
            assert reply.json()['notifications'][0]['link']['workspace_id'] == workspace['id']
            page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
            expect(toasts.filter(has_text=title)).to_have_count(said)
        expect(toasts.filter(has_text=other_rota_title).get_by_role('button', name='Open inbox', exact=True)).to_be_visible()
        expect(toasts.filter(has_text=same_rota_title)).to_have_count(0)
        expect(panel).to_be_visible()
    finally:
        context.close()


def test_reconciliation_receipt_remaining_counts_open_docked_paged_lists_and_retry_errors(browser, live_server, h):
    """Remaining changed-fact (>8) and omitted-placement (>3) counts open docked paged lists with the
    shared collection toolbar, reach every item across pages via /api/jobs/{id}/reconciliation, and show readFailed +
    Retry on network failure."""
    w = _workspace(h, 'FM paged receipt')
    person = h.seed['people'][0]
    all_facts = [{
        'kind': 'wish' if i % 2 == 0 else 'availability',
        'id': f'fact-{i:02d}',
        'change': 'added' if i % 3 else 'changed',
        'person_id': person,
        'person_name': 'Felix Parker',
        'description': f'Changed fact item {i:02d}',
        'starts_on': '2026-10-06',
        'ends_on': '2026-10-06',
        'actor': {'id': 'actor-1', 'display_name': 'Felix Parker'},
    } for i in range(1, 31)]
    conflicts_box = []
    requests_seen = []
    fail_once = {'conflicting_placements': True}

    def inject_receipt(job):
        job['currency'] = 'revalidation_required'
        additions = job['result'].get('additions') or []
        shift_id = additions[1]['shift_id'] if len(additions) > 1 else additions[0]['shift_id']
        conflicts = [{
            'bundle_id': f'bundle-{i:02d}',
            'shift_id': shift_id,
            'person_ids': [person],
            'addition_indexes': [1] if len(additions) > 1 else [0],
            'removal_indexes': [],
            'code': 'MANDATORY_CONFLICT' if i % 2 else 'CONTENT_CONFLICT',
            'findings': [{'message': f'Omitted placement detail {i:02d}'}],
        } for i in range(1, 29)]
        conflicts_box[:] = conflicts
        job['reconciliation'] = {
            'id': 'rec-paged-1',
            'status': 'partial',
            'addition_indexes': [0],
            'removal_indexes': [],
            'changed_facts': all_facts[:30],
            'changed_fact_count': len(all_facts),
            'conflicting_placements': conflicts[:28],
            'conflicting_placement_count': len(conflicts),
        }

    def serve_reconciliation(route):
        parsed = urlsplit(route.request.url)
        qs = parse_qs(parsed.query)
        section = (qs.get('section') or ['changed_facts'])[0]
        offset = int((qs.get('offset') or ['0'])[0])
        limit = int((qs.get('limit') or ['100'])[0])
        requests_seen.append((section, offset, limit))
        if fail_once.get(section):
            fail_once[section] = False
            route.fulfill(status=500, content_type='application/json',
                          body=json.dumps({'error': {'code': 'INTERNAL_ERROR', 'message': 'Temporary failure.'}}))
            return
        source = all_facts if section == 'changed_facts' else conflicts_box
        rows = source[offset:offset + limit]
        route.fulfill(json={
            'receipt_id': 'rec-paged-1',
            section: rows,
            'total': len(source),
            'offset': offset,
            'limit': limit,
            'has_more': offset + limit < len(source),
        })

    context, page, panel = _open(browser, live_server, h, w, DESKTOP, 'light')
    try:
        _inject(page, inject_receipt)
        page.route(re.compile(r'/api/jobs/[^/?]+/reconciliation(?:\?|$)'), serve_reconciliation)
        _run(page, h, panel)
        review = panel.get_by_role('region', name='Review')
        expect(review.get_by_role('list', name='What changed').get_by_role('listitem')).to_have_count(8, timeout=15000)

        more_facts = review.get_by_role('button', name='Show 22 more changes', exact=True)
        more_conflicts = review.get_by_role('button', name='Show 25 more omitted placements', exact=True)
        expect(more_facts).to_be_visible()
        expect(more_conflicts).to_be_visible()

        # 1. Changed facts: opens in docked panel (never a modal dialog), uses shared toolbar, pages through all 30.
        more_facts.click()
        expect(page.locator('dialog[open]')).to_have_count(0)
        dock = page.locator('.dock-panel')
        expect(dock).to_be_visible()
        expect(dock.get_by_role('heading', name='What changed since this run', exact=True)).to_be_visible()
        expect(dock.locator('.dt-toolbar')).to_be_visible()
        expect(dock.locator('.dt-pager')).to_contain_text('1–25 of 30')
        seen_facts = set()
        for row_text in dock.locator('tbody tr').all_text_contents():
            for match in re.findall(r'Changed fact item \d{2}', row_text):
                seen_facts.add(match)
        assert len(seen_facts) == 25

        # Shared toolbar search filters the current page and Show all restores it.
        search = dock.get_by_role('searchbox', name='Search changes')
        search.fill('Changed fact item 19')
        expect(dock.locator('tbody tr')).to_have_count(1)
        expect(dock.locator('tbody tr').first).to_contain_text('Changed fact item 19')
        dock.get_by_role('button', name='Show all', exact=True).click()
        expect(dock.locator('tbody tr')).to_have_count(25)

        dock.get_by_role('button', name='Next', exact=True).click()
        expect(dock.locator('.dt-pager')).to_contain_text('26–30 of 30')
        expect(dock.get_by_role('button', name='Next', exact=True)).to_be_disabled()
        for row_text in dock.locator('tbody tr').all_text_contents():
            for match in re.findall(r'Changed fact item \d{2}', row_text):
                seen_facts.add(match)
        assert seen_facts == {f'Changed fact item {i:02d}' for i in range(1, 31)}

        # Back returns to the Auto-schedule panel.
        dock.get_by_role('button', name='Back to Auto-schedule', exact=True).click()
        expect(panel).to_be_visible()

        # 2. Omitted placements: shows readFailed + Retry on error, then pages through all 28 items.
        more_conflicts.click()
        dock = page.locator('.dock-panel')
        expect(dock.get_by_role('heading', name='Omitted placements', exact=True)).to_be_visible()
        expect(dock.locator('.read-failed')).to_be_visible()
        expect(dock.locator('.read-failed')).to_contain_text('Couldn’t load the omitted placements.')
        dock.locator('.read-failed').get_by_role('button', name='Retry', exact=True).click()
        expect(dock.locator('.dt-pager')).to_contain_text('1–25 of 28')
        seen_conflicts = set()
        for row_text in dock.locator('tbody tr').all_text_contents():
            for match in re.findall(r'Omitted placement detail \d{2}', row_text):
                seen_conflicts.add(match)
        assert len(seen_conflicts) == 25

        dock.get_by_role('button', name='Next', exact=True).click()
        expect(dock.locator('.dt-pager')).to_contain_text('26–28 of 28')
        for row_text in dock.locator('tbody tr').all_text_contents():
            for match in re.findall(r'Omitted placement detail \d{2}', row_text):
                seen_conflicts.add(match)
        assert seen_conflicts == {f'Omitted placement detail {i:02d}' for i in range(1, 29)}
        assert ('changed_facts', 0, 25) in requests_seen and ('changed_facts', 25, 25) in requests_seen
        assert ('conflicting_placements', 0, 25) in requests_seen and ('conflicting_placements', 25, 25) in requests_seen
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_pre_apply_drifted_proposal_opens_paged_input_changes_in_docked_panel(browser, live_server, h):
    """Pre-Apply drifted proposals (no stored reconciliation receipt yet) open paged input changes via
    /api/jobs/{id}/input-changes in the docked panel, with readFailed + Retry recovery."""
    w = _workspace(h, 'FM pre-apply changes')
    person = h.seed['people'][0]
    changes = [{
        'kind': 'wish',
        'id': f'pre-{i:02d}',
        'change': 'added',
        'person_id': person,
        'person_name': 'Felix Parker',
        'description': f'Pre-apply change {i:02d}',
        'starts_on': '2026-10-06',
        'ends_on': '2026-10-06',
        'actor': {'id': 'actor-1', 'display_name': 'Felix Parker'},
    } for i in range(1, 29)]
    calls = []
    fail_first = {'fail': True}

    def serve_input_changes(route):
        qs = parse_qs(urlsplit(route.request.url).query)
        offset = int((qs.get('offset') or ['0'])[0])
        limit = int((qs.get('limit') or ['100'])[0])
        calls.append((offset, limit))
        if fail_first['fail']:
            fail_first['fail'] = False
            route.fulfill(status=500, content_type='application/json',
                          body=json.dumps({'error': {'code': 'INTERNAL_ERROR', 'message': 'Temporary failure.'}}))
            return
        rows = changes[offset:offset + limit]
        route.fulfill(json={
            'changes': rows,
            'total': len(changes),
            'offset': offset,
            'limit': limit,
            'has_more': offset + limit < len(changes),
            'current_fingerprint': 'fp-current',
            'attribution_complete': True,
        })

    context, page, panel = _open(browser, live_server, h, w, DESKTOP, 'light')
    try:
        _inject(page, lambda job: job.update(currency='revalidation_required', reconciliation=None))
        page.route(re.compile(r'/api/jobs/[^/?]+/input-changes(?:\?|$)'), serve_input_changes)
        _run(page, h, panel)
        expect(panel.locator('.auto-stale')).to_have_text(
            'The rota changed since this run · Apply checks it against the current rota first', timeout=15000)
        see = panel.get_by_role('button', name='See what changed', exact=True)
        expect(see).to_be_visible()
        see.click()

        dock = page.locator('.dock-panel')
        expect(dock.get_by_role('heading', name='What changed since this run', exact=True)).to_be_visible()
        expect(dock.locator('.read-failed')).to_contain_text('Couldn’t load the changes.')
        dock.locator('.read-failed').get_by_role('button', name='Retry', exact=True).click()
        expect(dock.locator('.dt-pager')).to_contain_text('1–25 of 28')
        seen = set()
        for row_text in dock.locator('tbody tr').all_text_contents():
            for match in re.findall(r'Pre-apply change \d{2}', row_text):
                seen.add(match)
        dock.get_by_role('button', name='Next', exact=True).click()
        expect(dock.locator('.dt-pager')).to_contain_text('26–28 of 28')
        for row_text in dock.locator('tbody tr').all_text_contents():
            for match in re.findall(r'Pre-apply change \d{2}', row_text):
                seen.add(match)
        assert seen == {f'Pre-apply change {i:02d}' for i in range(1, 29)}
        assert (0, 25) in calls and (25, 25) in calls
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


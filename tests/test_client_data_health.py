"""Data health items render a compact count + title with people behind Show them (no inline name sentences).
Runs the real compiled setup_guide.js and table_view.js modules in Node against the shared fake DOM."""
import json
import subprocess

from tests.test_client_empty_picker_next_steps import PICKER_DOM


def _run(client_modules, body):
    script = (PICKER_DOM
              + f"const CLIENT_DIR={json.dumps(str(client_modules))};const {{pathToFileURL}}=await import('node:url');"
                "const load=f=>import(pathToFileURL(CLIENT_DIR+'/'+f).href);"
              + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_data_health_renders_compact_count_and_title_with_people_behind_show_them(client_modules):
    got = _run(client_modules, r"""
const guide = await load('setup_guide.js');
const tableView = await load('table_view.js');

const unrankedPeople = [
  { id: 'p1', display_name: 'Staff Member 01', active: true, current_category_ids: [] },
  { id: 'p2', display_name: 'Staff Member 02', active: true, current_category_ids: [] },
  { id: 'p3', display_name: 'Staff Member 03', active: true, current_category_ids: [] },
  { id: 'p4', display_name: 'Staff Member 04', active: true, current_category_ids: [] },
];
const rankedEligible = { id: 'p5', display_name: 'Staff Member 05', active: true, current_category_ids: ['cat1'] };
const localCtx = {
  ...ctx,
  me: { organisation: { timezone: 'UTC' } },
  catalogues: {
    location_types: [{ id: 'lt1', active: true }],
    locations: [{ id: 'loc1', active: true }],
    services: [{ id: 'svc1', name: 'Clinic One', calendar_id: 'cal1', active: true }],
    operating_calendars: [{ id: 'cal1', active: true }],
    assignment_types: [{ id: 'at1', active: true }],
    categories: [{ id: 'cat1', name: 'Rank Alpha', active: true }],
    people: [...unrankedPeople, rankedEligible],
    eligibilities: [
      { person_id: 'p1', service_id: 'svc1', starts_on: '2020-01-01', ends_on: null, revoked: false },
      { person_id: 'p2', service_id: 'svc1', starts_on: '2020-01-01', ends_on: null, revoked: false },
      { person_id: 'p5', service_id: 'svc1', starts_on: '2020-01-01', ends_on: null, revoked: false },
    ],
    policies: [
      { id: 'pol1', name: 'Draft Rule 01', status: 'proposed' },
      { id: 'pol2', name: 'Draft Rule 02', status: 'proposed' },
    ],
  },
};
const clashes = [{ short_code: 'CON', ranks: [{ id: 'cat1', name: 'Rank Alpha' }, { id: 'cat2', name: 'Rank Beta' }] }];
const actions = [];
const open = {
  can: () => true,
  catalogue: kind => actions.push({ kind: 'catalogue', target: kind }),
  page: view => actions.push({ kind: 'page', target: view, filters: tableView.tableFilters(view) }),
};

const items = guide.dataHealth(localCtx, open, clashes);
const host = document.createElement('div');
document.body.append(host);
guide.setupGuidePage(host, guide.setupSteps(localCtx, open, 1), items);

const healthList = host.querySelector('.health-list');
const listItems = healthList ? healthList.children.filter(c => c.tagName === 'LI') : [];
const rows = listItems.map(li => {
  const strong = li.querySelector('strong')?.textContent || '';
  const smalls = [...li.querySelectorAll('small')].map(s => s.textContent);
  const btn = li.querySelector('button');
  const hasInlineStyle = [li, ...li.querySelectorAll('*')].some(node => Boolean(node.attrs?.style));
  return { strong, smalls, text: li.textContent, btnLabel: btn?.textContent || '', hasInlineStyle };
});

// Trigger every row's button and record the exact target + queued filters.
for (const li of listItems) {
  li.querySelector('button')?.click();
}

console.log(JSON.stringify({
  items: items.map(({ title, detail, count, fixLabel }) => ({ title, detail: detail ?? null, count, fixLabel })),
  rows,
  actions,
  failures,
}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert [i['title'] for i in got['items']] == [
        'People without a current rank',
        'People not eligible for any clinic',
        'Ranks sharing a short code',
        'Rules waiting for approval',
    ], got['items']

    by_title = {r['strong'].split(' · ', 1)[1]: r for r in got['rows']}

    # People without a current rank: crisp count + title, no inline person names or prose sentence.
    no_rank = by_title['People without a current rank']
    assert no_rank['strong'] == '4 · People without a current rank', no_rank
    assert no_rank['smalls'] == [], no_rank
    assert no_rank['btnLabel'] == 'Show them', no_rank
    assert no_rank['hasInlineStyle'] is False, no_rank
    for forbidden in ('Staff Member 01', 'Staff Member 02', 'Staff Member 03', 'Staff Member 04', 'today', 'required', 'more'):
        assert forbidden not in no_rank['text'], no_rank

    # People not eligible for any clinic: crisp count + title, no inline person names or prose sentence.
    no_clinic = by_title['People not eligible for any clinic']
    assert no_clinic['strong'] == '2 · People not eligible for any clinic', no_clinic
    assert no_clinic['smalls'] == [], no_clinic
    assert no_clinic['btnLabel'] == 'Show them', no_clinic
    assert no_clinic['hasInlineStyle'] is False, no_clinic
    for forbidden in ('Staff Member 03', 'Staff Member 04', 'today', 'add clinic eligibility'):
        assert forbidden not in no_clinic['text'], no_clinic

    # Ranks sharing a short code: compact count + title and clash fact only (no instruction prose).
    clashes_row = by_title['Ranks sharing a short code']
    assert clashes_row['strong'] == '1 · Ranks sharing a short code', clashes_row
    assert clashes_row['smalls'] == ['CON: Rank Alpha, Rank Beta'], clashes_row
    assert 'give each rank its own code' not in clashes_row['text'], clashes_row
    assert clashes_row['btnLabel'] == 'Open ranks', clashes_row
    assert clashes_row['hasInlineStyle'] is False, clashes_row

    # Rules waiting for approval: crisp count + title, no inline rule list or prose sentence.
    waiting_rules = by_title['Rules waiting for approval']
    assert waiting_rules['strong'] == '2 · Rules waiting for approval', waiting_rules
    assert waiting_rules['smalls'] == [], waiting_rules
    assert waiting_rules['btnLabel'] == 'Review rules', waiting_rules
    assert waiting_rules['hasInlineStyle'] is False, waiting_rules
    for forbidden in ('Draft Rule 01', 'Draft Rule 02', 'they do not apply'):
        assert forbidden not in waiting_rules['text'], waiting_rules

    # Clicking Show them / Open ranks / Review rules opens each destination with the exact People filters.
    assert got['actions'] == [
        {'kind': 'page', 'target': 'people', 'filters': {'rank': ['No current rank'], 'status': ['Active']}},
        {'kind': 'page', 'target': 'people', 'filters': {'services': ['No current eligibility'], 'status': ['Active']}},
        {'kind': 'catalogue', 'target': 'categories'},
        {'kind': 'page', 'target': 'rules', 'filters': {}},
    ], got['actions']


def test_data_health_non_admin_rank_clash_keeps_compact_fallback_without_button(client_modules):
    got = _run(client_modules, r"""
const guide = await load('setup_guide.js');
const localCtx = {
  ...ctx,
  me: { organisation: { timezone: 'UTC' } },
  catalogues: { categories: [{ id: 'cat1', active: true }] },
};
const open = { can: () => false, catalogue() {}, page() {} };
const items = guide.dataHealth(localCtx, open, [
  { short_code: 'DUP', ranks: [{ id: 'cat1', name: 'Rank Alpha' }, { id: 'cat2', name: 'Rank Beta' }] },
]);
const host = document.createElement('div');
document.body.append(host);
guide.setupGuidePage(host, guide.setupSteps(localCtx, open, 0), items);
const healthList = host.querySelector('.health-list');
const li = healthList ? healthList.children.find(c => c.tagName === 'LI') : null;
console.log(JSON.stringify({
  strong: li?.querySelector('strong')?.textContent || '',
  smalls: [...(li?.querySelectorAll('small') || [])].map(s => s.textContent),
  hasButton: Boolean(li?.querySelector('button')),
  failures,
}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['strong'] == '1 · Ranks sharing a short code', got
    assert got['smalls'] == ['DUP: Rank Alpha, Rank Beta', 'An admin fixes this'], got
    assert got['hasButton'] is False, got


def test_data_health_claims_ranks_and_clinics_only_when_somebody_was_checked(client_modules):
    """#4574: without ranks, services or people nobody is counted, so "everyone has a rank and a clinic" is never said."""
    got = _run(client_modules, r"""
const guide = await load('setup_guide.js');
const open = { can: () => true, catalogue() {}, page() {} };
const full = {
  categories: [{ id: 'cat1', active: true }],
  services: [{ id: 'svc1', calendar_id: 'cal1', active: true }],
  people: [{ id: 'p1', active: true, current_category_ids: ['cat1'] }],
  eligibilities: [{ person_id: 'p1', service_id: 'svc1', starts_on: '2020-01-01', ends_on: null, revoked: false }],
};
const said = catalogues => {
  const localCtx = { ...ctx, me: { roles: ['admin'], organisation: { timezone: 'UTC' } }, catalogues };
  const host = document.createElement('div');
  guide.setupGuidePage(host, guide.setupSteps(localCtx, open, 0), guide.dataHealth(localCtx, open, []));
  return host.querySelector('.setup-health').textContent;
};
const without = kind => said({ ...full, [kind]: [] });
console.log(JSON.stringify({
  full: said(full),
  lacking: [said({ people: [{ id: 'p1', active: true, current_category_ids: [] }] }), without('categories'), without('services'), without('people')],
}));
process.exit(0);
""")
    assert 'Nothing missing today: everyone has a rank and a clinic' in got['full'], got
    for words in got['lacking']:
        assert 'everyone has' not in words and 'No rule is waiting. People without a rank or clinic show here once' in words, got


def test_data_health_permission_matrix_across_roles(client_modules):
    """Every Data health row gates its action on the server contract and falls back to its own role-aware owner note."""
    got = _run(client_modules, r"""
const dom = await load('dom.js');
const bulk = await load('bulk.js');
const guide = await load('setup_guide.js');

const catalogues = {
  location_types: [{ id: 'lt1', active: true }],
  locations: [{ id: 'loc1', active: true }],
  services: [{ id: 'svc1', name: 'Clinic One', calendar_id: 'cal1', active: true }],
  operating_calendars: [{ id: 'cal1', active: true }],
  assignment_types: [{ id: 'at1', active: true }],
  categories: [{ id: 'cat1', name: 'Rank Alpha', active: true }],
  people: [{ id: 'p1', display_name: 'Staff Member 01', active: true, current_category_ids: [] }],
  eligibilities: [],
  policies: [{ id: 'pol1', name: 'Draft Rule 01', status: 'proposed' }],
  recurring_series: [],
  department_content: [],
};
const clashes = [{ short_code: 'DUP', ranks: [{ id: 'cat1', name: 'Rank Alpha' }, { id: 'cat2', name: 'Rank Beta' }] }];
const roleSets = [
  ['admin'],
  ['coordinator'],
  ['approver'],
  ['credentialer'],
  ['auditor'],
  ['programme_lead'],
  ['operator'],
  ['installation_admin'],
  ['staff'],
  ['coordinator', 'approver'],
  ['admin', 'coordinator'],
];

const makeOpener = (roles, mode) => {
  const permits = (...keys) => keys.some(k => dom.hasAccess(roles, k));
  const canByApp = kind => {
    if (permits(dom.CAPABILITY.ADMIN)) return true;
    const edit = bulk.editRoles(kind);
    return Boolean(edit && permits(...edit));
  };
  return {
    ...(mode === 'app' ? { can: canByApp } : mode === 'permissive' ? { can: () => true } : {}),
    catalogue() {},
    page() {},
  };
};

const matrix = {};
for (const roles of roleSets) {
  const key = roles.join('+');
  const localCtx = {
    ...ctx,
    me: { roles, organisation: { timezone: 'UTC' } },
    permits: (...keys) => keys.some(k => dom.hasAccess(roles, k)),
    catalogues,
  };
  matrix[key] = {};
  for (const mode of ['app', 'none', 'permissive']) {
    const open = makeOpener(roles, mode);
    const items = guide.dataHealth(localCtx, open, clashes);
    const host = document.createElement('div');
    document.body.append(host);
    guide.setupGuidePage(host, guide.setupSteps(localCtx, open, 1), items);
    const listItems = host.querySelector('.health-list')?.children.filter(c => c.tagName === 'LI') || [];
    matrix[key][mode] = listItems.map(li => {
      const strong = li.querySelector('strong')?.textContent || '';
      const title = strong.split(' · ', 2)[1] || '';
      const btn = li.querySelector('button');
      const actionChild = li.children[li.children.length - 1];
      return {
        title,
        btnLabel: btn?.textContent || null,
        fallback: btn ? null : (actionChild?.textContent || ''),
      };
    });
  }
}

console.log(JSON.stringify({ matrix, failures }));
process.exit(0);
""")
    assert got['failures'] == [], got

    people_readers = {'admin', 'coordinator', 'approver', 'credentialer', 'auditor', 'programme_lead'}
    rules_readers = {'admin', 'coordinator', 'approver'}
    expected_fallbacks = {
        'People without a current rank': 'An admin or coordinator fixes this',
        'People not eligible for any clinic': 'A credentialer fixes this',
        'Ranks sharing a short code': 'An admin fixes this',
        'Rules waiting for approval': 'An approver reviews these',
    }

    for role_key, modes in got['matrix'].items():
        roles = set(role_key.split('+'))
        can_people = bool(roles & people_readers)
        can_ranks = 'admin' in roles
        can_rules = bool(roles & rules_readers)
        expected = [
            {
                'title': 'People without a current rank',
                'btnLabel': 'Show them' if can_people else None,
                'fallback': None if can_people else expected_fallbacks['People without a current rank'],
            },
            {
                'title': 'People not eligible for any clinic',
                'btnLabel': 'Show them' if can_people else None,
                'fallback': None if can_people else expected_fallbacks['People not eligible for any clinic'],
            },
            {
                'title': 'Ranks sharing a short code',
                'btnLabel': 'Open ranks' if can_ranks else None,
                'fallback': None if can_ranks else expected_fallbacks['Ranks sharing a short code'],
            },
            {
                'title': 'Rules waiting for approval',
                'btnLabel': 'Review rules' if can_rules else None,
                'fallback': None if can_rules else expected_fallbacks['Rules waiting for approval'],
            },
        ]
        for mode in ('app', 'none', 'permissive'):
            assert modes[mode] == expected, (role_key, mode, modes[mode], expected)


def test_completed_setup_steps_show_review_or_visible_owner_note_across_roles(client_modules):
    """On completed Data health rows, every step shows either Review or a visible role-aware owner note inside .actions."""
    got = _run(client_modules, r"""
const dom = await load('dom.js');
const bulk = await load('bulk.js');
const guide = await load('setup_guide.js');

const catalogues = {
  location_types: [{ id: 'lt1', active: true }],
  locations: [{ id: 'loc1', active: true }],
  services: [{ id: 'svc1', name: 'Clinic One', calendar_id: 'cal1', active: true }],
  operating_calendars: [{ id: 'cal1', active: true }],
  assignment_types: [{ id: 'at1', active: true }],
  categories: [{ id: 'cat1', name: 'Rank Alpha', active: true }],
  people: [{ id: 'p1', display_name: 'Staff Member 01', active: true, current_category_ids: ['cat1'] }],
  eligibilities: [{ person_id: 'p1', service_id: 'svc1', starts_on: '2020-01-01', ends_on: null, revoked: false }],
  policies: [{ id: 'pol1', name: 'Active Rule 01', status: 'active', work_limit: { mandatory: true, starts_on: null, ends_on: null } }],
  recurring_series: [{
    id: 'rs1', active: true, assignment_type_id: 'at1', location_id: 'loc1',
    starts_on: '2020-01-01', ends_on: null,
    definition: { service_ids: ['svc1'], days: [{ weekday: 0, start_time: '08:00', end_time: '12:00' }] },
  }],
  department_content: [{ id: 'dc1', active: true }],
};

const makeOpener = roles => {
  const permits = (...keys) => keys.some(k => dom.hasAccess(roles, k));
  return {
    can: kind => {
      if (permits(dom.CAPABILITY.ADMIN)) return true;
      const edit = bulk.editRoles(kind);
      return Boolean(edit && permits(...edit));
    },
    catalogue() {},
    page() {},
  };
};

const roleSets = [['admin'], ['coordinator'], ['approver'], ['credentialer'], ['auditor'], ['staff']];
const out = {};
for (const roles of roleSets) {
  const localCtx = {
    ...ctx,
    me: { roles, organisation: { timezone: 'UTC' } },
    permits: (...keys) => keys.some(k => dom.hasAccess(roles, k)),
    catalogues,
  };
  const steps = guide.setupSteps(localCtx, makeOpener(roles), 2);
  const host = document.createElement('div');
  document.body.append(host);
  guide.setupGuidePage(host, steps, []);
  out[roles.join('+')] = [...host.querySelectorAll('.setup-step')].map(li => {
    const title = li.querySelector('.setup-title strong')?.textContent || '';
    const actions = li.querySelector('.actions');
    const btn = actions?.querySelector('button');
    const note = actions?.querySelector('.setup-admin-only');
    return {
      title,
      done: li.className.split(/\s+/).includes('done'),
      hasActions: Boolean(actions),
      btnLabel: btn?.textContent || null,
      btnAriaLabel: btn?.getAttribute('aria-label') || null,
      noteTag: note?.tagName || null,
      noteText: note?.textContent || null,
      hasHiddenAdminParagraph: Boolean(li.querySelector('p.setup-admin-only')),
    };
  });
}

console.log(JSON.stringify({ out, failures }));
process.exit(0);
""")
    assert got['failures'] == [], got

    admin_steps = {
        'Location types', 'Locations', 'Services', 'Opening hours',
        'Duty types', 'Ranks & skills', 'Recurring sessions',
    }
    dept_steps = {'People & eligibility', 'Rules', 'Announcements'}
    rota_steps = {'Create your first rota'}

    for role_key, rows in got['out'].items():
        roles = set(role_key.split('+'))
        assert len(rows) == 11, (role_key, len(rows))
        for row in rows:
            assert row['done'] is True, (role_key, row)
            assert row['hasActions'] is True, (role_key, row)
            # Completed steps must never place the owner note in a <p> hidden by .setup-step.done .setup-body p.
            assert row['hasHiddenAdminParagraph'] is False, (role_key, row)
            title = row['title']
            if title in admin_steps:
                can_review = 'admin' in roles
                expected_note = 'An admin manages this'
            elif title in dept_steps:
                can_review = bool(roles & {'admin', 'coordinator'})
                expected_note = 'An admin or coordinator manages this'
            else:
                assert title in rota_steps, title
                can_review = 'coordinator' in roles
                expected_note = 'A coordinator manages this'

            if can_review:
                assert row['btnLabel'] == 'Review', (role_key, row)
                assert row['btnAriaLabel'] == f'Review {title}', (role_key, row)
                assert row['noteText'] is None, (role_key, row)
            else:
                assert row['btnLabel'] is None, (role_key, row)
                assert row['noteTag'] == 'SMALL', (role_key, row)
                assert row['noteText'] == expected_note, (role_key, row)

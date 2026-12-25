"""Home setup cards and shared setupSteps permission gating (issue 504).

Runs the real compiled setup_guide.js and home.js modules in Node against the shared fake DOM
to prove every setup step and Home setup card action is offered only to roles permitted by the
server contract (packages/contracts/schemas.py PERMISSIONS).
"""
import json
import subprocess

from .test_client_home_rota_strip import HOME_DOM


def _run_node(client_modules, body, payload):
    script = (
        HOME_DOM
        + "const cfg = JSON.parse(process.argv[1]);\n"
        + f"const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        + f"const bulk = await import({json.dumps((client_modules / 'bulk.js').as_uri())});\n"
        + f"const guide = await import({json.dumps((client_modules / 'setup_guide.js').as_uri())});\n"
        + f"const homeMod = await import({json.dumps((client_modules / 'home.js').as_uri())});\n"
        + body
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


ALL_ROLE_SETS = [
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
    ['admin', 'approver'],
    ['admin', 'coordinator'],
    ['credentialer', 'approver'],
]

ADMIN_CAT_STEPS = {'location_types', 'locations', 'services', 'hours', 'types', 'roles', 'series'}
DEPT_STEPS = {'people', 'rules', 'content'}
ROTA_STEPS = {'rota'}


def _expected_step_ids(roles):
    role_set = set(roles)
    out = set()
    if 'admin' in role_set:
        out |= ADMIN_CAT_STEPS | DEPT_STEPS
    if 'coordinator' in role_set:
        out |= DEPT_STEPS | ROTA_STEPS
    return sorted(out)


def test_setup_steps_permission_matrix_across_all_roles(client_modules):
    body = r"""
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

const catalogues = {
  location_types: [],
  locations: [],
  services: [{ id: 's1', name: 'Clinic A', active: true, calendar_id: null }],
  operating_calendars: [],
  assignment_types: [],
  categories: [],
  people: [],
  policies: [],
  recurring_series: [],
  department_content: [],
};

const matrix = {};
for (const roles of cfg.roleSets) {
  const key = roles.join('+');
  const ctx = {
    me: { roles, organisation: { timezone: 'UTC' }, department: { name: 'Dept' } },
    permits: (...keys) => keys.some(k => dom.hasAccess(roles, k)),
    catalogues,
  };
  matrix[key] = {
    canAct: guide.canActOnSetup(ctx),
    modes: {},
  };
  for (const mode of ['app', 'none', 'permissive']) {
    const steps = guide.setupSteps(ctx, makeOpener(roles, mode), 0);
    // Also check Opening hours when a calendar exists but a service still lacks one.
    const stepsWithCal = guide.setupSteps(
      { ...ctx, catalogues: { ...catalogues, operating_calendars: [{ id: 'cal1', active: true }] } },
      makeOpener(roles, mode),
      0,
    );
    const hoursWithCal = stepsWithCal.find(s => s.id === 'hours');
    matrix[key].modes[mode] = {
      actionable: steps.filter(s => Boolean(s.go)).map(s => s.id).sort(),
      hoursWithCalActionable: Boolean(hoursWithCal?.go),
    };
  }
}

// Verify Setup guide fallback note for an admin on the rota step (cannot draft rotas).
const adminCtx = {
  me: { roles: ['admin'], organisation: { timezone: 'UTC' }, department: { name: 'Dept' } },
  permits: (...keys) => keys.some(k => dom.hasAccess(['admin'], k)),
  catalogues,
};
const adminSteps = guide.setupSteps(adminCtx, makeOpener(['admin'], 'app'), null);
const host = document.createElement('div');
document.body.append(host);
guide.setupGuidePage(host, adminSteps, []);
const rotaLi = [...host.querySelectorAll('.setup-step')].find(li => li.textContent.includes('Create your first rota'));
const adminRotaNote = rotaLi?.querySelector('.setup-admin-only')?.textContent || '';
const adminRotaButtons = rotaLi ? rotaLi.querySelectorAll('button').map(b => b.textContent) : [];

console.log(JSON.stringify({ matrix, adminRotaNote, adminRotaButtons }));
process.exit(0);
"""
    got = _run_node(client_modules, body, {'roleSets': ALL_ROLE_SETS})
    for roles in ALL_ROLE_SETS:
        key = '+'.join(roles)
        expected = _expected_step_ids(roles)
        entry = got['matrix'][key]
        assert entry['canAct'] == bool(expected), (key, entry)
        for mode in ('app', 'none', 'permissive'):
            assert entry['modes'][mode]['actionable'] == expected, (key, mode, entry['modes'][mode], expected)
            assert entry['modes'][mode]['hoursWithCalActionable'] == ('admin' in roles), (key, mode)

    # Admin viewing Setup guide sees a coordinator fallback for rota, never an unusable button or "An admin sets this up."
    assert got['adminRotaButtons'] == [], got['adminRotaButtons']
    assert 'coordinator' in got['adminRotaNote'].lower(), got['adminRotaNote']
    assert 'admin' not in got['adminRotaNote'].lower(), got['adminRotaNote']


def test_home_setup_card_across_roles_and_every_incomplete_step(client_modules):
    scenarios = [
        {
            'name': 'location_types_missing',
            'catalogues': {
                'location_types': [], 'locations': [], 'services': [], 'operating_calendars': [],
                'assignment_types': [], 'categories': [], 'people': [], 'policies': [],
            },
            'rotas': 0,
            'attention': [],
            'next_step': 'location_types',
            'expected_label': 'Add location types',
            'expected_action': 'catalogue:location_types',
            'allowed_roles': {'admin'},
        },
        {
            'name': 'locations_missing',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [], 'services': [], 'operating_calendars': [],
                'assignment_types': [], 'categories': [], 'people': [], 'policies': [],
            },
            'rotas': 0,
            'attention': [],
            'next_step': 'locations',
            'expected_label': 'Add locations',
            'expected_action': 'catalogue:locations',
            'allowed_roles': {'admin'},
        },
        {
            'name': 'services_missing',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}], 'services': [], 'operating_calendars': [],
                'assignment_types': [], 'categories': [], 'people': [], 'policies': [],
            },
            'rotas': 0,
            'attention': [],
            'next_step': 'services',
            'expected_label': 'Add services',
            'expected_action': 'catalogue:services',
            'allowed_roles': {'admin'},
        },
        {
            'name': 'hours_missing_no_attention',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': None}], 'operating_calendars': [],
                'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}],
                'people': [{'id': 'p1'}], 'policies': [{'id': 'pol1', 'work_limit': {'mandatory': True, 'starts_on': None, 'ends_on': None}}],
            },
            'rotas': 1,
            'attention': [],
            'next_step': 'hours',
            'expected_label': 'Set opening hours',
            'expected_action': 'catalogue:operating_calendars',
            'allowed_roles': {'admin'},
        },
        {
            'name': 'hours_asked_in_needs_with_other_steps_left',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': None}], 'operating_calendars': [],
                'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}],
                'people': [{'id': 'p1'}], 'policies': [],
            },
            'rotas': 0,
            'attention': [{'key': 'no_hours', 'count': 1}],
            'next_step': 'hours',
            'expected_label': 'Continue setup',
            'expected_action': 'page:configuration/setup',
            'allowed_roles': {'admin'},
            'omit_next_words': True,
        },
        {
            'name': 'hours_only_step_left_with_calendar_and_needs',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': None}], 'operating_calendars': [{'id': 'cal1'}],
                'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}],
                'people': [{'id': 'p1'}], 'policies': [{'id': 'pol1', 'work_limit': {'mandatory': True, 'starts_on': None, 'ends_on': None}}],
            },
            'rotas': 1,
            'attention': [{'key': 'no_hours', 'count': 1}],
            'next_step': 'hours',
            'expected_label': None,
            'expected_action': None,
            'allowed_roles': set(),
        },
        {
            'name': 'types_missing',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
                'assignment_types': [], 'categories': [], 'people': [], 'policies': [],
            },
            'rotas': 0,
            'attention': [],
            'next_step': 'types',
            'expected_label': 'Add a duty type',
            'expected_action': 'catalogue:assignment_types',
            'allowed_roles': {'admin'},
        },
        {
            'name': 'roles_missing',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
                'assignment_types': [{'id': 't1'}], 'categories': [], 'people': [], 'policies': [],
            },
            'rotas': 0,
            'attention': [],
            'next_step': 'roles',
            'expected_label': 'Add ranks',
            'expected_action': 'catalogue:categories',
            'allowed_roles': {'admin'},
        },
        {
            'name': 'people_missing',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
                'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}],
                'people': [], 'policies': [],
            },
            'rotas': 0,
            'attention': [],
            'next_step': 'people',
            'expected_label': 'Manage people',
            'expected_action': 'page:people',
            'allowed_roles': {'admin', 'coordinator'},
        },
        {
            'name': 'rules_missing',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
                'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}],
                'people': [{'id': 'p1'}], 'policies': [],
            },
            'rotas': 0,
            'attention': [],
            'next_step': 'rules',
            'expected_label': 'Add rules',
            'expected_action': 'page:rules',
            'allowed_roles': {'admin', 'coordinator'},
        },
        {
            'name': 'rota_missing',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
                'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}],
                'people': [{'id': 'p1'}], 'policies': [{'id': 'pol1', 'work_limit': {'mandatory': True, 'starts_on': None, 'ends_on': None}}],
            },
            'rotas': 0,
            'attention': [],
            'next_step': 'rota',
            'expected_label': 'New rota',
            'expected_action': None,  # opens workspaceForm dialog rather than navigating
            'allowed_roles': {'coordinator'},
        },
        {
            'name': 'all_done',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
                'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}],
                'people': [{'id': 'p1'}], 'policies': [{'id': 'pol1', 'work_limit': {'mandatory': True, 'starts_on': None, 'ends_on': None}}],
            },
            'rotas': 1,
            'attention': [],
            'next_step': None,
            'expected_label': None,
            'expected_action': None,
            'allowed_roles': set(),
        },
        {
            'name': 'only_a_limit_missing',
            'catalogues': {
                'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}],
                'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
                'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}],
                'people': [{'id': 'p1'}], 'policies': [{'id': 'fair'}],
            },
            'rotas': 1,
            'attention': [],
            'next_step': None,
            'expected_label': None,
            'expected_action': None,
            'allowed_roles': set(),
        },
    ]

    body = r"""
dom.setWeekStart(0, 'UTC');

const results = {};
for (const sc of cfg.scenarios) {
  results[sc.name] = {};
  for (const roles of cfg.roleSets) {
    const roleKey = roles.join('+');
    const permits = (...keys) => keys.some(k => dom.hasAccess(roles, k));
    const canReadRotas = permits(dom.CAPABILITY.COORDINATOR, dom.CAPABILITY.APPROVER, dom.CAPABILITY.PROGRAMME_LEAD, dom.CAPABILITY.AUDITOR);
    const rotas = canReadRotas ? sc.rotas : null;
    const fetchedCounts = [];
    const actions = [];

    // Mirror real app boot: operating_calendars & policies come from counts_only; boot holds the rest.
    const countsResponse = {
      operating_calendars: sc.catalogues.operating_calendars.length,
      policies: sc.catalogues.policies.length,
      work_limits: sc.catalogues.policies.filter(p => p.work_limit).length,
      advised_limits: 0,
    };
    const bootCatalogues = {
      _versions: {
        location_types: 'v1', locations: 'v1', services: 'v1',
        assignment_types: 'v1', categories: 'v1', people: 'v1',
      },
      location_types: sc.catalogues.location_types,
      locations: sc.catalogues.locations,
      services: sc.catalogues.services,
      assignment_types: sc.catalogues.assignment_types,
      categories: sc.catalogues.categories,
      people: sc.catalogues.people,
    };

    globalThis.fetch = async (url) => {
      const path = String(url);
      const json = data => new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (path.startsWith('/api/catalogues?counts_only=true')) {
        fetchedCounts.push(path);
        return json({ counts: countsResponse });
      }
      if (path.startsWith('/api/home/rotas')) return json({ workspaces: [], limit: 100, offset: 0, has_more: false });
      if (path.startsWith('/api/home/expiring-credentials')) return json({ count: 0, groups: [] });
      if (path.startsWith('/api/home')) return json({
        attention: sc.attention,
        rotas,
        review_rotas: [],
        my_requests: [],
        recent_changes: [],
      });
      if (path.startsWith('/api/schedule/sessions')) return json({ shifts: [], coverage: [], findings: [], people: {}, services: {}, locations: {} });
      if (path.startsWith('/api/calendar')) return json({ events: [], people: [], pair_names: {} });
      if (path.startsWith('/api/content')) return json({ items: [] });
      if (path.startsWith('/api/requests/all')) return json({ items: [] });
      return json({});
    };

    const setupOpeners = {
      can: kind => {
        if (permits(dom.CAPABILITY.ADMIN)) return true;
        const edit = bulk.editRoles(kind);
        return Boolean(edit && permits(...edit));
      },
      catalogue: kind => actions.push('catalogue:' + kind),
      page: view => actions.push('page:' + view),
    };

    const ctx = {
      me: {
        identity_id: 'id-1',
        person_id: null,
        display_name: 'Role Tester',
        roles,
        organisation: { id: 'org-1', name: 'Org', timezone: 'UTC', week_start: 0 },
        department: { id: 'dept-1', name: 'Dept' },
        staff_swap_access: true,
      },
      permits,
      catalogues: bootCatalogues,
      setup: setupOpeners,
      navigate: p => actions.push('page:' + p),
      setWorkspace() {},
      refresh: async () => {},
      ready: async () => {},
    };

    const main = document.createElement('main');
    main.id = 'main';
    document.body.replaceChildren(main);

    await homeMod.homePage(ctx, main, {
      openCatalogue: k => actions.push('catalogue:' + k),
      auditWords: () => ({ chip: 'change', verb: 'updated', what: '', colour: 'neutral' }),
      selfApproved() {},
      subscription: { current: () => true, open() {} },
      readDutyCalendar: async () => ({ events: [], pair_names: {} }),
      allowed: () => true,
      phone: false,
      reviewCount() {},
    });
    for (let i = 0; i < 6; i++) await new Promise(r => setTimeout(r, 0));

    const card = main.querySelector('.setup-card');
    const heading = card?.querySelector('h2')?.textContent || null;
    const btn = card?.querySelector('button') || null;
    const label = btn?.textContent || null;
    if (btn && sc.expected_action) btn.click();

    // Direct setupCard check without ctx.setup too (proving fail-closed role enforcement).
    const directCard = homeMod.setupCard(
      { ...ctx, setup: undefined },
      countsResponse,
      rotas,
      new Set(sc.attention.map(a => a.key)),
    );

    results[sc.name][roleKey] = {
      shown: Boolean(card),
      directShown: Boolean(directCard),
      heading,
      label,
      actions,
      fetchedCounts: fetchedCounts.length,
    };
  }
}

console.log(JSON.stringify(results));
process.exit(0);
"""

    got = _run_node(
        client_modules,
        body,
        {
            'roleSets': ALL_ROLE_SETS,
            'scenarios': [
                {k: v for k, v in s.items() if k not in ('allowed_roles', 'omit_next_words')}
                for s in scenarios
            ],
        },
    )

    for sc in scenarios:
        for roles in ALL_ROLE_SETS:
            role_key = '+'.join(roles)
            res = got[sc['name']][role_key]
            should_show = bool(set(roles) & sc['allowed_roles'])
            assert res['shown'] == should_show, (sc['name'], role_key, res)
            assert res['directShown'] == should_show, (sc['name'], role_key, res)
            if should_show:
                assert res['label'] == sc['expected_label'], (sc['name'], role_key, res)
                assert res['heading'] and res['heading'].startswith('Setup '), (sc['name'], role_key, res)
                if sc.get('omit_next_words'):
                    assert 'opening hours' not in res['heading'].lower(), (sc['name'], role_key, res)
                if sc['expected_action']:
                    assert res['actions'] == [sc['expected_action']], (sc['name'], role_key, res)
            else:
                assert res['heading'] is None and res['label'] is None, (sc['name'], role_key, res)

            # Non-setup roles (approver, credentialer, auditor, programme_lead, operator, installation_admin, staff)
            # never even fetch setup counts on Home.
            if not (set(roles) & {'admin', 'coordinator'}):
                assert res['fetchedCounts'] == 0, (sc['name'], role_key, res)

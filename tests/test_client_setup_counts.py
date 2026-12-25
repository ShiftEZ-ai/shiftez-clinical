"""S7 / F9: Home's setup card and the Configuration badge read setup progress through one helper (setup_guide.ts
setupCounts): lists held since boot count themselves, the deferred ones come from a single counts_only read shared
while in flight, and Opening hours still sees boot's services without a calendar. From the real compiled module."""
import json
import subprocess

BOOT = {'_versions': {'location_types': 'lt', 'locations': 'a', 'services': 'b', 'assignment_types': 'c', 'categories': 'd', 'people': 'e'},
        'location_types': [{'id': 'lt1'}], 'locations': [{'id': 'l1'}], 'assignment_types': [{'id': 't1'}], 'categories': [{'id': 'c1'}], 'people': [{'id': 'p1'}],
        'services': [{'id': 's1', 'calendar_id': 'cal1'}, {'id': 's2', 'calendar_id': None}]}


def run(client_modules, catalogues, body):
    script = ("const i=JSON.parse(process.argv[1]),asked=[];"
              "globalThis.fetch=async(url)=>{asked.push(String(url));return new Response(JSON.stringify({counts:{operating_calendars:1,policies:3,work_limits:1,advised_limits:0}}),"
              "{status:200,headers:{'content-type':'application/json'}});};"
              f"const m=await import({json.dumps((client_modules/'setup_guide.js').as_uri())});"
              "const ctx={me:{organisation:{timezone:'UTC'}},catalogues:i};"
              f"console.log(JSON.stringify(await ({body})));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(catalogues)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_one_counts_read_for_the_deferred_steps_shared_while_in_flight(client_modules):
    got = run(client_modules, BOOT, "(async()=>{const [a,b]=await Promise.all([m.setupCounts(ctx),m.setupCounts(ctx)]);"
              "const steps=m.setupSteps(ctx,{catalogue:()=>{},page:()=>{}},null,a).filter(s=>!s.optional);"
              "return {a,same:a===b,asked,steps:steps.map(s=>[s.id,s.count,m.stepDone(s)]),words:m.missingSetupWords(ctx)};})()")
    assert got['a'] == {'operating_calendars': 1, 'policies': 3, 'work_limits': 1, 'advised_limits': 0} and got['same'] is True
    # Only the lists boot does not hold are counted, in one read; no list (no `known=`) is fetched.
    assert len(got['asked']) == 1 and 'counts_only=true' in got['asked'][0] and 'known=' not in got['asked'][0]
    assert 'include=operating_calendars' in got['asked'][0] and 'include=policies' in got['asked'][0]
    assert 'include=services' not in got['asked'][0]
    steps = {s[0]: s[1:] for s in got['steps']}
    assert [s[0] for s in got['steps'][:3]] == ['location_types', 'locations', 'services']
    # One calendar exists but s2 has none: Opening hours is not done (boot's services answer it exactly).
    assert steps['hours'] == [1, False]
    assert steps['rules'] == [3, True] and steps['types'] == [1, True] and steps['location_types'] == [1, True]
    assert got['words'] == ''


def test_missing_duty_types_are_said_from_the_boot_lists(client_modules):
    got = run(client_modules, {**BOOT, 'assignment_types': []}, "Promise.resolve({words:m.missingSetupWords(ctx),asked})")
    assert got == {'words': 'No duty types yet', 'asked': []}


def test_missing_location_types_and_services_are_said_from_the_boot_lists(client_modules):
    no_types = run(client_modules, {**BOOT, 'location_types': []}, "Promise.resolve({words:m.missingSetupWords(ctx),asked})")
    assert no_types == {'words': 'No location types yet', 'asked': []}
    no_services = run(client_modules, {**BOOT, 'services': []}, "Promise.resolve({words:m.missingSetupWords(ctx),asked})")
    assert no_services == {'words': 'No services yet', 'asked': []}


def test_rules_without_a_rest_or_hours_limit_leave_the_step_open(client_modules):
    held = {**BOOT, '_versions': {**BOOT['_versions'], 'policies': 'p', 'operating_calendars': 'o'},
            'operating_calendars': [{'id': 'cal1'}]}
    limit = {'id': 'r1', 'work_limit': {'mandatory': True, 'starts_on': None, 'ends_on': None}}
    advice = {'id': 'r3', 'work_limit': {'mandatory': False, 'starts_on': None, 'ends_on': None}}
    advised = 'rest and hours limits are advice only'
    body = ("Promise.resolve((counts=>{const s=m.setupSteps(ctx,{catalogue:()=>{},page:()=>{}},null,counts).find(s=>s.id==='rules');"
            "return [m.stepDone(s),s.missing||''];})(%s))")
    # From the badge's counts read, and from the rules a page holds: the same answer.
    assert run(client_modules, BOOT, body % '{policies:1,work_limits:0,advised_limits:0}') == [False, 'no rest or hours limit yet']
    assert run(client_modules, BOOT, body % '{policies:2,work_limits:1,advised_limits:1}') == [True, '']
    assert run(client_modules, BOOT, body % '{policies:1,work_limits:0,advised_limits:1}') == [False, advised]
    assert run(client_modules, {**held, 'policies': [{'id': 'fair'}]}, body % 'undefined') == [False, 'no rest or hours limit yet']
    assert run(client_modules, {**held, 'policies': [{'id': 'fair'}, limit]}, body % 'undefined') == [True, '']
    assert run(client_modules, {**held, 'policies': [{'id': 'fair'}, advice]}, body % 'undefined') == [False, advised]
    assert run(client_modules, {**held, 'policies': [advice, limit]}, body % 'undefined') == [True, '']
    ended = {'id': 'r2', 'work_limit': {'mandatory': True, 'starts_on': None, 'ends_on': '2020-01-01'}}
    assert run(client_modules, {**held, 'policies': [ended]}, body % 'undefined') == [False, 'no rest or hours limit yet']


def test_a_missing_limit_never_calls_the_department_unfinished(client_modules):
    held = {**BOOT, 'services': [{'id': 's1', 'calendar_id': 'cal1'}], 'operating_calendars': [{'id': 'cal1'}],
            'policies': [{'id': 'fair'}]}
    body = ("Promise.resolve((()=>{const s=m.setupSteps(ctx,{catalogue:()=>{},page:()=>{},weekend:()=>{}},%s);"
            "return [m.setupReady(s),m.setupFooterText(s),s.filter(x=>x.ask).map(x=>x.id)];})())")
    # Only the limit is missing: ready, and the count says nothing is left. The weekend was asked before the first hours.
    assert run(client_modules, held, body % 1) == [True, '8 of 8 steps done', []]
    # While something else is left, the open Rules step is counted with it.
    assert run(client_modules, held, body % 0) == [False, '7 of 9 steps done', []]
    # A department without any rule still has its Rules step to do, as before.
    assert run(client_modules, {**held, 'policies': []}, body % 1)[0] is False
    fresh = {**held, 'services': [], 'operating_calendars': []}
    assert run(client_modules, fresh, body.replace('x=>x.ask', 'x=>x.id==="hours"&&!!x.ask') % 1)[2] == ['hours']


def test_a_limit_counts_for_a_rota_only_on_days_they_share(client_modules):
    rule = {'id': 'r', 'work_limit': {'mandatory': True, 'starts_on': '2026-02-01', 'ends_on': '2026-03-01'}}
    spans = [('2026-01-01', '2026-02-01'), ('2026-01-05', '2026-02-02'), ('2026-02-28', '2026-03-09'), ('2026-03-01', '2026-03-09')]
    got = run(client_modules, {'rules': [rule]},
              f"Promise.resolve({json.dumps(spans)}.map(([a,b])=>m.workLimits(i.rules,a,b).length))")
    assert got == [0, 1, 1, 0]

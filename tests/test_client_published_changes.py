"""Changes to a published rota, from the real compiled published_changes.ts in Node (logic only): the send button's name
for the change-list rule (D12: urgent alone, routine all together)."""
import json
import subprocess


def run(client_modules, body):
    script = f"const m=await import({json.dumps((client_modules/'published_changes.js').as_uri())});console.log(JSON.stringify({body}));"
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_the_send_button_is_named_after_its_step(client_modules):
    assert run(client_modules, "[m.sendLabel('urgent',3),m.sendLabel('routine',1),m.sendLabel('routine',3)]") == \
        ['Send for urgent approval', 'Send for approval', 'Send 3 changes for approval']


def test_a_change_names_the_new_persons_role_unless_they_are_staff(client_modules):
    assert run(client_modules, "['trainee','supervisor','staff',null].map(role=>m.roleWords({role},id=>id)).concat(m.roleWords(undefined,id=>id))") == \
        [' · Trainee', ' · Supervisor', '', '', '']
    assert run(client_modules, "m.roleWords({role:'trainee',supervisor_person_id:'s1'},id=>id.toUpperCase())") == ' · Trainee · supervised by S1'
    assert run(client_modules, "m.roleWords({role:'staff',overtime_left:true},id=>id)") == ' · as ordinary work, it was overtime before'


def test_a_chosen_supervisor_goes_with_the_trainee_and_the_question_is_gone(client_modules):
    trainee = {'status': 'warn', 'findings': [{'code': 'SUPERVISOR_CHOICE_REQUIRED'}], 'supervision': {'choice_required': True,
        'proposal': None, 'choices': [{'supervisor_person_id': s, 'proposal': {'supervisor_person_id': s}} for s in ('s1', 's2')]}}
    body = f"(()=>{{const c={json.dumps(trainee)};m.withSupervisor(c,'s2');return [c.status,c.findings,c.supervision.proposal.supervisor_person_id];}})()"
    assert run(client_modules, body) == ['ok', [], 's2']
    trainee['findings'].append({'code': 'MAX_HOURS'})
    body = f"(()=>{{const c={json.dumps(trainee)};m.withSupervisor(c,'nobody');const was=c.status;m.withSupervisor(c,'s1');return [was,c.status,c.findings.length];}})()"
    assert run(client_modules, body) == ['warn', 'warn', 1]


def staged(client_modules, row, d):
    return run(client_modules, f'm.stagedRow({json.dumps(row)},{d})')


FULL = {'shift_id': 's', 'status': 'covered', 'required': 1, 'scheduled': 1, 'available_eligible': 1,
        'places_needed': 1, 'places_filled': 1, 'places_open': 0}


def test_a_staged_absence_opens_the_place_the_grid_reads(client_modules):
    """SX-04: the check's rows carry their own places (packages/domain/coverage.py) and the grid reads those first
    (planner_week.ts coverOf), so a staged absence opens one there too; putting someone on fills it again."""
    got = staged(client_modules, FULL, -1)
    assert (got['available_eligible'], got['scheduled'], got['places_filled'], got['places_open']) == (0, 0, 0, 1)
    back = staged(client_modules, got, 1)
    assert (back['places_filled'], back['places_open']) == (1, 0)


def test_a_spare_person_leaving_opens_nothing_and_other_shortfalls_stay(client_modules):
    got = staged(client_modules, {**FULL, 'scheduled': 2, 'available_eligible': 2}, -1)
    assert (got['available_eligible'], got['places_filled'], got['places_open']) == (1, 1, 0)
    # A supervision shortfall the server counted (headcount met) is not filled by one more person.
    got = staged(client_modules, {**FULL, 'status': 'gap', 'places_needed': 2, 'places_open': 1}, 1)
    assert (got['places_filled'], got['places_open']) == (1, 1)
    # An older check without its own places keeps the headcount alone.
    old = staged(client_modules, {k: v for k, v in FULL.items() if not k.startswith('places_')}, -1)
    assert old['available_eligible'] == 0 and 'places_open' not in old


def test_reading_an_empty_change_list_redraws_nothing_and_a_live_change_still_draws(client_modules):
    """Restore e425f0912: only a live change draws anything (chip, marks), so reading a published rota's EMPTY change list
    never redraws the Schedule under a warning or menu just opened. The read that finds a change still draws."""
    script = f"""const set=changes=>({{workspace:null,changes,urgent_route:{{active:false,approver_count:0}}}});
globalThis.fetch=async path=>new Response(JSON.stringify(set(String(path).includes('pub-live')?[{{id:'c1',status:'draft'}}]:[])),
  {{status:200,headers:{{'Content-Type':'application/json'}}}});
const m=await import({json.dumps((client_modules/'published_changes.js').as_uri())});
let empty=0;m.loadChanges(['pub-empty'],()=>{{empty++;}});
// The second read is answered after the first: once its change is drawn, the empty list's read has settled too.
await new Promise(drawn=>m.loadChanges(['pub-live'],drawn));
console.log(JSON.stringify({{empty,live:'drawn'}}));process.exit(0);"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {'empty': 0, 'live': 'drawn'}


def test_published_change_and_diff_chips_use_aria_describedby_not_aria_description(client_modules):
    """DESIGN.md forbids draft aria-description: leaving and amendment-changed chips reference shared visually hidden
    text via aria-describedby, preserve unrelated descriptions (tooltips), and keep chip textContent untouched."""
    from tests.test_client_set_password import SET_PASSWORD_DOM

    script = SET_PASSWORD_DOM + r"""
globalThis.HTMLAnchorElement = class extends N { constructor() { super('a'); } };
let currentChanges = [
  {id: 'chg-1', shift_id: 'sh-1', assignment_id: 'asg-1', kind: 'replace', person_id: 'p-3', status: 'draft'},
  {id: 'chg-2', shift_id: 'sh-2', assignment_id: 'asg-2', kind: 'absence', status: 'draft'},
];
globalThis.fetch = async () => new Response(JSON.stringify({
  workspace: null, changes: currentChanges, urgent_route: {active: false, approver_count: 0},
}), {status: 200, headers: {'Content-Type': 'application/json'}});

const pc = await import(__PC_URI__);

const root = document.createElement('div');
const makeChip = (shift, person, label) => {
  const b = document.createElement('button');
  b.setAttribute('type', 'button');
  b.className = 'pchip';
  b.setAttribute('data-shift', shift);
  if (person) b.setAttribute('data-person', person);
  b.setAttribute('aria-label', label);
  b.append(label);
  return b;
};
const chip1 = makeChip('sh-1', 'p-1', 'Staff 01');
chip1.setAttribute('aria-describedby', 'hover-help-9');
const chip2 = makeChip('sh-2', 'p-2', 'Staff 02');
const chipStay = makeChip('sh-3', 'p-4', 'Staff 04');
const chipAdded = makeChip('sh-3', 'p-5', 'Staff 05');
const chipGap = makeChip('sh-3', '', '1 open');
root.append(chip1, chip2, chipStay, chipAdded, chipGap);
document.body.append(root);

const hooks = {
  zone: 'UTC',
  name: id => ({'p-1': 'Staff 01', 'p-2': 'Staff 02', 'p-3': 'Staff 03', 'p-4': 'Staff 04', 'p-5': 'Staff 05'}[id] || id),
  place: () => 'Clinic A',
  sessions: () => [
    {id: 'sh-1', participants: [{id: 'asg-1', person_id: 'p-1'}]},
    {id: 'sh-2', participants: [{id: 'asg-2', person_id: 'p-2'}]},
  ],
  sources: () => [],
  redraw: () => {},
  open: () => {},
};

const describedText = node => (node.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean)
  .map(id => document.getElementById(id)?.textContent ?? `[ext:${id}]`);

await new Promise(done => pc.loadChanges(['pub-1'], done));
pc.markChanges(root, hooks);
// Idempotent second call must not duplicate description nodes or IDs.
pc.markChanges(root, hooks);

const draftSnapshot = {
  leaving1: chip1.classList.contains('pc-leaving'),
  leaving2: chip2.classList.contains('pc-leaving'),
  chip1Text: chip1.textContent,
  chip1Ids: (chip1.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean),
  chip1Desc: describedText(chip1),
  chip2Desc: describedText(chip2),
  sharedDraftNodes: root.querySelectorAll('[data-pc-desc="leaving-draft"]').length,
  draftNodeAttrs: (() => {
    const n = root.querySelector('[data-pc-desc="leaving-draft"]');
    return n ? {sr: n.classList.contains('sr-only'), hidden: n.getAttribute('aria-hidden'), text: n.textContent} : null;
  })(),
  joiningPresent: Boolean(root.querySelector('.pc-joining[data-change="chg-1"]')),
  anyAriaDescription: root.querySelectorAll('[aria-description]').length,
};

// Transition to submitted: stale leaving-draft ID is replaced cleanly while hover-help-9 stays intact.
currentChanges = [
  {id: 'chg-1', shift_id: 'sh-1', assignment_id: 'asg-1', kind: 'replace', person_id: 'p-3', status: 'submitted'},
];
pc.forgetChanges('pub-1');
await new Promise(done => pc.loadChanges(['pub-1'], done));
pc.markChanges(root, hooks);

const submittedSnapshot = {
  chip1Ids: (chip1.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean),
  chip1Desc: describedText(chip1),
  anyAriaDescription: root.querySelectorAll('[aria-description]').length,
};

// Empty diff adds no changed description node; real diff marks only added person and open-place chips.
pc.markDiff(root, {sessions: []});
const emptyDiffNodes = root.querySelectorAll('[data-pc-desc="changed"]').length;
pc.markDiff(root, {
  sessions: [{
    before: {id: 'sh-3', participants: [{person_id: 'p-4'}]},
    after: {id: 'sh-3', participants: [{person_id: 'p-4'}, {person_id: 'p-5'}]},
  }],
});
pc.markDiff(root, {
  sessions: [{
    before: {id: 'sh-3', participants: [{person_id: 'p-4'}]},
    after: {id: 'sh-3', participants: [{person_id: 'p-4'}, {person_id: 'p-5'}]},
  }],
});

const diffSnapshot = {
  emptyDiffNodes,
  stayChanged: chipStay.classList.contains('pc-changed'),
  stayDesc: describedText(chipStay),
  addedChanged: chipAdded.classList.contains('pc-changed'),
  addedText: chipAdded.textContent,
  addedDesc: describedText(chipAdded),
  gapChanged: chipGap.classList.contains('pc-changed'),
  gapDesc: describedText(chipGap),
  sharedChangedNodes: root.querySelectorAll('[data-pc-desc="changed"]').length,
  changedNodeAttrs: (() => {
    const n = root.querySelector('[data-pc-desc="changed"]');
    return n ? {sr: n.classList.contains('sr-only'), hidden: n.getAttribute('aria-hidden'), text: n.textContent} : null;
  })(),
  anyAriaDescription: root.querySelectorAll('[aria-description]').length,
};

console.log(JSON.stringify({draftSnapshot, submittedSnapshot, diffSnapshot}));
process.exit(0);
""".replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri()))

    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)

    draft = got['draftSnapshot']
    assert draft['leaving1'] is True and draft['leaving2'] is True
    assert draft['chip1Text'] == 'Staff 01'
    assert len(draft['chip1Ids']) == 2 and draft['chip1Ids'][0] == 'hover-help-9'
    assert draft['chip1Desc'] == ['[ext:hover-help-9]', 'leaving · change not sent']
    assert draft['chip2Desc'] == ['leaving · change not sent']
    assert draft['sharedDraftNodes'] == 1
    assert draft['draftNodeAttrs'] == {'sr': True, 'hidden': 'true', 'text': 'leaving · change not sent'}
    assert draft['joiningPresent'] is True
    assert draft['anyAriaDescription'] == 0

    sub = got['submittedSnapshot']
    assert len(sub['chip1Ids']) == 2 and sub['chip1Ids'][0] == 'hover-help-9'
    assert sub['chip1Desc'] == ['[ext:hover-help-9]', 'leaving · waiting for approval']
    assert sub['anyAriaDescription'] == 0

    diff = got['diffSnapshot']
    assert diff['emptyDiffNodes'] == 0
    assert diff['stayChanged'] is False and diff['stayDesc'] == []
    assert diff['addedChanged'] is True and diff['addedText'] == 'Staff 05'
    assert diff['addedDesc'] == ['changed in this amendment']
    assert diff['gapChanged'] is True and diff['gapDesc'] == ['changed in this amendment']
    assert diff['sharedChangedNodes'] == 1
    assert diff['changedNodeAttrs'] == {'sr': True, 'hidden': 'true', 'text': 'changed in this amendment'}
    assert diff['anyAriaDescription'] == 0


def test_the_approver_reads_who_supervises_somebody_who_joins(client_modules):
    """Somebody takes a trainee's duty: whom they are named to there is part of what the approver decides."""
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
const m=await mod('published_changes.js');
const at={id:'sh-1',start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',location_id:'lo',type_snapshot:{name:'Clinic'}};
const seat=(person_id,supervisor_person_id=null)=>({person_id,supervisor_person_id});
const words=(was,now)=>m.changedSessions({sessions:[{before:{...at,participants:was},after:{...at,participants:now}}]},
  {zone:'UTC',name:id=>'Staff '+id,place:()=>'Room'}).querySelector('li').textContent;
const taken=words([seat('A'),seat('T','A')],[seat('A'),seat('X','A')]);
assert.match(taken,/Staff T → Staff X/);
assert.match(taken,/Staff X: supervised by Staff A/);
assert.doesNotMatch(words([seat('A')],[seat('B')]),/supervised/);
""")


def test_the_approver_of_an_outdated_swap_reads_that_it_is_being_prepared_again(client_modules):
    """The same words beside the review and as the server's answer: never the advice to decline what comes back by itself."""
    from apps.api.services.swaps import BEING_PREPARED
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
const m=await mod('governance.js');
assert.equal(m.SWAP_BEING_PREPARED,%s);
""" % __import__('json').dumps(BEING_PREPARED))


def test_an_ended_swap_shows_the_reason_it_was_recorded_with(client_modules):
    """Also one that ended because its first duty began: why nobody could approve it, if there is a reason."""
    from apps.api.services.swaps import NOT_READY, PERSON_UNAVAILABLE
    from tests.test_client_read_recovery import run as run_with_dom
    run_with_dom(client_modules, r"""
const m=await mod('governance.js');
const next=(effective_status,action,reason)=>m.swapNext({kind:'exchange',confirmed_at:'2026-10-01T08:00:00Z',effective_status},undefined,
  [{action:'swap.offered',actor:'Staff A'},{action,reason}]);
assert.equal(next('expired','swap.expired',%s),%s);
assert.equal(next('withdrawn','swap.ended',%s),%s);
assert.match(m.swapNext({kind:'exchange',confirmed_at:'2026-10-01T08:00:00Z',effective_status:'expired'}),/Not approved before the first duty began/);
""" % tuple(__import__('json').dumps(words) for words in (NOT_READY, NOT_READY, PERSON_UNAVAILABLE, PERSON_UNAVAILABLE)))


def test_a_change_that_ended_shows_why_and_yours_beside_now(client_modules):
    """Another change was published first: the reason, what was prepared and who is on the session now."""
    from tests.test_client_set_password import SET_PASSWORD_DOM

    script = SET_PASSWORD_DOM + r"""
globalThis.HTMLAnchorElement = class extends N { constructor() { super('a'); } };
const at = {start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z'};
const over = {id: 'c1', kind: 'replace', status: 'withdrawn', shift_id: 's', person_id: 'p-3',
  sessions: [{id: 's', ...at, before_person_ids: ['p-1'], after_person_ids: ['p-3']}],
  ended: {code: 'person_left', message: 'The person it changes is no longer on this session', at: at.start,
    sessions: [{id: 's', ...at, person_ids: ['p-2']}]}};
const gone = {...over, id: 'c2', kind: 'cancel', ended: {...over.ended, code: 'removed', message: 'This session is no longer on the rota', sessions: []}};
const pc = await import(__PC_URI__);
const hooks = {zone: 'UTC', name: id => 'Staff ' + id.slice(-1), redraw() {}, sessions: () => [], sources: () => [], place: () => '', open() {}};
const dismissed = [];
const hours = {...over, id: 'c4', sessions: [over.sessions[0], {id: 't', ...at, before_person_ids: ['p-2'], after_person_ids: ['p-2']}]};
const box = pc.endedChanges([over, gone, hours], hooks, c => { dismissed.push(c.id); });
const rows = box.querySelectorAll('li').map ? box.querySelectorAll('li') : [...box.querySelectorAll('li')];
const drawn = n => [...n.querySelectorAll('bdi')].map(x => x.textContent);
console.log(JSON.stringify({rows: rows.map(r => r.textContent), names: rows.map(drawn),
  labels: rows.map(r => r.querySelector('button').getAttribute('aria-label')), none: pc.endedChanges([], hooks, () => {})}));
process.exit(0);
""".replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    first, second, third = got['rows']
    assert 'The person it changes is no longer on this session' in first
    assert 'YoursStaff 1 → Staff 3' in first and 'NowStaff 2' in first
    assert 'This session is no longer on the rota' in second and 'NowRemoved' in second
    assert 'YoursStaff 1 → Staff 3 · Hours or other details' in third
    # Each name stands on its own, whatever letters it is written in; a label says the order in a word (#5122).
    assert got['names'] == [['Staff 1', 'Staff 3', 'Staff 2'], ['Staff 1', 'Staff 3'], ['Staff 1', 'Staff 3', 'Staff 2']]
    assert got['labels'][0] == 'Take this ended change off the list: Staff 1 to Staff 3'
    assert got['none'] == ''


def test_the_top_bar_counts_changes_that_ended_until_their_line_is_taken_away(client_modules):
    from tests.test_client_set_password import SET_PASSWORD_DOM

    script = SET_PASSWORD_DOM + r"""
globalThis.HTMLAnchorElement = class extends N { constructor() { super('a'); } };
const over = {id: 'c1', kind: 'replace', status: 'withdrawn', shift_id: 's', ended: {code: 'person_left', message: 'Gone', sessions: []}};
const lists = {'pub-both': [over, {id: 'c2', kind: 'add', shift_id: 's', status: 'draft'}], 'pub-over': [over],
  'pub-seen': [{...over, ended: {...over.ended, dismissed: true}}]};
globalThis.fetch = async path => new Response(JSON.stringify({workspace: null, urgent_route: {active: false, approver_count: 0},
  changes: lists[Object.keys(lists).find(pub => String(path).includes(pub))]}), {status: 200, headers: {'Content-Type': 'application/json'}});
const pc = await import(__PC_URI__);
const hooks = {zone: 'UTC', name: id => id, redraw() {}, sessions: () => [], sources: () => [], place: () => '', open() {}};
for (const pub of Object.keys(lists)) pc.loadChanges([pub], () => {});
await new Promise(done => setTimeout(done, 50));
console.log(JSON.stringify(Object.keys(lists).map(pub => pc.changesChip([pub], hooks)?.textContent ?? null)));
process.exit(0);
""".replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == ['1 change · not sent · 1 ended', '1 ended', None]


def test_the_approver_sees_that_a_session_changed_after_its_change_was_prepared(client_modules):
    from tests.test_client_set_password import SET_PASSWORD_DOM

    script = SET_PASSWORD_DOM + r"""
globalThis.HTMLAnchorElement = class extends N { constructor() { super('a'); } };
const pc = await import(__PC_URI__);
const row = (id, changed) => ({before: {id, participants: [{person_id: 'p-2'}]}, after: {id, start: '2026-10-05T08:00:00Z',
  end: '2026-10-05T12:00:00Z', type_snapshot: {name: 'Clinic'}, participants: [{person_id: 'p-2'}, {person_id: 'p-3'}]},
  changes: [{kind: 'add', ...(changed ? {session_changed: true} : {})}]});
const box = pc.changedSessions({sessions: [row('s', true), row('t', false)]}, {zone: 'UTC', name: id => 'Staff ' + id.slice(-1), place: () => 'Room'});
console.log(JSON.stringify([...box.querySelectorAll('li')].map(r => r.textContent)));
process.exit(0);
""".replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    changed, same = json.loads(out.stdout)
    assert 'Staff 3' in changed and 'Session changed since' in changed and 'Session changed since' not in same


FOLLOWS = r"""
const {ApiError}=await import(__API_URI__),pc=await import(__PC_URI__);
const at=(revision,...changes)=>({workspace:{id:'copy',revision},changes,urgent_route:{active:false,approver_count:0}});
const change=(id,kind='cancel',more={})=>({id,kind,shift_id:'s1',status:'draft',workspace_id:'copy',...more});
const live=changes=>window.dispatchEvent(Object.assign(new Event('live-changes'),{detail:changes}));
const count=()=>pc.stagedCoverage({coverage:[{shift_id:'s1',status:'covered'}]}).coverage[0].status;
const session={id:'s1',start:'2099-01-05T08:00:00Z',end:'2099-01-05T12:00:00Z',type_snapshot:{name:'Clinic'},participants:[{id:'a1',person_id:'Staff 01'}]};
const second={...session,id:'s2',participants:[{id:'a2',person_id:'Staff 02'}]};
const hooks={zone:'UTC',name:id=>id,place:()=>'Clinic A',sessions:()=>[session,second],sources:()=>[],redraw:()=>{},open:()=>{}};
/** The published session's panel on "Close the session", its reason typed; the answer presses its button. */
function closing(){
  const panel=document.createElement('div'),dock=document.createElement('div');panel.append(dock);document.body.append(panel);
  pc.publishedSession({body:dock,panel,setHead(){},clean(){}},session,'pub',hooks,()=>document.createElement('div'));
  dock.querySelectorAll('button').find(b=>b.textContent==='Close the session…').click();
  const form=dock.querySelector('form');dock.querySelector('input').value='Clinic moved';form.reportValidity=()=>true;
  const confirm=dock.querySelectorAll('button').find(b=>b.textContent==='Close session');
  return async()=>{form.dispatchEvent(new Event('submit',{cancelable:true}));
    while(confirm.disabled&&dock.querySelector('form'))await new Promise(r=>setTimeout(r,5));
    return {reason:dock.querySelector('input')?.value??null,said:dock.querySelector('.pc-failed')?.textContent??null};};
}
"""


def follows(client_modules, body):
    from tests.test_client_set_password import SET_PASSWORD_DOM
    script = (SET_PASSWORD_DOM + FOLLOWS + body + '\nprocess.exit(0);') \
        .replace('__PC_URI__', json.dumps((client_modules / 'published_changes.js').as_uri())) \
        .replace('__API_URI__', json.dumps((client_modules / 'api.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_colleagues_change_is_read_and_drawn(client_modules):
    """A list read once is read again after somebody else's change names its publication or its working copy, also while
    it is being read; a change to another rota, or no change at all, reads nothing."""
    got = follows(client_modules, r"""
let answer=()=>({workspace:null,changes:[],urgent_route:{active:false,approver_count:0}}),reads=0,drawn=0;
globalThis.fetch=async()=>{reads++;return json(answer());};
const page=async()=>{pc.loadChanges(['pub'],()=>drawn++);await settle();return [reads,drawn,count()];};
const first=await page(),again=await page();
live([{scope:'publication',id:'other'},{scope:'workspace',id:'other'},{scope:'people',id:'pub'}]);const other=await page();
answer=()=>at(3,change('c1'));live([{scope:'publication',id:'pub'}]);const named=await page();
answer=()=>at(4);live([{scope:'workspace',id:'copy'}]);const copy=await page();
// Changed once more while the list is on its way.
answer=()=>{answer=()=>at(6,change('c2'));live([{scope:'publication',id:'pub'}]);return at(5);};live(null);const during=await page();
console.log(JSON.stringify({first,again,other,named,copy,during}));""")
    assert got == {'first': [1, 0, 'covered'], 'again': [1, 0, 'covered'], 'other': [1, 0, 'covered'],
                   'named': [2, 1, 'cancelled'], 'copy': [3, 2, 'covered'], 'during': [5, 3, 'cancelled']}


def test_a_late_read_never_replaces_a_newer_answer(client_modules):
    got = follows(client_modules, r"""
let late;globalThis.fetch=(path,o)=>o?.method==='POST'?Promise.resolve(json({...at(5,change('c1')),change:change('c1')})):new Promise(ok=>{late=data=>ok(json(data));});
pc.loadChanges(['pub'],()=>{});await settle();
await closing()();const newer=count();
late(at(4));await settle();
console.log(JSON.stringify([newer,count()]));""")
    assert got == ['cancelled', 'cancelled']


def test_a_refused_change_keeps_what_was_typed_and_shows_the_colleagues_change(client_modules):
    """Refused because the list moved on (409, or 428 when it was read empty): the list is read again, the reason stays,
    the colleague's change is named, and only the next press sends, with the revision now held."""
    got = follows(client_modules, r"""
const theirs=change('c2','absence',{shift_id:'s2',assignment_id:'a2'}),sent=[];
let answer={workspace:null,changes:[],urgent_route:{active:false,approver_count:0}},refuse=[428,'REVISION_REQUIRED'];
globalThis.fetch=async(path,o)=>{
  if(o?.method!=='POST')return json(answer);
  const c=JSON.parse(o.body);sent.push([c.payload.kind,c.payload.reason,c.expected_revision??null]);
  if(refuse)return new Response(JSON.stringify({error:{code:refuse[1],message:'refused'}}),{status:refuse[0],headers:{'Content-Type':'application/json'}});
  return json({...at(9,theirs,change('c3')),change:change('c3')});};
pc.loadChanges(['pub'],()=>{});await settle();
const press=closing();
answer=at(7,theirs);const first=await press(),once=sent.length;
refuse=[409,'STALE_REVISION'];answer=at(8,theirs);const next=await press();
refuse=null;const last=await press();
console.log(JSON.stringify({first,once,next,last,sent}));""")
    said = 'The session was not closed. The rota changed meanwhile. Check the changes, then try again.'
    assert got['first']['reason'] == 'Clinic moved' and got['once'] == 1
    assert got['first']['said'].startswith(said) and 'Staff 02 · absent' in got['first']['said']
    assert got['next'] == {'reason': 'Clinic moved', 'said': said}
    assert got['last']['reason'] is None
    assert got['sent'] == [['cancel', 'Clinic moved', None], ['cancel', 'Clinic moved', 7], ['cancel', 'Clinic moved', 8]]


def test_a_change_that_went_on_stays_marked_when_a_colleagues_change_arrives(client_modules):
    """The open list shows what went on, what ended and the colleague's change; a reason typed meanwhile is kept, also when
    the rota was published again before it was sent."""
    got = follows(client_modules, r"""
const base=N.prototype.matches;N.prototype.matches=function(s){return s==='h2'?this.tagName==='H2':base.call(this,s);};  // the small page reads a tag as letters only
const went=change('c1','absence',{assignment_id:'a1',session_changed:true,send_again:true});
const over=change('c2','add',{shift_id:'s2',status:'withdrawn',ended:{code:'person_joined',message:'Already on this session',sessions:[]}});
const theirs=change('c3','absence',{shift_id:'s2',assignment_id:'a2'});
let answer=at(3,went),drawn=0;
globalThis.fetch=async(path,o)=>o?.method==='POST'
  ?new Response(JSON.stringify({error:{code:'SUPERSEDED_BASE',message:'Open the current published rota'}}),{status:409,headers:{'Content-Type':'application/json'}}):json(answer);
const page=async()=>{pc.loadChanges(['pub'],()=>drawn++);await settle();return drawn;};
const chip=()=>pc.changesChip(['pub'],hooks)?.textContent;
await page();pc.openChanges('pub',hooks);await settle();
const list=()=>document.querySelector('.pc-panel').textContent,has=()=>['Session changed since','Send again','Staff 01 · absent','Staff 02 · absent','Already on this session'].map(words=>list().includes(words));
const press=closing(),before=[has(),chip()];
answer=at(4,went,over);live([{scope:'publication',id:'pub'}]);const only=[await page(),has(),chip()];
answer=at(5,went,over,theirs);live([{scope:'workspace',id:'copy'}]);const both=[await page(),has(),chip()];
const refused=await press();
console.log(JSON.stringify({before,only,both,refused}));""")
    assert got['before'] == [[True, True, True, False, False], '1 change · not sent']
    assert got['only'] == [2, [True, True, True, False, True], '1 change · not sent · 1 ended']  # an end alone is drawn too
    assert got['both'] == [3, [True, True, True, True, True], '2 changes · not sent · 1 ended']
    assert got['refused'] == {'reason': 'Clinic moved', 'said': 'The session was not closed. Open the current published rota'}

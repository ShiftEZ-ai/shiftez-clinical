"""Real compiled client helpers in Node (logic only, no DOM): Copy's clamped "Next month" and role-grant overlaps
checked against the chosen dates."""
import json
import subprocess

import pytest



def run(client_modules, module, expression, payload=None):
    script = (f"globalThis.document={{cookie:''}};const m=await import({json.dumps((client_modules/module).as_uri())});"
              f"const input=JSON.parse(process.argv[1]);console.log(JSON.stringify({expression}));")
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(payload)],
                            capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


@pytest.mark.parametrize('day,expected', [
    ('2026-01-31', '2026-02-28'), ('2028-01-31', '2028-02-29'), ('2026-05-31', '2026-06-30'),
    ('2026-03-31', '2026-04-30'), ('2026-10-15', '2026-11-15'), ('2026-12-31', '2027-01-31')])
def test_next_month_keeps_the_day_or_clamps_to_the_month_end(client_modules, day, expected):
    assert run(client_modules, 'date_picker.js', 'm.shiftMonth(input,1)', day) == expected


@pytest.mark.parametrize('exclusive,expected', [
    ('2026-03-01', '2026-02-28'),
    ('2028-03-01', '2028-02-29'),
    ('2026-05-01', '2026-04-30'),
    ('2027-01-01', '2026-12-31'),
])
def test_last_included_date_at_calendar_boundaries(client_modules, exclusive, expected):
    assert run(client_modules, 'date_picker.js', 'm.lastIncludedDate(input)', exclusive) == expected


GRANTS = [
    {'starts_on': '2026-01-01', 'ends_on': '2026-03-01'},  # finite: ends (exclusive) before the later periods
    {'starts_on': '2026-06-01', 'ends_on': None, 'revoked': True},  # revoked: never counts
]


@pytest.mark.parametrize('start,until,expected', [
    ('2026-03-01', '2026-04-01', ''),  # starts the day the finite grant ends: free
    ('2026-05-01', None, ''),  # open-ended, after the finite grant; the revoked one is ignored
    ('2026-02-15', '2026-04-01', 'overlap'),  # meets the finite grant's last two weeks
    ('2025-12-01', '2026-01-02', 'overlap'),
    ('2026-01-10', '2026-02-10', 'covered'),
    ('2026-01-10', None, 'overlap'),  # open-ended against a finite grant: only part is covered
])
def test_role_grant_overlap_uses_the_chosen_dates(client_modules, start, until, expected):
    payload = {'grants': GRANTS, 'from': start, 'until': until}
    assert run(client_modules, 'planner_logic.js', 'm.grantOverlap(input.grants,input.from,input.until)', payload) == expected


def test_an_open_ended_current_grant_covers_every_later_period(client_modules):
    payload = {'grants': [{'starts_on': '2026-01-01', 'ends_on': None}], 'from': '2026-10-24', 'until': None}
    assert run(client_modules, 'planner_logic.js', 'm.grantOverlap(input.grants,input.from,input.until)', payload) == 'covered'


def test_format_defaults_to_department_zone(client_modules):
    """The two instants distinguish the configured zone from both UTC and the fixture zone."""
    got = run(client_modules, 'dom.js',
              "(m.setWeekStart(1,'Europe/London'),input.map(instant=>[m.formatDate(instant),m.formatDay(instant)]))",
              ['2026-10-04T22:30:00Z', '2026-10-04T23:30:00Z'])
    assert got == [['4 Oct 2026', 'Sun 4 Oct'], ['5 Oct 2026', 'Mon 5 Oct']]


@pytest.mark.parametrize('zone', ['Pacific/Kiritimati', 'Pacific/Tongatapu', 'Pacific/Pago_Pago', 'Etc/GMT-2'])
def test_plain_days_keep_their_calendar_day_in_every_zone(client_modules, zone):
    """A date-only value (rule/grant/effective date) is a calendar day, never shifted by the
    department zone (UTC+14 would read the next day, UTC-11 the previous one); instants still use the zone."""
    got = run(client_modules, 'dom.js', f"(m.setWeekStart(1,{json.dumps(zone)}),[m.formatDate(input),m.formatDay(input),m.formatDay(input,undefined,true)])",
              '2026-10-04')
    assert got == ['4 Oct 2026', 'Sun 4 Oct', 'Sun 4 Oct 2026']


def test_instants_still_read_in_the_department_zone(client_modules):
    got = run(client_modules, 'dom.js', "(m.setWeekStart(1,'Pacific/Kiritimati'),m.formatDate(input))", '2026-10-04T12:00:00Z')
    assert got == '5 Oct 2026'


def test_date_field_controller_syncs_display_iso_and_whitespace_validation(client_modules):
    """Compiled-module Node test for the shared date-field controller (date_picker.ts):
    - No per-element Object.defineProperty(..., 'value', ...) override on date, inclusive-end, or datetime inputs.
    - Native .value holds displayed text ("Thu 1 Oct 2026") while dateValue/setDateValue/dayOf/FormData hold ISO.
    - Whitespace-only input fails validation on required fields (with standard required message) and passes empty on optional fields."""
    from tests.test_client_toast_save import FAKE_DOM

    harness = FAKE_DOM + r"""
const VAL={get(){return this._v??this.attrs.value??'';},set(v){this._v=String(v);},configurable:true};
Object.defineProperty(N.prototype,'value',VAL);
Object.defineProperty(N.prototype,'name',{get(){return this.attrs.name??'';},set(v){this.attrs.name=String(v);},configurable:true});
for(const k of ['HTMLInputElement','HTMLSelectElement','HTMLTextAreaElement','HTMLFormElement','HTMLFieldSetElement','HTMLButtonElement']){
  globalThis[k]=class extends N{};Object.defineProperty(globalThis[k].prototype,'value',VAL);}
const rawCreate=document.createElement;
document.createElement=tag=>{
  const map={input:HTMLInputElement,select:HTMLSelectElement,textarea:HTMLTextAreaElement,form:HTMLFormElement,fieldset:HTMLFieldSetElement,button:HTMLButtonElement};
  const Cls=map[tag];
  if(!Cls)return rawCreate(tag);
  const node=new Cls(tag);
  if(tag==='input'){node._custom='';node.min='';node.max='';node.required=false;node.disabled=false;node.readOnly=false;}
  return node;
};
N.prototype.setCustomValidity=function(m){this._custom=String(m||'');};
Object.defineProperty(N.prototype,'validationMessage',{get(){if(this._custom)return this._custom;if(this.required&&!this.disabled&&this.value==='')return 'Please fill out this field.';return '';}});
Object.defineProperty(N.prototype,'validity',{get(){const missing=Boolean(this.required&&!this.disabled&&this.value==='');const custom=Boolean(this._custom);return {valueMissing:missing,customError:custom,valid:!missing&&!custom};}});
N.prototype.checkValidity=function(){return this.disabled||this.validity.valid;};
Object.defineProperty(N.prototype,'form',{get(){return this.closest('form');}});
Object.defineProperty(HTMLFormElement.prototype,'elements',{get(){return this.querySelectorAll('input,select,textarea,button');}});
const origQS=document.querySelector.bind(document);
document.querySelector=sel=>{const m=/^label\[for="([^"]+)"\]$/.exec(sel);return m?document.querySelectorAll('label').find(l=>l.attrs.for===m[1])||null:origQS(sel);};
globalThis.CSS={escape:s=>s};
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const dom=await import(__DOM_URI__),dp=await import(__PICKER_URI__);

const form=document.createElement('form');
dp.watchDateForm(form);
const reqDate=dom.field('First day','date','2026-10-01',{required:true});
const optDate=dom.field('Last day (included)','date','2026-11-01');
dp.lastDayIncluded(optDate.input);
const dt=dom.field('Session start','datetime-local','2026-10-05T09:00',{required:true});
const optDt=dom.field('Optional start','datetime-local','');
form.append(reqDate.wrap,optDate.wrap,dt.wrap,optDt.wrap);
document.body.append(form);

const ownDescriptors=[reqDate.input,optDate.input,dt.input,optDt.input].map(i=>Object.getOwnPropertyDescriptor(i,'value')===undefined);

// Initial display vs ISO sync
const initial={
  req:[reqDate.input.value,dp.dateValue(reqDate.input),dp.dayOf(reqDate.input)],
  inc:[optDate.input.value,dp.dateValue(optDate.input),dp.dayOf(optDate.input)],
  dt:[dt.input.value,dp.dateValue(dt.input),dp.dayOf(dt.input)],
};

// FormData sync via formdata event
const fd=new FormData();
const fde=new Event('formdata');fde.formData=fd;
for(const i of [reqDate.input,optDate.input,dt.input,optDt.input])fd.append(i.name,i.value);
form.dispatchEvent(fde);
const formDataInitial={
  req:fd.get(reqDate.input.name),
  inc:fd.get(optDate.input.name),
  dt:fd.get(dt.input.name),
  optDt:fd.get(optDt.input.name),
};

// Programmatic setDateValue updates displayed text and ISO in lockstep
dp.setDateValue(reqDate.input,'2026-10-15');
dp.setDateValue(optDate.input,'2026-12-01');
dp.setDateValue(dt.input,'2026-10-06T14:30');
const afterSet={
  req:[reqDate.input.value,dp.dateValue(reqDate.input)],
  inc:[optDate.input.value,dp.dateValue(optDate.input)],
  dt:[dt.input.value,dp.dateValue(dt.input)],
};

// Whitespace-only on required date: fails validation with standard required message
reqDate.input.value='   ';
reqDate.input.dispatchEvent(new Event('input',{bubbles:true}));
const reqWhitespace={
  iso:dp.dateValue(reqDate.input),
  valid:reqDate.input.checkValidity(),
  msg:reqDate.input.validationMessage,
};

// Whitespace-only on optional inclusive-end date: empty ISO, valid, no error
optDate.input.value='   ';
optDate.input.dispatchEvent(new Event('input',{bubbles:true}));
const optWhitespace={
  iso:dp.dateValue(optDate.input),
  valid:optDate.input.checkValidity(),
  msg:optDate.input.validationMessage,
};

// Whitespace-only on required vs optional datetime
dt.input.value='   ';
dt.input.dispatchEvent(new Event('input',{bubbles:true}));
const reqDtWhitespace={iso:dp.dateValue(dt.input),valid:dt.input.checkValidity(),msg:dt.input.validationMessage};
optDt.input.value='   ';
optDt.input.dispatchEvent(new Event('input',{bubbles:true}));
const optDtWhitespace={iso:dp.dateValue(optDt.input),valid:optDt.input.checkValidity(),msg:optDt.input.validationMessage};

// Typing valid format and min/max bounds
dp.setDateValue(reqDate.input,'2026-10-10');
reqDate.input.min='2026-10-12';
dp.dateController(reqDate.input).check();
const minCheck={valid:reqDate.input.checkValidity(),msg:reqDate.input.validationMessage};
reqDate.input.value='15/10/2026';
reqDate.input.dispatchEvent(new Event('input',{bubbles:true}));
const typedValid={shown:reqDate.input.value,iso:dp.dateValue(reqDate.input),valid:reqDate.input.checkValidity()};

console.log(JSON.stringify({ownDescriptors,initial,formDataInitial,afterSet,reqWhitespace,optWhitespace,reqDtWhitespace,optDtWhitespace,minCheck,typedValid}));
"""
    script = (harness
              .replace('__DOM_URI__', json.dumps((client_modules / 'dom.js').as_uri()))
              .replace('__PICKER_URI__', json.dumps((client_modules / 'date_picker.js').as_uri())))
    res = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert res.returncode == 0, res.stderr
    got = json.loads(res.stdout)
    assert got['ownDescriptors'] == [True, True, True, True], got
    assert got['initial'] == {
        'req': ['Thu 1 Oct 2026', '2026-10-01', '2026-10-01'],
        'inc': ['Sat 31 Oct 2026', '2026-11-01', '2026-10-31'],
        'dt': ['Mon 5 Oct 2026', '2026-10-05T09:00', '2026-10-05'],
    }, got
    assert got['formDataInitial'] == {
        'req': '2026-10-01',
        'inc': '2026-11-01',
        'dt': '2026-10-05T09:00',
        'optDt': '',
    }, got
    assert got['afterSet'] == {
        'req': ['Thu 15 Oct 2026', '2026-10-15'],
        'inc': ['Mon 30 Nov 2026', '2026-12-01'],
        'dt': ['Tue 6 Oct 2026', '2026-10-06T14:30'],
    }, got
    assert got['reqWhitespace'] == {'iso': '', 'valid': False, 'msg': 'Add a first day'}, got
    assert got['optWhitespace'] == {'iso': '', 'valid': True, 'msg': ''}, got
    assert got['reqDtWhitespace'] == {'iso': '', 'valid': False, 'msg': 'Add a session start'}, got
    assert got['optDtWhitespace'] == {'iso': '', 'valid': True, 'msg': ''}, got
    assert got['minCheck'] == {'valid': False, 'msg': 'Choose Mon 12 Oct 2026 or later.'}, got
    assert got['typedValid'] == {'shown': '15/10/2026', 'iso': '2026-10-15', 'valid': True}, got

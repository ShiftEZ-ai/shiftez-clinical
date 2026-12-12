"""Issue 733: a save sends an untouched participant's stored supervisor back unchanged, never an empty value. The server
reads an explicit empty supervisor as a deliberate clear (planning.py), so a client that dropped it would remove a
supervision pairing nobody touched. Real compiled forms.ts (the session editor) and planner_week.ts (the planner's
assign) in Node with the fake DOM of test_client_form_answers.py; a select holds only a value one of its options has,
as in a browser, so a stored supervisor missing from the editor's choices would show up as a clear."""
import json
import subprocess

from tests.test_client_form_answers import FORM_DOM

SCRIPT = FORM_DOM + r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const base=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();
  if(/^h[1-6]$/.test(p))return this.tagName===p.toUpperCase();  // the base parser reads a tag as letters only
  return base.call(this,p);});};
const text=Object.getOwnPropertyDescriptor(N.prototype,'value');
Object.defineProperty(N.prototype,'value',{configurable:true,
  get(){if(this.tagName!=='SELECT')return text.get.call(this);
    const o=this.querySelectorAll('option');return this._v!==undefined?this._v:(o.find(x=>x.selected)||o[0])?.value??'';},
  set(v){if(this.tagName!=='SELECT')return text.set.call(this,v);
    this._v=this.querySelectorAll('option').some(x=>x.value===String(v))?String(v):'';}});
Object.defineProperty(N.prototype,'selectedOptions',{get(){return this.querySelectorAll('option').filter(x=>x.value===this.value).slice(0,1);}});
const saves=[];
globalThis.fetch=async(path,o)=>{const b=o?.body?JSON.parse(o.body):null;
  if(String(path).startsWith('/api/time/resolve?'))
    return json({instant:new URLSearchParams(path.split('?')[1]).get('local')+':00Z'});
  if(String(path).startsWith('/api/people-picker?'))return json({
    people:ctx.catalogues.people.map(({id,display_name})=>({id,name:display_name,ambiguous:false})),
    sharing:false,has_more:false});
  if(b?.kind==='shift.update')saves.push(b.payload.participants);
  return json(String(path).includes('/api/planner/preview')
    ?{source_fingerprint:'f',impact:{counts:{added:0,removed:0,changed:0},changes:[]},validation:{valid:true,error_count:0,findings:[]}}
    :{workspace:{id:'w1',revision:5},shifts:[],validation:{error_count:0}});};
const at={start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z'};
const row=(id,person_id,participation,supervisor_person_id)=>({id,revision:1,person_id,participation,supervisor_person_id,
  fixed:false,overtime:false,team_lead:false,segments:[],...at});
const shift={id:'s1',assignment_type_id:'ty',location_id:'lo',service_ids:['sv'],attributes:{},...at,
  participants:[row('a1','trainee','trainee','attached'),row('a2','attached','supervisor',null),row('a3','other','staff',null)]};
const w={id:'w1',revision:4,starts_on:'2026-10-01',ends_on:'2026-11-01'};
ctx.catalogues={people:['trainee','attached','other','added'].map(id=>({id,display_name:'Synthetic '+id})),
  assignment_types:[{id:'ty',name:'Synthetic clinic',definition:{}}],locations:[{id:'lo',name:'Room'}],services:[{id:'sv',name:'Clinic A'}]};
const forms=await import(FORMS),planner=await import(PLANNER);
// The session editor, opened and saved with no change.
forms.shiftForm(ctx,{workspace:w,shifts:[shift]},shift);await settle();
document.querySelectorAll('form').at(-1).dispatchEvent(new Event('submit'));await settle();
// The planner adds someone, then replaces someone else; the trainee is untouched both times.
const result={slot:at,source_fingerprint:'f'};
await planner.assignCandidate(w,shift,{person_id:'added'},result);
await planner.assignCandidate(w,shift,{person_id:'added'},{...result,replace_assignment_id:'a3'});
console.log(JSON.stringify({saves,failures}));process.exit(0);"""


def saved_supervisors(client_modules):
    script = SCRIPT.replace('FORMS', json.dumps((client_modules / 'forms.js').as_uri())).replace(
        'PLANNER', json.dumps((client_modules / 'planner_week.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['failures'] == [], got
    assert len(got['saves']) == 3, got
    return [{p['person_id']: p.get('supervisor_person_id', 'omitted') for p in save} for save in got['saves']]


def test_session_editor_and_planner_saves_send_an_untouched_supervisor_back(client_modules):
    editor, added, replaced = saved_supervisors(client_modules)
    assert editor == {'trainee': 'attached', 'attached': None, 'other': None}
    assert added == {'trainee': 'attached', 'attached': None, 'other': None, 'added': None}
    assert replaced == {'trainee': 'attached', 'attached': None, 'added': None}

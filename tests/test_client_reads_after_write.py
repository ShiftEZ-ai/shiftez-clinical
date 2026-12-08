"""A read asked while a write is on its way may answer with data from before the write. The real compiled api.ts in Node
(no DOM): once a write settles (answered, refused, or lost), the same read asked afterwards is sent anew, never handed
the earlier read's answer (the rule review's "Check again" read an old cancelled check this way and stopped polling)."""
import json
import subprocess

import pytest


@pytest.mark.parametrize("outcome", ["answered", "refused", "network-error"])
def test_a_read_asked_after_a_write_never_joins_one_asked_while_it_was_on_its_way(client_modules, outcome):
    script = """const outcome=process.argv[1];
globalThis.document={cookie:'rota_csrf=fictional',createElement:()=>({classList:{contains:()=>false,add(){},remove(){}},setAttribute(){}})};
const store=new Map();globalThis.sessionStorage={getItem:k=>store.has(k)?store.get(k):null,setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)};
const gate=()=>{let open;const p=new Promise(r=>{open=r;});return {p,open};};
const posted=gate(),write=gate(),firstRead=gate(),reads=[];
const json=(v,status=200)=>new Response(JSON.stringify(v),{status,headers:{'Content-Type':'application/json'}});
globalThis.fetch=async(path,options={})=>{
  if(options.method==='POST'){
    posted.open();await write.p;
    if(outcome==='network-error')throw new TypeError('network down');
    if(outcome==='refused')return json({error:{code:'CONFLICT',message:'Refused'}},409);
    return json({workspace:{id:'ws-1',revision:4,content_revision:1}});
  }
  const n=reads.push(String(path));if(n===1)await firstRead.p;return json({answer:n===1?'before':'after'});};
const api=await import(%s);
// After the import, as test_client_command_confirm: a window at load runs feedback_context's page-only start (location, history).
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout});
const saving=outcome==='network-error'
  ?api.request('/api/commands',{method:'POST',body:'{}'}).catch(e=>e.code)
  :api.command('shift.update',{assignments:['person-a']},'shift-1',3).catch(e=>e.code);
await posted.p;  // the write is on its way
const early=api.get('/api/policies/p-1/review');
write.open();const writeResult=await saving;  // the write has settled; the early read has not
const late=api.get('/api/policies/p-1/review');
firstRead.open();
console.log(JSON.stringify({sent:reads.length,early:(await early).answer,late:(await late).answer,writeResult}));process.exit(0);
""" % json.dumps((client_modules / 'api.js').as_uri())
    out = subprocess.run(['node', '--input-type=module', '-e', script, outcome], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['sent'] == 2
    assert got['early'] == 'before'
    assert got['late'] == 'after'
    if outcome == "refused":
        assert got['writeResult'] == 'CONFLICT'
    elif outcome == "network-error":
        assert got['writeResult'] == 'NETWORK_UNCERTAIN'

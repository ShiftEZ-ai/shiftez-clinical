"""A read asked while a save is on its way may answer with data from before the save. The real compiled api.ts in Node
(no DOM): the same read asked again once the save has answered is sent anew, never handed the earlier read's answer
(the rule review's "Check again" read an old cancelled check this way and stopped polling)."""
import json
import subprocess


def test_a_read_asked_after_a_save_never_joins_one_asked_while_it_was_on_its_way(client_modules):
    script = """globalThis.document={cookie:'rota_csrf=fictional',createElement:()=>({classList:{contains:()=>false,add(){},remove(){}},setAttribute(){}})};
const store=new Map();globalThis.sessionStorage={getItem:k=>store.has(k)?store.get(k):null,setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)};
const gate=()=>{let open;const p=new Promise(r=>{open=r;});return {p,open};};
const posted=gate(),write=gate(),firstRead=gate(),reads=[];
const json=v=>new Response(JSON.stringify(v),{headers:{'Content-Type':'application/json'}});
globalThis.fetch=async(path,options={})=>{
  if(options.method==='POST'){posted.open();await write.p;return json({workspace:{id:'ws-1',revision:4,content_revision:1}});}
  const n=reads.push(String(path));if(n===1)await firstRead.p;return json({answer:n===1?'before':'after'});};
const api=await import(%s);
// After the import, as test_client_command_confirm: a window at load runs feedback_context's page-only start (location, history).
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout});
const saving=api.command('shift.update',{assignments:['person-a']},'shift-1',3);
await posted.p;  // the save is on its way
const early=api.get('/api/policies/p-1/review');
write.open();await saving;  // the save has answered; the early read has not
const late=api.get('/api/policies/p-1/review');
firstRead.open();
console.log(JSON.stringify({sent:reads.length,early:(await early).answer,late:(await late).answer}));process.exit(0);
""" % json.dumps((client_modules / 'api.js').as_uri())
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {'sent': 2, 'early': 'before', 'late': 'after'}

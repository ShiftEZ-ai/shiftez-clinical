"""Issue 2977 Stage C1: every API and session call the browser client makes names its bundle in X-Rota-Client (the real
compiled api.ts in Node, no DOM), so the server can count signed-in requests from bundles built before the header."""
import json
from pathlib import Path
import re
import subprocess

API = Path(__file__).resolve().parents[1] / 'apps/web/src/api.ts'


def test_every_call_path_sends_this_bundle(client_modules):
    script = f"const api=await import({json.dumps((client_modules/'api.js').as_uri())});" + """
      globalThis.window=new EventTarget();
      const classes=new Set();globalThis.document={cookie:'rota_csrf=original',createElement:()=>({click(){},setAttribute(){},classList:{add:c=>classes.add(c),remove:c=>classes.delete(c),contains:c=>classes.has(c)}})};
      URL.createObjectURL=()=>'blob:synthetic';URL.revokeObjectURL=()=>{};
      const storage=new Map([[api.ROTATED,'1']]);
      globalThis.localStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)};
      const sent=[];let expired=true;
      globalThis.fetch=async(path,options)=>{
        sent.push([path,options.method||'GET',new Headers(options.headers).get('X-Rota-Client')]);
        if(path==='/auth/session')return new Response(null,{status:204,headers:{'X-Session-Id':'s1'}});
        if(path==='/auth/refresh'){document.cookie='rota_csrf=renewed';return new Response('{}',{headers:{'X-Session-Id':'s1'}});}
        if(path==='/api/read'&&expired){expired=false;document.cookie='rota_csrf=next';
          return new Response(JSON.stringify({error:{code:'SESSION_EXPIRED',message:'Sign in again'}}),{status:401});}
        return new Response('{}',{headers:{'X-Session-Id':'s1'}});
      };
      await api.request('/api/me');                                   // read
      await api.request('/api/write',{method:'POST',body:'{}'});      // write
      await api.request('/api/read');                                 // session proof after another tab renewed
      await api.rotateIfDue();                                        // renewal
      await api.download('/api/export','export.csv');                 // download
      console.log(JSON.stringify({own:api.OWN_BUILD,sent}));
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['own'], 'the compiled bundle has an identity'
    assert [s[:2] for s in got['sent']] == [['/api/me', 'GET'], ['/api/write', 'POST'], ['/api/read', 'GET'],
                                            ['/auth/session', 'HEAD'], ['/api/read', 'GET'], ['/auth/refresh', 'POST'],
                                            ['/api/export', 'GET']]
    assert {s[2] for s in got['sent']} == {got['own']}


def test_no_new_fetch_path_in_api_ts_without_this_test():
    # A new fetch call in api.ts must send clientHeaders() (and join the run above) or be a non-API probe listed here.
    calls = re.findall(r'\bfetch\(([^,)]*)', API.read_text(encoding='utf-8'))
    assert calls == ['path', "'/health/service'", 'stop.signal', "'/auth/refresh'", "'/auth/session'", 'path'], calls

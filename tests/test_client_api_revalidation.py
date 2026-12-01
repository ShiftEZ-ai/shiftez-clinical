"""maintenance: a big read revalidates with its ETag (the real compiled api.ts in Node, no DOM): the second read in a tab
sends If-None-Match and a 304 answers with the kept reply; sign-out forgets it; no read goes to the browser's HTTP
cache (cache 'no-store': kept replies live in this tab's memory only, so a reload reads in full)."""
import json
import subprocess

import pytest


def test_a_repeat_read_revalidates_with_its_etag_and_sign_out_forgets_it(client_modules):
    script = (f"const m=await import({json.dumps((client_modules/'api.js').as_uri())});"
              "globalThis.document={cookie:''};globalThis.window=globalThis;const sent=[];"
              "globalThis.fetch=async(p,o)=>{const tag=new Headers(o.headers).get('If-None-Match');sent.push({tag,cache:o.cache});"
              "return tag==='\"v1\"'?new Response(null,{status:304,headers:{ETag:'\"v1\"'}})"
              ":new Response(JSON.stringify({people:[1,2]}),{status:200,headers:{ETag:'\"v1\"'}});};"
              "const a=await m.get('/api/catalogues');const b=await m.get('/api/catalogues');"
              "m.clearSessionState();const c=await m.get('/api/catalogues');"
              "console.log(JSON.stringify({a,b,c,sent}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['a'] == got['b'] == got['c'] == {'people': [1, 2]}
    assert got['sent'] == [{'tag': None, 'cache': 'no-store'}, {'tag': '"v1"', 'cache': 'no-store'},
                           {'tag': None, 'cache': 'no-store'}]


@pytest.mark.parametrize("case", ["same", "different", "unchanged", "abandoned", "still-expired"])
def test_pending_read_only_retries_after_confirmed_same_session_rotation(client_modules, case):
    script = f"const api=await import({json.dumps((client_modules/'api.js').as_uri())});" + """
      const scenario=process.argv[1], sent=[], expired=[];
      globalThis.document={cookie:'rota_csrf=original'};
      globalThis.window=new EventTarget();
      window.addEventListener('session-expired',e=>expired.push(e.detail.code));
      const initial={'X-Session-Id':'original-session'};
      const fail=()=>new Response(JSON.stringify({error:{code:'SESSION_EXPIRED',message:'Sign in again'}}),{status:401});
      let firstRead,firstWrite;
      globalThis.fetch=async(path,options)=>{
        const headers=new Headers(options.headers);
        sent.push([path,options.method||'GET',headers.get('X-Session-Id'),headers.get('X-CSRF-Token')]);
        if(path==='/api/me')return new Response('{}',{headers:initial});
        if(path==='/auth/session')return scenario==='different'?fail():new Response(null,{status:204,headers:initial});
        if(path==='/api/write'){
          if(firstWrite)throw Error('write replayed');
          return new Promise(resolve=>{firstWrite=resolve;});
        }
        if(!firstRead)return new Promise(resolve=>{firstRead=resolve;});
        return scenario==='still-expired'?fail():new Response('{"data":true}');
      };
      await api.request('/api/me');
      const streamSession=api.sessionRecovery();
      const owner=new AbortController();
      const read=api.request('/api/read',{signal:owner.signal}).catch(e=>e.code);
      const write=scenario==='same'?api.request('/api/write',{method:'POST',body:'{}'}).catch(e=>e.message):null;
      if(scenario!=='unchanged')document.cookie='rota_csrf=next';
      if(scenario==='abandoned')owner.abort();
      firstRead(fail());
      const readResult=await read;
      firstWrite?.(fail());
      const stream=scenario==='same'?await streamSession():null;
      console.log(JSON.stringify({sent,expired,read:readResult,write:await write,stream}));
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script, case],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    opened = ['/api/me', 'GET', None, None]
    read = ['/api/read', 'GET', 'original-session', None]
    proof = ['/auth/session', 'HEAD', 'original-session', 'next']
    if case == "same":
        write = ['/api/write', 'POST', None, 'original']
        assert got == {'sent': [opened, read, write, proof, read], 'expired': [], 'read': {'data': True},
                       'write': 'Your sign-in was renewed. Try saving again.', 'stream': True}
    elif case == "still-expired":
        assert got == {'sent': [opened, read, proof, read], 'expired': ['SESSION_EXPIRED'],
                       'read': 'SESSION_EXPIRED', 'write': None, 'stream': None}
    else:
        assert got['sent'] == [opened, read] + ([proof] if case == "different" else [])
        assert got['read'] == ('PAGE_LEFT' if case == "abandoned" else 'SESSION_EXPIRED')
        assert got['expired'] == ([] if case == "abandoned" else ['SESSION_EXPIRED'])


@pytest.mark.parametrize("result", ["success", "refused"])
def test_due_renewal_waits_for_the_tab_that_has_it(client_modules, result):
    script = f"const api=await import({json.dumps((client_modules/'api.js').as_uri())});" + """
      const result=process.argv[1], sent=[], requests=[];
      globalThis.document={cookie:'rota_csrf=old'};
      const storage=new Map([[api.ROTATED,'1']]);
      globalThis.localStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)};
      let finish,unlock,markWaiting;
      const waiting=new Promise(resolve=>{markWaiting=resolve;});
      globalThis.fetch=async(path,options)=>{
        sent.push([path,options.method]);
        return new Promise(resolve=>{finish=resolve;});
      };
      Object.defineProperty(globalThis,'navigator',{value:{locks:{async request(name,options,run){
        requests.push(Boolean(options.ifAvailable));
        if(requests.length===1)return run({});
        if(options.ifAvailable)return run(null);
        await new Promise(resolve=>{unlock=resolve;markWaiting();});return run({});
      }}}});
      const first=api.rotateIfDue(),other=api.rotateIfDue();
      await waiting;
      if(result==='success')document.cookie='rota_csrf=new';
      finish(new Response('{}',{status:result==='success'?200:503,headers:{'X-Session-Id':'session'}}));
      await first;unlock();await other;
      console.log(JSON.stringify({requests,sent,stamped:Number(storage.get(api.ROTATED))>1}));
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script, result],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {'requests': [True, True, False], 'sent': [['/auth/refresh', 'POST']],
                                     'stamped': result == "success"}

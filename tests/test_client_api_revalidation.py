"""maintenance: a big read revalidates with its ETag (the real compiled api.ts in Node, no DOM): the second read in a tab
sends If-None-Match and a 304 answers with the kept reply; sign-out forgets it; no read goes to the browser's HTTP
cache (cache 'no-store': kept replies live in this tab's memory only, so a reload reads in full)."""
import json
import os
import subprocess

import pytest


@pytest.mark.parametrize(("cookies", "token"), [
    ("rota_csrf=legacy", "legacy"),
    ("__Host-rota_csrf=secure", "secure"),
    ("rota_csrf=stale;\t__Host-rota_csrf=secure%3Dvalue", "secure=value"),
    ("__Host-rota_csrf=secure; rota_csrf=%ZZ", "secure"),
    ("other_rota_csrf=other; __Host-rota_csrf_backup=other; rota_csrf=local", "local"),
    ("rota_csrf=legacy; __Host-rota_csrf=%ZZ", ""),
    ("rota_csrf=legacy; __Host-rota_csrf=", ""),
    ("rota_csrf=%ZZ", ""),
    ("__Host-rota_csrf=%0D%0Ainvalid", ""),
    ("__Host-rota_csrf=invalid%0A", ""),
    ("unrelated=value", ""),
])
def test_mutation_uses_the_preferred_csrf_cookie_without_throwing(client_modules, cookies, token):
    script = f"const api=await import({json.dumps((client_modules/'api.js').as_uri())});" + """
      globalThis.document={cookie:process.argv[1]};
      globalThis.fetch=async(path,options)=>{
        console.log(JSON.stringify(options.headers.get('X-CSRF-Token')));
        return new Response('{}');
      };
      await api.request('/auth/refresh',{method:'POST'});
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script, cookies],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == token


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


@pytest.mark.parametrize("case", ["same", "same-rollout", "different", "unchanged", "abandoned", "still-expired", "unreachable"])
def test_pending_read_only_retries_after_confirmed_same_session_rotation(client_modules, case):
    script = f"const api=await import({json.dumps((client_modules/'api.js').as_uri())});" + """
      const scenario=process.argv[1], same=scenario.startsWith('same'), sent=[], expired=[];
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
        if(path==='/auth/session'&&scenario==='unreachable')throw new TypeError('no answer');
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
      const write=same?api.request('/api/write',{method:'POST',body:'{}'}).catch(e=>e.message):null;
      if(scenario==='same-rollout')document.cookie='rota_csrf=original; __Host-rota_csrf=next';
      else if(scenario!=='unchanged')document.cookie='rota_csrf=next';
      if(scenario==='abandoned')owner.abort();
      firstRead(fail());
      const readResult=await read;
      firstWrite?.(fail());
      const stream=same?await streamSession():null;
      console.log(JSON.stringify({sent,expired,read:readResult,write:await write,stream}));
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script, case],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    opened = ['/api/me', 'GET', None, None]
    read = ['/api/read', 'GET', 'original-session', None]
    proof = ['/auth/session', 'HEAD', 'original-session', 'next']
    if case in {"same", "same-rollout"}:
        write = ['/api/write', 'POST', None, 'original']
        assert got == {'sent': [opened, read, write, proof, read], 'expired': [], 'read': {'data': True},
                       'write': 'Your sign-in was renewed. Try saving again.', 'stream': True}
    elif case == "still-expired":
        assert got == {'sent': [opened, read, proof, read], 'expired': ['SESSION_EXPIRED'],
                       'read': 'SESSION_EXPIRED', 'write': None, 'stream': None}
    else:
        assert got['sent'] == [opened, read] + ([proof] if case in {"different", "unreachable"} else [])
        assert got['read'] == ('PAGE_LEFT' if case == "abandoned" else 'SESSION_EXPIRED')
        # The key has changed, and the server could not be asked about it: the session may still be good.
        assert got['expired'] == ([] if case in {"abandoned", "unreachable"} else ['SESSION_EXPIRED'])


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


REFRESH = """
      const [answer,ask]=process.argv.slice(1), sent=[], expired=[], timers=[], storage=new Map([[api.ROTATED,'1']]);
      globalThis.document={cookie:'rota_csrf=old',createElement:()=>({setAttribute(){},classList:{add(){},remove(){},contains:()=>false}})};
      globalThis.window=new EventTarget();
      window.addEventListener('session-expired',e=>expired.push(e.detail.code));
      globalThis.localStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)};
      const realSet=setTimeout;  // the one later question (ASK_AGAIN) is asked on demand
      globalThis.setTimeout=(f,ms)=>ms===3_000?(timers.push(f),0):realSet(f,ms);
      const headers={'X-Session-Id':'session'}, codes={401:'SESSION_EXPIRED',403:'CSRF_FAILED',429:'RATE_LIMITED',503:'UNAVAILABLE'};
      const refusal=status=>new Response(JSON.stringify({error:{code:codes[status],message:'Refused'}}),{status});
      globalThis.fetch=async path=>{
        sent.push(path);
        if(path==='/auth/refresh'){
          if(answer==='network')throw new TypeError('no answer');
          if(answer==='proxy')return new Response('<html>',{status:403});
          if(answer==='other-tab'){document.cookie='rota_csrf=new';return refusal(401);}
          if(answer!=='200')return refusal(Number(answer));
          document.cookie='rota_csrf=new';return new Response('{}',{headers});
        }
        if(path==='/auth/session')return new Response(null,{status:204,headers});
        if(path==='/api/ask'||path==='/api/export')return document.cookie==='rota_csrf=new'?new Response('{"data":true}'):refusal(403);
        return new Response('{}',{headers});
      };
      const {recentErrors}=await import(new URL('feedback_context.js',process.env.API_JS));
      const errors=()=>recentErrors().map(e=>e.message).filter(m=>m.includes('/auth/refresh'));
"""


def refresh(client_modules, body, *args):
    api = (client_modules / 'api.js').as_uri()
    script = f"const api=await import({json.dumps(api)});" + REFRESH + body
    out = subprocess.run(['node', '--input-type=module', '-e', script, *args], env={**os.environ, 'API_JS': api},
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize(("answer", "thrown", "recorded"), [
    ("200", None, []),
    ("401", [401, "SESSION_EXPIRED"], ["POST /auth/refresh · 401 SESSION_EXPIRED"]),
    ("403", [403, "CSRF_FAILED"], ["POST /auth/refresh · 403 CSRF_FAILED"]),
    ("429", None, ["POST /auth/refresh · 429 RATE_LIMITED"]),
    ("503", None, ["POST /auth/refresh · 503 UNAVAILABLE"]),
    ("network", None, ["POST /auth/refresh · no response"]),
    ("proxy", None, ["POST /auth/refresh · 403 UNEXPECTED_RESPONSE"]),
    ("other-tab", None, ["POST /auth/refresh · 401 SESSION_EXPIRED"]),
])
def test_due_renewal_reports_a_refusal_and_keeps_a_session_the_server_could_not_judge(client_modules, answer, thrown, recorded):
    """The start shows a thrown refusal as the sign-in. Every failure is recorded, sent once and asked again at the next open."""
    got = refresh(client_modules, """
      const thrown=await api.rotateIfDue().then(()=>null,e=>[e.status,e.code]);
      console.log(JSON.stringify({thrown,sent,errors:errors(),stamped:Number(storage.get(api.ROTATED))>1}));
    """, answer)
    assert got == {'thrown': thrown, 'sent': ['/auth/refresh'], 'errors': recorded, 'stamped': answer == '200'}


@pytest.mark.parametrize("ask", ["question", "download"])
@pytest.mark.parametrize("answer", ["200", "401", "403", "429", "503", "network"])
def test_a_question_whose_renewal_fails_ends_the_session_only_on_a_refusal(client_modules, answer, ask):
    """Busy, down or no answer: the page stays, one later question follows, and only then is the page covered."""
    got = refresh(client_modules, """
      await api.request('/api/me');
      const run=ask==='question'?api.request('/api/ask',{method:'POST',question:true,body:'{}'})
        :api.downloadBlob('/api/export',{method:'POST',body:{}});
      const said=await run.then(()=>null,e=>e.message),first=[...expired];
      await new Promise(done=>realSet(done,timers.length?1_050:0));  // FAULT_APART
      for(const f of timers.splice(0))f();
      await new Promise(done=>realSet(done,20));
      console.log(JSON.stringify({said,first,expired,renewals:sent.filter(p=>p==='/auth/refresh').length,waiting:timers.length}));
      process.exit(0);
    """, answer, ask)
    if answer == "200":
        assert got == {'said': None, 'first': [], 'expired': [], 'renewals': 1, 'waiting': 0}
    elif answer in {"401", "403"}:
        assert got.pop('said').startswith('Your sign-in needs renewing. Sign in again to continue the ')
        assert got == {'first': ['CSRF_FAILED'], 'expired': ['CSRF_FAILED'], 'renewals': 1, 'waiting': 0}
    else:
        assert got == {'said': 'Your sign-in could not be renewed just now. Try again in a moment.', 'first': [],
                       'expired': ['SIGN_IN_UNCHECKED'], 'renewals': 2, 'waiting': 0}


@pytest.mark.parametrize("case", ["adopt-new", "adopt-same", "reject-different", "still-expired"])
def test_recovery_probe_rebinds_only_after_adoption(client_modules, case):
    script = f"const api=await import({json.dumps((client_modules/'api.js').as_uri())});" + """
      const scenario=process.argv[1], sent=[], expired=[];
      globalThis.document={cookie:'rota_csrf=old'};
      globalThis.window=new EventTarget();
      window.addEventListener('session-expired',e=>expired.push(e.detail.code));
      const storage=new Map([[api.ROTATED,'1']]);
      globalThis.localStorage={getItem:k=>storage.get(k)??null,setItem:(k,v)=>storage.set(k,v)};
      const fail=()=>new Response(JSON.stringify({error:{code:'SESSION_EXPIRED',message:'Sign in again'}}),{status:401});
      let meCalls=0, finishPending;
      globalThis.fetch=async(path,options)=>{
        const headers=new Headers(options.headers);
        sent.push([path,options.method||'GET',headers.get('X-Session-Id')]);
        if(path==='/api/me'){
          meCalls++;
          if(meCalls===1)return new Response('{"identity_id":"same"}',{headers:{'X-Session-Id':'old-session'}});
          if(scenario==='still-expired')return fail();
          const id=scenario==='adopt-same'?'old-session':scenario==='reject-different'?'other-session':'new-session';
          const who=scenario==='reject-different'?'other':'same';
          return new Response(JSON.stringify({identity_id:who}),{headers:{'X-Session-Id':id}});
        }
        if(path==='/auth/session')return fail();
        if(path==='/api/pending')return new Promise(resolve=>{finishPending=resolve;});
        return new Response('{"ok":true}');
      };
      await api.request('/api/me');
      const beforeKey=api.sessionKey();
      const pending=api.request('/api/pending').catch(e=>e.code);
      if(scenario==='still-expired')document.cookie='';
      else if(scenario==='adopt-same')document.cookie='rota_csrf=rotated';
      else if(scenario==='reject-different')document.cookie='rota_csrf=other';
      else document.cookie='rota_csrf=new';
      let probeError=null, preAdoptKey=null, preAdoptStamped=null, account=null;
      try{
        const probed=await api.probeSession();
        account=probed.account.identity_id;
        preAdoptKey=api.sessionKey();
        preAdoptStamped=Number(storage.get(api.ROTATED))>1;
        await api.request('/api/before');
        if(scenario.startsWith('adopt-'))probed.adopt();
      }catch(e){probeError=e.code;}
      finishPending(fail());
      const pendingResult=await pending;
      await api.request('/api/after');
      console.log(JSON.stringify({
        sent, expired, probeError, account,
        preAdoptKeyChanged:preAdoptKey!==null&&preAdoptKey!==beforeKey,
        preAdoptStamped,
        keyChanged:api.sessionKey()!==beforeKey,
        stamped:Number(storage.get(api.ROTATED))>1,
        pendingResult,
      }));
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script, case],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    opened = ['/api/me', 'GET', None]
    pending = ['/api/pending', 'GET', 'old-session']
    before = ['/api/before', 'GET', 'old-session']
    if case == "adopt-new":
        assert got == {
            'sent': [opened, pending, opened, before, ['/api/after', 'GET', 'new-session']],
            'expired': [], 'probeError': None, 'account': 'same',
            'preAdoptKeyChanged': False, 'preAdoptStamped': False,
            'keyChanged': True, 'stamped': True, 'pendingResult': 'SESSION_CHANGED',
        }
    elif case == "adopt-same":
        assert got == {
            'sent': [opened, pending, opened, before, ['/api/after', 'GET', 'old-session']],
            'expired': [], 'probeError': None, 'account': 'same',
            'preAdoptKeyChanged': False, 'preAdoptStamped': False,
            'keyChanged': True, 'stamped': False, 'pendingResult': 'SESSION_CHANGED',
        }
    elif case == "reject-different":
        assert got == {
            'sent': [opened, pending, opened, before, ['/auth/session', 'HEAD', 'old-session'],
                     ['/api/after', 'GET', 'old-session']],
            'expired': ['SESSION_EXPIRED'], 'probeError': None, 'account': 'other',
            'preAdoptKeyChanged': False, 'preAdoptStamped': False,
            'keyChanged': False, 'stamped': False, 'pendingResult': 'SESSION_EXPIRED',
        }
    else:
        assert got == {
            'sent': [opened, pending, opened, ['/api/after', 'GET', 'old-session']],
            'expired': ['SESSION_EXPIRED', 'SESSION_EXPIRED'], 'probeError': 'SESSION_EXPIRED',
            'account': None, 'preAdoptKeyChanged': False, 'preAdoptStamped': None,
            'keyChanged': False, 'stamped': False, 'pendingResult': 'SESSION_EXPIRED',
        }


@pytest.mark.parametrize('path,method', [('/api/workspaces/r1', 'GET'), ('/api/workspaces/r1/reconcile-closures', 'POST')])
def test_a_finished_request_leaves_no_listener_on_the_pages_signal(client_modules, path, method):
    """The page's signal lives as long as the page: each request that ended, however it ended, lets go of it. One still on
    its way ends with the page."""
    script = f"const api=await import({json.dumps((client_modules/'api.js').as_uri())});" + """
      const {getEventListeners}=await import('node:events'), [path,method]=process.argv.slice(1);
      globalThis.document={cookie:'rota_csrf=synthetic'}; globalThis.window=new EventTarget();
      const page=new AbortController(), listening=()=>getEventListeners(page.signal,'abort').length, seen={};
      const replies={answered:()=>new Response('{"ok":true}'), refused:()=>new Response('{"error":{"code":"NO","message":"No"}}',{status:422}),
        broken:()=>{throw new TypeError('offline');}};
      for(const [name,reply] of Object.entries(replies)){
        let during; globalThis.fetch=async()=>{during=listening();return reply();};
        const ended=await api.request(path,{method,signal:page.signal}).then(()=>'answered',e=>e.code);
        seen[name]=[during,listening(),ended];
      }
      globalThis.fetch=(_,o)=>new Promise((_,no)=>o.signal.addEventListener('abort',()=>no(new DOMException('left','AbortError'))));
      const left=api.request(path,{method,signal:page.signal}).then(()=>'answered',e=>e.code);
      await 0; page.abort(); seen.left=[!!await left,listening()];
      console.log(JSON.stringify(seen));
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script, path, method], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert {name: got[name][:2] for name in ('answered', 'refused', 'broken')} == dict.fromkeys(('answered', 'refused', 'broken'), [1, 0]), got
    assert got['answered'][2] == 'answered' and got['refused'][2] == 'NO', got
    assert got['left'] == [True, 0], got


@pytest.mark.parametrize(('answers', 'how', 'covers', 'soon', 'late'), [
    (['fails', 'good'], '', [], 0, 0),
    (['fails', 'ended'], '', ['SESSION_EXPIRED'], 0, 6),
    (['fails', 'fails'], '', ['SIGN_IN_UNCHECKED'], 1, 6),
    (['hangs'], '', ['SIGN_IN_UNCHECKED'], 8, 14),
    (['hangs'], 'sleeps', ['SIGN_IN_UNCHECKED'], 1, 5),   # the computer slept for a minute: no timer ran, the clock on the wall did
    (['busy'], '', ['SIGN_IN_UNCHECKED'], 1, 6),
    (['busy', 'good'], '', [], 0, 0),                     # an overloaded server has not said that the session ended
    (['left', 'fails', 'good'], '', [], 0, 0),            # the page gave its read up; the next question met one brief fault
    (['fails', 'fails'], 'page left', [], 0, 0),          # its question does not follow to the next page
    (['fails', 'fails'], 'page left, the app asked too', ['SIGN_IN_UNCHECKED'], 1, 6),
], ids=['one brief fault', 'ended after a fault', 'fails twice', 'never answers', 'sleeps', 'always busy', 'busy once',
        'given up, then one fault', 'page left', 'page left, the app asked too'])
def test_a_page_whose_session_cannot_be_checked_is_covered_soon(client_modules, answers, how, covers, soon, late):
    """The key has changed, and the server cannot be asked about it. Reads sent in the same second are one fault, and later reads
    do not start the wait again. One second here is 50 ms, for the timers and for the clocks."""
    script = f"const answers={json.dumps(answers)},how={json.dumps(how)},api=await import({json.dumps((client_modules/'api.js').as_uri())});" + """
      const real=globalThis.setTimeout,scale=20,clock=performance.now.bind(performance);globalThis.setTimeout=(run,ms,...rest)=>real(run,(ms||0)/scale,...rest);
      const every=globalThis.setInterval;globalThis.setInterval=(run,ms,...rest)=>every(run,(ms||0)/scale,...rest);
      let slept=0;Date.now=()=>1e12+clock()*scale+slept;performance.now=()=>clock()*scale;const began=performance.now(),seconds=()=>(performance.now()-began)/1000,seen=[],bus=new EventTarget();
      globalThis.window=Object.assign(bus,{setTimeout:globalThis.setTimeout,clearTimeout});
      globalThis.document={cookie:'rota_csrf=first'};
      window.addEventListener('session-expired',e=>seen.push([e.detail.code,seconds()]));
      const headers={'X-Session-Id':'original-session'};let ended=false,proved=false,proofs=0,from=0;
      globalThis.fetch=async(path,options)=>{
        if(path==='/auth/session'){
          const answer=answers[Math.min(proofs++,answers.length-1)];
          // Every read of the first moment meets the same fault.
          if(proofs<=8&&seconds()-from<1&&answers[0]==='fails')throw new TypeError('no answer');
          if(answer==='hangs')return new Promise((_,no)=>options.signal.addEventListener('abort',()=>no(new DOMException('late','AbortError'))));
          if(answer==='busy')return new Response(null,{status:502});
          if(answer==='left')return new Promise((_,no)=>options.signal.addEventListener('abort',()=>no(new DOMException('left','AbortError'))));
          const now=answers[0]==='left'?answer:answers[1];if(now==='fails')throw new TypeError('no answer');
          proved=now==='good';return new Response(null,{status:proved?204:401,headers});}
        if(!ended||proved)return new Response('{}',{headers});
        return new Response(JSON.stringify({error:{code:'SESSION_EXPIRED',message:'ended'}}),{status:401});};
      await api.request('/api/me');
      ended=true;document.cookie='rota_csrf=second';from=seconds();
      const read=n=>api.request('/api/read?'+n,how.startsWith('page left')&&(n||how==='page left')?{signal:api.pageReadSignal()}:{}).catch(()=>{});
      if(how==='sleeps')real(()=>{slept=60_000;},1500/scale);
      if(how.startsWith('page left'))real(()=>api.leavePage(),1500/scale);
      if(answers[0]==='left'){const page=new AbortController();void api.request('/api/read',{signal:page.signal}).catch(()=>{});real(()=>page.abort(),500/scale);}
      else for(let n=0;n<8;n++)if(how==='page left')void read(n);else real(()=>void read(n),n*100/scale);  // all at once: a busy computer spreads timers over more than the second
      if(answers[0]==='hangs')for(let n=8;n<14;n++)real(()=>void read(n),(n-7)*1000/scale);
      await new Promise(done=>real(done,16_000/scale));
      console.log(JSON.stringify({codes:seen.map(([code])=>code),after:seen.map(([,at])=>at-from)}));process.exit(0);
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['codes'][:1] == covers, got
    assert all(soon <= at for at in got['after'][:1]) and all(at <= late for at in got['after'][:1]), got


def test_the_question_whether_the_session_holds_is_no_use_of_it(client_modules):
    """Asked of the one address the server does not count as use, about this page's own session only."""
    script = f"const api=await import({json.dumps((client_modules/'api.js').as_uri())});" + """
      const headers={'X-Session-Id':'original-session'},asked=[];let answer=()=>new Response('{}',{headers});
      globalThis.window=new EventTarget();globalThis.document={cookie:'rota_csrf=first'};
      globalThis.fetch=async(path,o)=>{asked.push([path,o.method||'GET',new Headers(o.headers).get('X-Session-Id')]);return answer();};
      const seen=[await api.sessionHolds()];await api.request('/api/me');asked.length=0;
      for(answer of [()=>new Response(null,{status:204,headers}),()=>new Response(null,{status:204,headers:{'X-Session-Id':'other'}}),
        ()=>new Response(null,{status:401}),()=>new Response(null,{status:503}),()=>{throw new TypeError('no answer');},
        ()=>new Response('<html>',{headers:{'Content-Type':'text/html'}})])seen.push(await api.sessionHolds());
      const real=globalThis.setTimeout;globalThis.setTimeout=(run,ms)=>real(run,ms/1000);  // a minute without an answer
      globalThis.fetch=(path,o)=>new Promise((_,no)=>o.signal.addEventListener('abort',()=>no(new DOMException('late','AbortError'))));
      seen.push(await api.sessionHolds());
      console.log(JSON.stringify({seen,asked:[...new Set(asked.map(String))]}));
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {'seen': [False, True, False, False, None, None, None, None], 'asked': ['/auth/session,HEAD,original-session']}

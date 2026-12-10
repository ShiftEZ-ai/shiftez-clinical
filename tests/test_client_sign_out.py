"""maintenance, truthful sign-out (the real compiled api.ts in Node, no DOM): logout() forgets everything kept for the account
before the server answers, sends one request however often it is asked, says ended only on a 2xx or a 401 (the session
already gone), and says not ended on a refusal or after SIGN_OUT_TIMEOUT_MS without an answer. app.ts signOut is the one
path every Sign out control takes, and it forgets the page and the device's keys before it waits."""
import json
import re
import subprocess
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / 'apps/web/src/app.ts'

# A fake clock (the timeout fires on demand), a cached read to forget and a logout the test answers when it chooses.
SETUP = ("globalThis.document={cookie:''};globalThis.window=globalThis;const timers=[];const realSet=setTimeout;"
         "Object.defineProperty(globalThis,'navigator',{value:{},configurable:true});"
         "globalThis.setTimeout=(f,ms)=>{if(ms===m.SIGN_OUT_TIMEOUT_MS){timers.push(f);return 0;}return realSet(f,ms);};"
         "const sent=[];let answer=null;"
         "globalThis.fetch=(p,o)=>{const h=new Headers(o.headers),tag=h.get('If-None-Match');sent.push({p,method:o.method||'GET',tag,csrf:h.get('X-CSRF-Token')});"
         "if(p!=='/auth/logout')return Promise.resolve(new Response(JSON.stringify({x:1}),{status:200,headers:{ETag:'\"v1\"'}}));"
         "return new Promise((ok,fail)=>{answer=ok;o.signal?.addEventListener('abort',()=>fail(new DOMException('aborted','AbortError')));});};")


def run(client_modules, body):
    script = (f"const m=await import({json.dumps((client_modules / 'api.js').as_uri())});{SETUP}"
              f"const out=await (async()=>{{{body}}})();console.log(JSON.stringify(out));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_everything_kept_is_forgotten_before_the_server_answers(client_modules):
    got = run(client_modules, "let forgot=0;m.onSessionReset(()=>forgot++);await m.get('/api/catalogues');const key=m.sessionKey();"
                              "const p=m.logout();const at={forgot,changed:m.sessionKey()!==key,signingOut:m.signingOutNow()};"
                              "await m.get('/api/catalogues');answer(new Response('{}',{status:200}));await p;"
                              "return {at,reread:sent[2].tag};")
    assert got['at'] == {'forgot': 1, 'changed': True, 'signingOut': True}
    assert got['reread'] is None  # the kept reply (its ETag) went with the session: the next read is in full


def test_one_request_however_often_it_is_asked(client_modules):
    got = run(client_modules, "const a=m.logout(),b=m.logout();answer(new Response('{}',{status:200}));"
                              "const [x,y]=await Promise.all([a,b]);return {same:a===b,x,y,posts:sent.filter(s=>s.p==='/auth/logout').length};")
    assert got == {'same': True, 'x': {'ended': True}, 'y': {'ended': True}, 'posts': 1}


def test_ended_only_when_the_server_says_so(client_modules):
    got = run(client_modules, """const results=[];
      for(const [status,body] of [[200,'{"end_session_url":"https://idp.example/end"}'],[401,'{"error":{"code":"NOT_SIGNED_IN","message":"x"}}'],
                                   [500,'{"error":{"code":"INTERNAL_ERROR","message":"x"}}']]){
        const p=m.logout();answer(new Response(body||null,{status}));results.push(await p);}
      return results;""")
    assert got == [{'ended': True, 'endSession': 'https://idp.example/end'}, {'ended': True},
                   {'ended': False}]


def test_no_answer_in_time_is_not_a_sign_out_and_a_retry_sends_again(client_modules):
    got = run(client_modules, "const p=m.logout();timers.shift()();const first=await p;const after=m.signingOutNow();"
                              "const q=m.logout();answer(new Response('{}',{status:200}));"
                              "return {first,after,second:await q,posts:sent.filter(s=>s.p==='/auth/logout').length,limit:m.SIGN_OUT_TIMEOUT_MS};")
    assert got == {'first': {'ended': False}, 'after': False, 'second': {'ended': True}, 'posts': 2, 'limit': 20000}


def test_every_sign_out_control_takes_the_one_path_and_it_forgets_first():
    src = APP.read_text(encoding='utf-8')
    assert src.count('logout()') == 1, 'app.ts calls logout() only from signOut'
    body = re.search(r'async function signOut\(tellTabs=true\)\{(.*?)\n\}\n', src, re.S).group(1)
    wait = body.index('logout()')
    for forget in ('forgetSession()', 'signedOut()', 'clearPrefs()', 'forgetPhoneContinue()', 'clearTableViews()',
                   'forgetRecent()', 'forgetPanelWidths()', 'forgetDeviceMemory()', 'writeAddress(', 'root.replaceChildren('):
        assert -1 < body.index(forget) < wait, f'{forget} runs before the server is asked'
    assert body.index('if(answer.ended){await showLogin()') > wait  # sign-in only after the server's word
    for control in re.findall(r"'Sign out'[^\n]{0,120}", src):
        assert 'signOut()' in control, control
    assert "new BroadcastChannel('fmuc-session')" in src and "postMessage('signing-out')" in src
    assert body.index('localStorage.setItem(SIGNED_OUT_AT') < wait  # a tab restored from the page cache can tell
    restore = src[src.index("window.addEventListener('pageshow'"):][:900]
    assert 'if(!me){location.reload();return;}' in restore and 'signedOutSince()' in restore and "fetch('/api/me'" in restore


STALE = "document.cookie='rota_csrf=stale';const csrf=()=>sent.filter(s=>s.p==='/auth/logout').map(s=>s.csrf);"
CSRF = "new Response(JSON.stringify({error:{code:'CSRF_FAILED',message:'x'}}),{status:403})"


def test_sign_out_waits_for_renewal_and_uses_the_current_csrf_token(client_modules):
    got = run(client_modules, STALE + """
      let release;
      Object.defineProperty(globalThis,'navigator',{value:{locks:{request:(name,options,run)=>new Promise(ok=>{
        release=()=>ok(run());})}}});
      const p=m.logout(),before=csrf();
      document.cookie='rota_csrf=fresh';release();
      answer(new Response('{}',{status:200}));
      return {before,r:await p,csrf:csrf()};
    """)
    assert got == {'before': [], 'r': {'ended': True}, 'csrf': ['fresh']}


def test_a_stale_csrf_token_is_renewed_and_the_sign_out_sent_again(client_modules):
    """The next sign-out is a fresh click after renewal. The refused sign-out sends just once."""
    got = run(client_modules, STALE + f"const p=m.logout();answer({CSRF});const first=await p,after=csrf();"
                              "document.cookie='rota_csrf=fresh';"
                              "const q=m.logout();answer(new Response('{}',{status:200}));"
                              "return {first,after,second:await q,csrf:csrf(),renewals:sent.filter(s=>s.p==='/auth/refresh').length};")
    assert got == {'first': {'ended': False}, 'after': ['stale'], 'second': {'ended': True},
                   'csrf': ['stale', 'fresh'], 'renewals': 0}


def test_a_failed_renewal_says_not_signed_out_and_try_again_renews_first(client_modules):
    got = run(client_modules, STALE + """
      let locks=0,release;
      Object.defineProperty(globalThis,'navigator',{value:{locks:{request:(name,options,run)=>{
        if(++locks===1)return Promise.reject(new DOMException('aborted','AbortError'));
        return new Promise(ok=>{release=()=>ok(run());});
      }}}});
      const first=await m.logout(),retry=m.logout(),before=csrf();
      document.cookie='rota_csrf=fresh';release();
      answer(new Response('{}',{status:200}));
      return {first,before,second:await retry,csrf:csrf(),locks};
    """)
    assert got == {'first': {'ended': False}, 'before': [], 'second': {'ended': True},
                   'csrf': ['fresh'], 'locks': 2}


def test_the_time_limit_covers_a_renewal_that_never_answers(client_modules):
    got = run(client_modules, STALE + """
      Object.defineProperty(globalThis,'navigator',{value:{locks:{request:()=>new Promise(()=>{})}}});
      const p=m.logout();timers.shift()();
      return {r:await p,signingOut:m.signingOutNow(),csrf:csrf()};
    """)
    assert got == {'r': {'ended': False}, 'signingOut': False, 'csrf': []}


def test_sign_out_stops_background_job_polling_and_aborts_in_flight_job_reads(client_modules):
    """S-40: signing out clears awaitJob's poll timer and aborts in-flight status reads cleanly with no SESSION_CHANGED error."""
    got = run(client_modules, """
      const tick = () => new Promise(r => realSet(r, 0));
      const jobTimers = new Map();
      let nextId = 1, aborted = 0, jobCalls = 0, jobAnswer = null;
      const prevSet = globalThis.setTimeout, prevClear = globalThis.clearTimeout;
      globalThis.setTimeout = (f, ms) => {
        if (ms === 5000) { const id = nextId++; jobTimers.set(id, f); return id; }
        return prevSet(f, ms);
      };
      globalThis.clearTimeout = (id) => {
        if (jobTimers.has(id)) { jobTimers.delete(id); return; }
        return prevClear(id);
      };
      const prevFetch = globalThis.fetch;
      globalThis.fetch = (p, o) => {
        if (p.startsWith('/api/jobs/')) {
          jobCalls++;
          return new Promise((ok, fail) => {
            jobAnswer = ok;
            o.signal?.addEventListener('abort', () => { aborted++; fail(new DOMException('aborted', 'AbortError')); });
          });
        }
        return prevFetch(p, o);
      };
      // Case 1: sign out while awaitJob is waiting on its poll timer.
      const wait1 = m.awaitJob({id: 'job-timer', status: 'running'}, {every: 5000});
      await tick();
      const pendingBeforeSignOut = jobTimers.size;
      const out1 = m.logout();
      const res1 = await wait1;
      answer(new Response('{}', {status: 200}));
      await out1;
      const pendingAfterSignOut = jobTimers.size;
      const watchedAfter1 = m.watchedJobs();
      // Case 2: sign out while awaitJob's /api/jobs/.../status fetch is in flight.
      const wait2 = m.awaitJob({id: 'job-inflight', status: 'running'}, {every: 5000});
      await tick();
      const fn = [...jobTimers.values()][0];
      jobTimers.clear();
      fn();
      await tick();
      const callsBeforeAbort = jobCalls;
      const out2 = m.logout();
      const res2 = await wait2;
      answer(new Response('{}', {status: 200}));
      await out2;
      return {pendingBeforeSignOut, pendingAfterSignOut, res1, watchedAfter1, callsBeforeAbort, aborted, res2, watchedAfter2: m.watchedJobs()};
    """)
    assert got == {
        'pendingBeforeSignOut': 1,
        'pendingAfterSignOut': 0,
        'res1': None,
        'watchedAfter1': [],
        'callsBeforeAbort': 1,
        'aborted': 1,
        'res2': None,
        'watchedAfter2': [],
    }


def test_sign_out_tears_down_background_job_checks_in_app():
    """S-40: forgetSession clears every background check and panel poll timer, and background loads ignore SESSION_CHANGED."""
    src = APP.read_text(encoding='utf-8')
    forget = re.search(r'function forgetSession\(\)\{(.*?)\n\}\n', src, re.S).group(1)
    for token in ('stopPanelPoll', 'checkDueTimer', 'checkSettleTimer', 'recheckTimer', 'burstTimer', 'streamTimer'):
        assert token in forget, f'{token} must be cleared in forgetSession()'
    # The background panel load (and the open reload it may replay) ignores SESSION_CHANGED.
    panel_load = re.search(r'void panelLoad\.then\(r=>\{reloadScheduling=r;(.*)\},e=>\{if\(!sessionChanged\(e\)\)reportError\(e\);\}\);\n', src)
    assert panel_load, 'the background panel load must ignore SESSION_CHANGED'
    assert 'void r(true)' not in panel_load.group(1) or 'catch(e=>{if(!sessionChanged(e))reportError(e);})' in panel_load.group(1)
    assert 'inboxPulse(pulse.unread,pulse.push_enabled===true).catch(e=>{if(!sessionChanged(e))reportError(e);})' in src

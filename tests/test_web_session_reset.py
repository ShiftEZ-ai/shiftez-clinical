"""Per-account reads in the web client are forgotten on sign-out or account switch (review #571 item 3).

Every module keeps its account-specific memory in module state; api.ts clearSessionState() runs each module's
onSessionReset callback. This checks the known per-account caches are registered there, so a new sign-in never draws
the previous account's data (the Access read was not)."""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "apps" / "web" / "src"

# module -> caches its onSessionReset callbacks must forget
CACHES = {
    "app.ts": ["keptAccess", "accessRead", "academicCache", "liveChecks", "pillCounts", "draftChoice", "draftMaps",
               "baselineDriftCache", "missingCatalogueIds"],
    "baseline_drift.ts": ["seenInputs"],  # its epoch is a counter: keys from a past account are cleared with baselineDriftCache
    "planner_week.ts": ["ruleCache"],  # held fill asks: asks.reset(), guarded in test_web_ssot_guards.py
    "planner_why.ts": ["cache"],
    "person_timeline.ts": ["available"],
    "requests.ts": ["choiceNames"],
    "rule_catalogue.ts": ["proposedDrafts", "pendingLines", "schema", "drafts", "checked"],
}

# module -> caches its reset forgets through a helper another module owns: (helper module, helper, caches)
FORGETTERS = {
    "app.ts": [("person_label.ts", "forgetNames", ["codeCache", "levelCache"])],
}


def resets(text):
    """Return every onSessionReset(...) argument body in a module, joined."""
    parts = []
    for m in re.finditer(r"onSessionReset\(", text):
        depth, i, start, quote = 1, m.end(), m.end(), ""
        while i < len(text) and depth > 0:
            ch = text[i]
            if quote:
                if ch == "\\" and i + 1 < len(text):
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
            elif ch in ("'", '"', "`"):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        parts.append(text[start:i - 1 if depth == 0 else i])
    return " ".join(parts)


def test_resets_parses_full_callback_without_leaking_past_close():
    sample = "onSessionReset(()=>{" + ("x=null;" * 60) + "lateCache.clear();});outsideCache=null;"
    body = resets(sample)
    assert "lateCache.clear()" in body
    assert "outsideCache=null" not in body


def test_per_account_caches_are_forgotten_on_session_reset():
    for module, names in CACHES.items():
        body = resets((SRC / module).read_text(encoding="utf-8"))
        missing = [n for n in names if not re.search(rf"\b{n}(\s*=\s*null|\.clear\(\))", body)]
        assert not missing, f"{module}: not forgotten on session reset: {missing}"
    for module, helpers in FORGETTERS.items():
        body = resets((SRC / module).read_text(encoding="utf-8"))
        for owner, helper, names in helpers:
            assert f"{helper}()" in body, f"{module}: session reset does not call {helper}()"
            src = (SRC / owner).read_text(encoding="utf-8")
            definition = src[src.index(f"const {helper}="):][:300].split(chr(10), 1)[0]
            missing = [n for n in names if not re.search(rf"\b{n}\s*=\s*null", definition)]
            assert not missing, f"{owner}: {helper}() does not forget {missing}"


def test_schedule_leave_uses_the_shared_cache_cleared_on_session_reset():
    schedule = (SRC / "schedule.ts").read_text(encoding="utf-8")
    start = schedule.index("export function scheduleLeave(")
    assert "return keptRead(" in schedule[start:schedule.index("\n}", start)]

    api = (SRC / "api.ts").read_text(encoding="utf-8")
    reset = api.split("export function clearSessionState()", 1)[1].splitlines()[0]
    assert "forgetKept()" in reset
    forget = api.split("const forgetKept=", 1)[1].splitlines()[0]
    assert "keptGroups.values()" in forget
    assert all(f"g.{name}.clear()" in forget for name in ("entries", "running", "queued"))


def test_sign_in_screen_clears_the_session():
    app = (SRC / "app.ts").read_text(encoding="utf-8")
    show_login = app[app.index("async function showLogin("):]
    assert "forgetSession()" in show_login[:show_login.index("\nasync function ", 1)]
    forget = app[app.index("function forgetSession("):]
    body = forget[:forget.index("\n/**")]
    assert "clearSessionState()" in body
    for name in ("scheduleExport", "scheduleSettings", "exportRota", "plannerTargets"):
        assert re.search(rf"\b{name}\s*=\s*null", body), f"app.ts: forgetSession() does not clear {name}"
    assert re.search(r"\bexportSessions\s*=\s*\[\]", body), "app.ts: forgetSession() does not clear exportSessions"

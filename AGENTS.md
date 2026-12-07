# Agent rules

If this file disagrees with code or config, code wins; fix this file in the same PR.

## Project facts
- Repo ShiftEZ-ai/shiftez-clinical (main); private board https://github.com/orgs/ShiftEZ-ai/projects/2, brief in its README; release plan: [milestones](https://github.com/ShiftEZ-ai/shiftez-clinical/milestones), never copied.
- UI project: yes. Leads: "ShiftEZ Master|Delivery|QA|Design". Envs: ci, dev, release-candidate install, production; staging: none. No other repos.
- Links: [DELIVERY.md](DELIVERY.md), [DESIGN.md](DESIGN.md); engineering standard, orchestration skill (private, session hooks)

## Product, vision and goal
Rota planning, rules, CP-SAT scheduling, review, approval, publication, fairness and preferences for any clinical department, none built in. 1–3 years: one clinical-first hosted service for many orgs, all staff on phones.

Each feature supports many deployments/orgs, isolates tenants, stores rules/settings/org differences as data, preserves safety and reports solver status. Scale near-linearly (≥150 people, ≥500 sessions/mo, ~1,000 versioned rules, years of publications). Staff jobs on phone, admin on both; personal-data reads limited by role, agent and integration.

Now: ~150-person department, fast on desktop/phone. Admins manage people, access, requests, rules, announcements and manual/auto rotas. Staff (phone) view schedules, duties and colleagues (permitted contacts), send requests/swaps, read announcements and sync calendars.

## Hard limits
1. Safety kinds in `ALWAYS_MANDATORY_KINDS` (incl. duty-run rest, consecutive duty caps) are mandatory, never relaxed. Why: unsafe rotas. Instead: reject advisory authoring; one effective-severity function enforces stored safety rules as mandatory. Only cover targets may be advisory (show weaker status). Report CP-SAT status verbatim (OPTIMAL, FEASIBLE, INFEASIBLE, UNKNOWN); feasible is not optimal and never weakens constraints. `tests/test_mandatory_safety_rules.py`, `tests/test_mandatory_duty_runs.py`, `tests/test_cp_sat_generation.py`, `tests/test_golden_scenarios.py`, `tests/scenarios/golden/v1/known-gaps.json`.
2. Isolate organisation records. Why: privacy. Instead: follow `packages/contracts/tenancy.py`. `tests/test_organisation_isolation.py`.
3. Never edit/rename/delete landed migrations or erase production data on release. Why: durability. Instead: new migration. Real-data deletes/rewrites need separate explicit owner approval. `migrations/safety.py`, `.github/scripts/working_policy.py`, `tests/test_data_safety.py`.
4. No private facts or derivatives (digests, prefixes, re-encodings) in public repo/GitHub: personal names, institutions, departments, hosts, addresses, ports, providers, host-shaped names, internal paths, private repo names, secrets, real data. No README, product descriptions, screenshots, roadmaps, user guides, marketing or deployment details. Only synthetic test-failure captures in CI for ≤7 days, never scheduled or route captures. Why: public writes are permanent. Instead: people by role (samples: role labels, names already in tests), synthetic data only, private facts in private brief. `scripts/privacy_check.py`, `tests/test_readme_empty.py`.
5. Critical changes need one independent review. Why: irreversible, silent or public failure. Instead: DELIVERY.md § Review; others merge unreviewed on green checks. Publisher gates verdicts until CI (issue 2261).

## Commands
- Set up: `npm ci`; `pip install --require-hashes -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock`
- Web build `npm run build`; API and worker `python scripts/dev.py`; after schema changes `npm run contracts`
- Lint `python -m ruff check --select F821,F822,F823 .`; `npm run typecheck`; formatter pending (DELIVERY.md § Deviations); fast checks `npm run check`; affected tests `python scripts/affected_tests.py --run`; one file `python -m pytest tests/test_data_safety.py -m "not (browser or postgres or cpu_budget or wall_benchmark)"`; full suite: hosted CI only

## Single sources
- One definition per concept. Checks use `conditions.active_rules` (`packages/domain/conditions.py`, web `apps/web/src/conditions.ts`); vanilla TS client, UI helpers `apps/web/src/dom.ts`.
- `packages/contracts/schemas.py` generates `apps/web/src/generated.ts`; never duplicate kinds, fields, limits or `ROLE_NAMES` in frontend. Brand strings only in `BRANDING_DEFAULTS`.

## Must-follow rules
- Budgeted PR watches only for actionable results (fix, revert, critical verdict); else App readback + armed auto-merge. Act on red ≤1 h, clear before new PRs, close on Done issues.
- PRs, commits, tests, findings: DELIVERY.md § Branching and merging, § Test policy. UI: DESIGN.md (CSP: no inline styles).
- Block on stopped core jobs, lost/exposed data or broken safety rules only. Record the rest. Parallelise independent work with file owners.
- Follow checkout rules; ask only on scope conflicts; cite official docs; challenge rules for user, developer and agent experience.
- Smallest correct change; reuse helpers; no speculative abstraction or bug workarounds. Mark documented shortcuts `ponytail:` with limit and upgrade path.
- Domain readers/evaluators (rule lines, conditions, validation, score, solver) never mutate caller snapshots; return caches/findings or copy.
- No institution, department, clinic, rank or person specifics. External department importers; generic import needs none.
- Rules/settings span (person, rank, skill, programme, rotation type, cohort, tag, clinic, location + descendants, duty type, weekday, time) at duty time.
- Edit operator settings in-app (defaults, validation, Undo, audit). Other values in env/config only.
- One rule per idea (min, max, target), one scope; differences are lines. Person facts and protected time are data. Ignore retired versions. Same *where*: most specific *who* wins (person > rank/programme/tag/skill > everyone). Different *where*: all apply.
- Mandatory rules are hard constraints; advisory rules score. Only rota adjustments, person exceptions, target overrides and approved more specific lines relax rules. Apply all matches; strictest binds.
- Previews/trial writes save after state (snapshot or all inputs) in savepoint before rollback. Missing inputs fail.
- Propose, independently approve, activate rule changes (audited, Undo). Departments may grant audited, time-bound self-approval; justify, announce and mark Self-approved.

## Who decides
- Owner only: money, owner-granted access (incl. admin), production deploys, release dates, real-data destruction, private publication, project closure.
- Master Lead: safety, approvals, exceptions, this file. Design Lead: DESIGN.md principles/mockups. Delivery Lead: release/data safety.

## Critical changes (hard limit 5)
- Path patterns for all 6 classes (data loss, exposure, approval separation, clinical safety, merge gates, production) are in `ci/review_required_paths.txt` (incl. dependency/install files).
- Non-path triggers: `PERMISSIONS`/`SAFETY_*`/`safety_rule()`; API changes to personal-data visibility; other install scripts; deleting/skipping/weakening a test; production deploys.

## Data safety
- DELIVERY.md § Data retention (evidence, personal data, leavers, cleanup) and § Environments.

## Privacy
- Changed values update all assertions and derivatives (initials, codes, sort keys, slugs, digests).
- Never print or commit secrets or credential files or type passwords in automation. Private material: stop, report, never fix it in public.

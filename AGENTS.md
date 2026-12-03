# Rules for agents

Where this file and the code or configuration disagree, the code wins; fix this file in the same PR.

## Project facts
- Repo https://github.com/ShiftEZ-ai/shiftez-clinical (main); private board https://github.com/orgs/ShiftEZ-ai/projects/2, brief in its README; release plan: milestones, never copied
- UI project: yes. Leads: "ShiftEZ Master|Delivery|QA|Design". Environments ci, dev, release-candidate install and production. Staging is switched off (DELIVERY.md § Environments). No other repos.
- Links: DELIVERY.md, DESIGN.md; engineering standard and orchestration skill (private; session hooks)

## Product, vision and current goal
A clinical rota product (planning, rules, CP-SAT auto-scheduling, review, approval, publication, fairness, preferences) for any clinical department, none built in. Vision (1-3 years): one hosted service for many organisations, clinical first, every employee on a phone.

Built for the long run (every feature): many organisations, each record isolated in one, none assuming one department or deployment; rules, settings and organisation differences are data, not code; safety never weakens, solver status is always true; roughly linear processing (≥150 people, ≥500 sessions/month, ~1,000 rules with history, years of publications); employee jobs on a phone, admin jobs on desktop and phone; each role, agents and integrations too, reads only permitted personal data.

Current goal: one ~150-person department, fast on desktop and phone: admins manage people, access, requests, rules, announcements and rotas (by hand or auto-scheduled); employees, by phone, see their schedule, any duty or colleague (contacts within contact privacy), send requests and swaps, read announcements, sync a calendar.

## Hard limits
1. Safety kinds (restriction, minimum rest, next-day combination, supervision, minimum cover, maximum people) are mandatory and never relaxed: authoring refuses advisory; stored advisory ones are enforced as mandatory via one effective-severity function. CP-SAT status is reported as is (OPTIMAL, FEASIBLE, INFEASIBLE, UNKNOWN); feasible is not optimal and never weakens a mandatory constraint. Why: either silently allows an unsafe rota. Instead: only a cover target may be advisory; show the weaker status. Check: `tests/test_mandatory_safety_rules.py`, `tests/test_cp_sat_generation.py`, `tests/test_golden_scenarios.py` (gaps: `tests/scenarios/golden/v1/known-gaps.json`).
2. No record reaches another organisation. Why: it exposes personal data. Instead: follow `packages/contracts/tenancy.py`. Check: `tests/test_organisation_isolation.py`.
3. Migrations only add (never edit, rename or delete a landed one); a release never erases production data. Why: data must survive every deploy. Instead: a new migration; deleting or rewriting real data needs the owner's separate, explicit yes. Check: `migrations/safety.py`, `.github/scripts/working_policy.py` (CI), `tests/test_data_safety.py`.
4. Public text (repository, GitHub) holds nothing private or derived from it (digests, prefixes, re-encodings): personal names, institutions, departments, hosts, addresses, ports, providers, host-shaped names, internal paths, private repo names, secrets, real data; no README, product description, screenshots, roadmap, user guides or marketing (except synthetic failure evidence a test run uploads as a CI artifact kept 7 days or less: screenshots, traces, captures; never scheduled or route screenshot sets); nothing shows where it runs. Why: the repository is public (proprietary, source-visible) and every write is permanent. Instead: people by role (samples: role labels, names already in tests); synthetic data, never from a real roster; private facts in the private brief. Check: `scripts/privacy_check.py` (CI), `tests/test_readme_empty.py`.
5. A critical-path change (below) lands only after one independent review (DELIVERY.md § Review); others merge on green required checks. Why: its failure is irreversible, silent or public. Check: the publisher's verdict gate until issue 2261 adds CI.

## Commands
- Set up: `npm ci`; `pip install --require-hashes -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock`
- Build web `npm run build`; run API and worker `python scripts/dev.py`; after a schema change `npm run contracts`
- Lint `python -m ruff check --select F821,F822,F823 .`; `npm run typecheck`; no formatter; fast checks `npm run check`; affected tests `python scripts/affected_tests.py --run`; one file `python -m pytest tests/test_x.py -m "not (browser or postgres or cpu_budget or wall_benchmark)"` (postgres: DELIVERY.md § Test policy); full tests: hosted CI only

## Single sources
- One definition per concept: rule conditions `packages/domain/conditions.py` (frontend `apps/web/src/conditions.ts`), read via `conditions.active_rules` by every check; UI helpers `apps/web/src/dom.ts`; vanilla TypeScript client.
- `packages/contracts/schemas.py` generates `apps/web/src/generated.ts`; never copy kinds, fields, limits or `ROLE_NAMES` into the frontend. Brand strings only in `BRANDING_DEFAULTS`.

## Must-follow rules
- Every open PR is watched by its lane; a red PR gets action within 1 h; a lane finishes or closes its open PRs before opening new ones; a PR whose issue is Done is closed.
- PR, commit, test and finding rules: DELIVERY.md § Branching and merging, § Test policy. UI: DESIGN.md (CSP: no inline styles).
- Only real blockers block (stopped core job, lost or exposed data, broken safety rule); record the rest. Parallelise independent work; clear file owners.
- Follow the checkout's rules; ask only on a real scope conflict; cite official docs; challenge instructions, this file too, for user, developer and agent experience.
- Smallest correct change; reuse helpers; no speculative abstraction; mark a shortcut `ponytail:` with its ceiling and upgrade path.
- Domain readers and evaluators (rule lines, conditions, validation, score, solver) never write into the caller's snapshot; per-evaluation caches and findings go on their own copy or are returned.

Product:
- General: nothing specific to an institution, department, clinic, rank or person; department importers live outside the repo; generic import needs none.
- Dynamic: rules and settings apply on every dimension (person, rank, skill, programme, rotation type, cohort, tag, clinic, location with descendants, duty type, weekday, time) at the duty's moment.
- Configurable: operator settings are edited in-app (defaults, validation, Undo, audit); other values in environment or config, never source.
- One rule per idea (minimum, maximum, target together; scope set once); differences are lines; person facts and protected time are data; retired versions never count. Same *where*: the most specific *who* wins (person › rank/programme/tag/skill › everyone); different *where*: all apply.
- Mandatory rules are hard constraints, advisory ones scored. Only rota adjustments, person exceptions, target overrides and approved more specific lines relax a rule; all matching lines apply, the strictest binds.
- A preview or trial write captures its 'after' state (snapshot or all inputs) in the savepoint before rollback; a missing input fails it.
- Rule changes: propose, approve (another person), activate; audited, undoable. A department may grant audited, time-bound self-approval; each use has a reason, is announced and marked Self-approved.

## Who decides
- Owner only: money; access he grants (admin too); secrets; production deploys; destructive operations on real data; publishing private things; closing the project.
- Master Lead: safety, approval and exception rules; this file. Design Lead: DESIGN.md principles and mockups. Delivery Lead: release and data-safety policy.

## Critical changes (one independent review before landing)
- Data loss: `migrations/`, commands deleting or rewriting data, retention, audit and history tables (`packages/contracts/audit.py`, `apps/api/services/audit_log.py`), backups, restore.
- Data exposure: `apps/api/` (sign-in, permissions, encryption, personal-data read filtering, people and contact reads, calendar feeds, notifications); API shapes or queries changing what personal data a role sees; exports, prints, messages with personal data; new dependencies or install scripts; publishing anything; network or access control.
- Approval separation: `apps/api/services/independence.py`, `apps/api/services/reviews.py`.
- Clinical safety: `packages/domain/`, `packages/contracts/rule_catalogue.py`, `packages/contracts/schemas.py` (`SAFETY_*`, `safety_rule()`, `PERMISSIONS`).
- Merge gates: `.github/`, `.githooks/`, `ci/`, `scripts/privacy_check.py`, `tests/quarantine.json`, test-runner and build configuration, `package.json` scripts, deleting, skipping or weakening a test.
- Production: `infra/`, `apps/api/settings.py`, production deploys.

## Data safety
- Evidence, personal data, leavers, cleanup: DELIVERY.md § Data retention; environment data: § Environments.

## Privacy
- A changed value updates every assertion and derived form (initials, codes, sort keys, slugs, digests).
- Never print or commit secrets or credential files; never type passwords in automation. Found something private: stop and report it, never fix it with a public commit.

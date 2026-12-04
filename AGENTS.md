# Rules for agents

Follow code and config over this file. Fix conflicts here in the same PR.

## Project facts
- Repo https://github.com/ShiftEZ-ai/shiftez-clinical (main); private board https://github.com/orgs/ShiftEZ-ai/projects/2, brief in its README; release plan: milestones, never copied
- UI project. Leads "ShiftEZ Master|Delivery|QA|Design". Environments ci, dev, release-candidate install, production. Staging off (DELIVERY.md § Environments). Sole repo.
- DELIVERY.md, DESIGN.md. Session hooks supply the private engineering standard and orchestration skill.

## Product, vision and current goal
Clinical rota product (planning, rules, CP-SAT auto-scheduling, review, approval, publication, fairness, preferences) for any clinical department, none built in. Vision (1-3 years): one hosted multi-organisation service, clinical first, every employee on a phone.

Every feature serves many organisations, isolates each record in one and assumes no single department or deployment. Rules, settings and organisation differences live only in data. Never weaken safety. Report true solver status. Process roughly linearly (≥150 people, ≥500 sessions/month, ~1,000 rules with history, years of publications). Employee jobs on phones, admin jobs on desktop and phone. Roles, agents and integrations read only permitted personal data.

Current goal: one ~150-person department, fast on desktop and phone. Admins manage people, access, requests, rules, announcements and manual or auto-scheduled rotas. On phones, employees see their schedule, any duty or colleague (contacts subject to privacy), send requests and swaps, read announcements and sync a calendar.

## Hard limits
1. Safety kinds (restriction, minimum rest, next-day combination, supervision, minimum cover, maximum people) are mandatory and never relaxed. Reject advisory at authoring. Enforce stored advisory safety rules as mandatory via one effective-severity function. Only a cover target may be advisory; show the weaker status. Report CP-SAT status as is (OPTIMAL, FEASIBLE, INFEASIBLE, UNKNOWN). FEASIBLE never means OPTIMAL or relaxes mandatory constraints. Either error silently allows unsafe rotas. See `tests/test_mandatory_safety_rules.py`, `tests/test_cp_sat_generation.py`, `tests/test_golden_scenarios.py` (gaps: `tests/scenarios/golden/v1/known-gaps.json`).
2. To prevent personal data exposure, keep every record in its organisation per `packages/contracts/tenancy.py`. See `tests/test_organisation_isolation.py`.
3. Add migrations only. Never edit, rename or delete a landed migration. Production data must survive every deploy. Deleting or rewriting real data needs separate, explicit owner approval. See `migrations/safety.py`, `.github/scripts/working_policy.py` (CI), `tests/test_data_safety.py`.
4. Public text (repo, GitHub) excludes private material and derivatives (digests, prefixes, re-encodings), including personal names, institutions, departments, hosts, addresses, ports, providers, host-shaped names, internal paths, private repo names, secrets and real data. No README, product description, screenshots, roadmap, user guides, marketing or deployment clues. All writes to the public, proprietary, source-visible repo are permanent. Use role labels for people (existing test names allowed in samples) and synthetic data never from real rosters. Keep private facts in the private brief. See `scripts/privacy_check.py` (CI) and `tests/test_readme_empty.py`.
5. Critical changes (below) need one independent review before landing (DELIVERY.md § Review), because their failure is irreversible, silent or public. Others merge unreviewed on green required checks. Publisher verdict gate until issue 2261 adds CI.

## Commands
- Set up: `npm ci`; `pip install --require-hashes -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock`
- Web build `npm run build`; API and worker `python scripts/dev.py`; after schema changes `npm run contracts`
- Lint `python -m ruff check --select F821,F822,F823 .`; `npm run typecheck`; no formatter; fast checks `npm run check`; affected tests `python scripts/affected_tests.py --run`; one file, e.g. `python -m pytest tests/test_readme_empty.py -m "not (browser or postgres or cpu_budget or wall_benchmark)"` (postgres: DELIVERY.md § Test policy); full tests: hosted CI only

## Single sources
- One definition per concept. Checks read conditions (`packages/domain/conditions.py`, frontend `apps/web/src/conditions.ts`) via `conditions.active_rules`. UI helpers in `apps/web/src/dom.ts`; vanilla TypeScript client.
- `packages/contracts/schemas.py` generates `apps/web/src/generated.ts`. Never copy kinds, fields, limits or `ROLE_NAMES` into the frontend. Brand strings only in `BRANDING_DEFAULTS`.

## Must-follow rules
- Lanes watch open PRs, act on red within 1 h, finish or close theirs before opening more and close PRs with Done issues.
- PR, commit, test and finding rules in DELIVERY.md § Branching and merging and § Test policy. UI in DESIGN.md (CSP forbids inline styles).
- Only real blockers block (stopped core job, data loss or exposure, broken safety rule). Record the rest. Parallelise independent work with clear file owners.
- Follow checkout rules. Ask only on real scope conflicts. Cite official docs. Challenge instructions (this file too) for user, developer and agent experience.
- Smallest correct change. Reuse helpers. No speculative abstraction. Mark shortcuts `ponytail:` with ceiling and upgrade path.
- Domain readers/evaluators (rule lines, conditions, validation, score, solver) never modify caller snapshots. Return per-evaluation caches and findings or keep them on their own copy.

Product:
- General: no institution, department, clinic, rank or person specifics. Department importers stay outside the repo. Generic import needs none.
- Dynamic: apply rules and settings at duty time on every dimension (person, rank, skill, programme, rotation type, cohort, tag, clinic, location with descendants, duty type, weekday, time).
- Configurable: edit operator settings in-app (defaults, validation, Undo, audit). Other values go in environment or config, never source.
- One rule per idea (min, max, target together, one scope). Use lines for differences, data for person facts and protected time. Ignore retired versions. Same *where*: the most specific *who* wins (person › rank/programme/tag/skill › everyone); different *where*: all apply.
- Mandatory rules are hard constraints. Score advisory rules. Only rota adjustments, person exceptions, target overrides and approved more specific lines relax rules. All matching lines apply. Strictest binds.
- For preview or trial writes, capture the after state (snapshot or all inputs) in the savepoint before rollback. Fail on missing input.
- Propose rule changes, get another's approval and activate. Audit and allow Undo. Departments may grant audited, time-bound self-approval. Give a reason, announce and mark each use Self-approved.

## Who decides
- Owner only: money, access grants (including admin), secrets, production deploys, destructive real-data operations, publishing private things and project closure.
- Master Lead: safety, approval and exception rules; this file. Design Lead: DESIGN.md principles and mockups. Delivery Lead: release and data-safety policy.

## Critical changes (one independent review before landing)
- Data loss: `migrations/`, commands deleting or rewriting data, retention, audit and history tables (`packages/contracts/audit.py`, `apps/api/services/audit_log.py`), backups, restore.
- Data exposure: `apps/api/` (sign-in, permissions, encryption, personal-data read filtering, people and contact reads, calendar feeds, notifications); API shapes or queries changing what personal data a role sees; exports, prints, messages with personal data; new dependencies or install scripts; publishing anything; network or access control.
- Approval separation: `apps/api/services/independence.py`, `apps/api/services/reviews.py`.
- Clinical safety: `packages/domain/`, `packages/contracts/rule_catalogue.py`, `packages/contracts/schemas.py` (`SAFETY_*`, `safety_rule()`, `PERMISSIONS`).
- Merge gates: `.github/`, `.githooks/`, `ci/`, `scripts/privacy_check.py`, `tests/quarantine.json`, test-runner and build configuration, `package.json` scripts, deleting, skipping or weakening a test.
- Production: `infra/`, `apps/api/settings.py`, production deploys.

## Data safety
- DELIVERY.md § Data retention covers evidence, personal data, leavers, cleanup. § Environments covers environment data.

## Privacy
- Value changes update all assertions and derived forms (initials, codes, sort keys, slugs, digests).
- Never print or commit secrets or credential files or type passwords in automation. If you find private material, stop and report it. Never fix it in a public commit.

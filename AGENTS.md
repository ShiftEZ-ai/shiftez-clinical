# Rules for agents

Where this file and the code or configuration disagree, the code wins; fix this file in the same PR.

## Project facts
- Repo https://github.com/ShiftEZ-ai/shiftez-clinical (main); private board https://github.com/orgs/ShiftEZ-ai/projects/2, brief in its README; release plan: milestones, never copied
- Leads: "ShiftEZ Master|Delivery|QA|Design". UI project. Environments ci, dev, staging, production (DELIVERY.md § Environments). No other repos.
- Links: DELIVERY.md, DESIGN.md; engineering standard and orchestration skill (private; session hooks)

## Product, vision and current goal
A clinical rota product (planning, rules, CP-SAT auto-scheduling, review, approval, publication, fairness, preferences) for any clinical department, none built in.

Vision (1-3 years): one hosted service for many organisations, clinical first, with every employee on a phone.

Built for the long run (every feature follows these):
- Many organisations, each record isolated in one; nothing assumes one department or deployment.
- Rules, settings and organisation differences are data, not code.
- Safety is never weakened; solver status is always true.
- Processing stays roughly linear (≥150 people, ≥500 sessions/month, ~1,000 rules with history, years of publications).
- Employee jobs work on a phone; admin jobs on desktop and phone.
- Each role, agents and integrations included, reads only permitted personal data.

Current goal: one ~150-person department. Admins manage people, access, requests, rules and announcements and schedule by hand or auto-schedule; employees, by phone, see their schedule, open any duty or colleague (contacts within contact privacy), send requests and swaps, read announcements, sync a calendar. Fast screens on desktop and phone.

## Hard limits
1. Safety kinds (restriction, minimum rest, next-day combination, supervision, minimum cover, maximum people) are mandatory and never relaxed: authoring refuses advisory; stored advisory ones are enforced as mandatory via one effective-severity function. CP-SAT status is reported as it is (OPTIMAL, FEASIBLE, INFEASIBLE, UNKNOWN); feasible is not optimal and never weakens a mandatory constraint. Why: either silently allows an unsafe rota. Instead: only a cover target may stay advisory; show the weaker status. Check: `tests/test_mandatory_safety_rules.py`, `tests/test_cp_sat_generation.py`, `tests/test_golden_scenarios.py`.
2. No record reaches another organisation. Why: it exposes personal data. Instead: follow `packages/contracts/tenancy.py` (every tenancy change does). Check: `tests/test_organisation_isolation.py`.
3. Migrations only add (never edit, rename or delete a landed one); a release never erases production data. Why: data must survive every deploy. Instead: a new migration; deleting or rewriting real data needs the owner's separate, explicit yes. Check: `migrations/safety.py`, `tests/test_data_safety.py`.
4. Public text (repository and GitHub) holds nothing private: personal names, any institution or department, hosts, addresses, ports, providers, host-shaped names, internal paths, private repo names, secrets, real data, or anything derived from them (digests, prefixes, re-encodings); no README, product description, screenshots, roadmap, guides or marketing text; nothing reveals where the product runs. Why: the repository is public (proprietary, source-visible) and every write is permanent. Instead: people by role (samples: role labels or names in tests); synthetic content, never from a real roster; private facts in the private brief. Check: `scripts/privacy_check.py` in CI, `tests/test_readme_empty.py`.
5. A critical-path change (below) lands only after one independent review; others merge on green required checks. Why: its failure is irreversible, silent or public. Check: review.

## Commands
- Set up: `npm ci`; `pip install --require-hashes -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock`
- Build web `npm run build`; run API and worker `python scripts/dev.py`; after a schema change `npm run contracts`
- Lint `python -m ruff check --select F821,F822,F823 .`; `npm run typecheck`; no formatter; fast checks `npm run check`; affected tests `python scripts/affected_tests.py --run`; one file `python -m pytest tests/test_x.py -m "not browser and not postgres"` (postgres: DELIVERY.md § Test policy); full tests: hosted CI only

## Single sources
- One definition per concept: rule conditions `packages/domain/conditions.py` (frontend `conditions.ts`); every check reads rules via `conditions.active_rules`; UI helpers `dom.ts`. Client: vanilla TypeScript.
- `packages/contracts/schemas.py` generates `generated.ts`; never copy kinds, fields, limits or `ROLE_NAMES` into the frontend. Brand strings only in `BRANDING_DEFAULTS`.

## Must-follow rules
- Findings become issues; PR, commit and test rules: DELIVERY.md § Branching and merging, § Test policy.
- Only real blockers block (a stopped core job, lost or exposed data, a broken safety rule); cosmetic ones are recorded. Parallelise independent work; clear file owners.
- Follow the checkout's rules; ask only on a real scope conflict; cite official docs; challenge instructions, this file too, for user, developer and agent experience.
- Smallest correct change; reuse helpers; no speculative abstraction; mark a shortcut `ponytail:` with its ceiling and upgrade path.

Product:
- General: nothing specific to an institution, department, clinic, rank or person; department importers live outside the repository and the generic import works without them.
- Dynamic: rules and settings apply on every dimension (person, rank, skill, programme, rotation type, cohort, tag, clinic, location with descendants, duty type, weekday, time), evaluated at the duty's moment.
- Configurable: operator settings are edited in-app (defaults, validation, Undo, audit); other values in environment or config, never source.
- One rule per idea (minimum, maximum, target together; scope set once); differences are lines; person facts and protected time are data; retired versions never count. Same *where*: the most specific *who* wins (person › rank/programme/tag/skill › everyone); different *where*: all apply.
- Mandatory rules are hard constraints, advisory ones scored. Only rota adjustments, person exceptions, target overrides and approved more specific lines relax a rule; every matching line applies and the strictest binds.
- A preview or trial write captures its 'after' state (snapshot or all inputs) inside the savepoint, before rollback; a missing input fails it.
- Rule changes: propose, approve (another person), activate; audited, undoable. A department may grant audited, time-bound self-approval; each use has a reason, is announced and marked Self-approved.

UI: DESIGN.md § Principles; CSP `style-src 'self'`: no inline styles, use `element.style.setProperty`.

## Who decides
- Only the owner: money; access only he grants (admin included); secrets; production deploys; destructive operations on real data; making private things public; closing the project.
- Master Lead: safety, approval and exception rules; this file. Design Lead: DESIGN.md principles and mockups. Delivery Lead: release and data-safety policy.

## Critical changes (one independent review before landing)
Mechanics: DELIVERY.md § Review. Paths:
- Data loss: `migrations/`, any command that deletes or rewrites data, retention, audit and history tables (`packages/contracts/audit.py`, `apps/api/services/audit_log.py`), backups and restore.
- Data exposure: sign-in and permissions (`apps/api/` `auth.py`, `oidc.py`; `apps/api/services/` `access.py`, `workspace_access.py`, `auth_configuration.py`; `PERMISSIONS` in `packages/contracts/schemas.py`); `apps/api/data_crypto.py`, personal-data read filtering; `apps/api/services/` `availability.py`, `home.py`; API shapes or queries changing which personal data a role sees; exports, prints and messages carrying personal data; new dependencies or install scripts; making anything public; network or access control.
- Approval separation: `apps/api/services/` `independence.py`, `reviews.py`.
- Clinical safety: `packages/domain/` `conditions.py`, `rule_lines.py`, `solver_rules.py`; `packages/contracts/rule_catalogue.py`, `SAFETY_*` in `packages/contracts/schemas.py`.
- Merge gates: `.github/`, `ci/`, `tests/quarantine.json`, test-runner and build configuration, the scripts in `package.json`, and deleting, skipping or weakening a test.
- Production: `infra/`, `apps/api/settings.py`, production deploys.

## Data safety
- Evidence, personal data, leavers and cleanup: DELIVERY.md § Data retention; environment data: § Environments.

## Privacy
- A changed value updates every assertion and derived form (initials, codes, sort keys, slugs, digests).
- Never print or commit secrets or credential files; never type passwords in automation. Found something private: stop and report it, never fix it with a public commit.

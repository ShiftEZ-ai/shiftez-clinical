# Delivery

Follows engineering standard v1.29.27. The Delivery Lead owns delivery, including gates, pipeline faults and CI speed.
The QA Lead owns the Test policy section, nightly-test triage, `tests/quarantine.json`, known failures, known skips, the
frozen baseline, unstable seeds and test skips. Engineering rules are in AGENTS.md and the design contract is in DESIGN.md.

## Branching and merging
- One trunk, `main`, with temporary release branches. The repository rulesets and workflows protect `main` and
  the release branches. Changes to either land through pull requests.
- A change lands only as a pull request through the merge queue with auto-merge, once its required check is green on
  the exact head; the queue's run on the combined tree squash-merges it. No human approval click, no merge train or
  batch gate. Workflow job limits and the merge queue control concurrency.
- Use the lane publisher for App pushes and pull requests. It runs the protected copy of the hook on every
  App push through that path and returns refusals directly to the caller. Owner-login pushes follow the
  protected release procedure. API commands use an environment with the GitHub credential helper disabled.
- For an early local warning, set `git config --local core.hooksPath .githooks` once per clone and set
  `shiftez.privateChecker` to the configured absolute path. This setting runs the current worktree's hook
  wherever that checkout includes it.
- The publisher ends a successful push with `WATCH <url> head=<sha>`. The pushing thread starts its PR watch
  from that line so check results and merges wake it.
- Fetch the target before cutting or updating a change. The pushed head must contain the current target tip.
  For a critical change, pass the independent GO file for the exact pushed head to the App publisher.
- One pull request per piece of work: its fixes, tests and docs stay on the same branch. Draft until the piece is
  done, then ready once. Batch findings that share a root cause; do not hold an independent fix for a whole audit.
  Every revision keeps working. About 500 changed lines is a review heuristic, not a limit. An unfinished feature
  may sit behind an existing admin feature flag, off by default, when the off state is safe.
- Every finding is an issue first, one per root cause. A review's non-blocking findings share one follow-up issue,
  one checklist line each; a finding gets its own issue when it is High or Blocker or another lead owns it.
- A pull request's title reads like an item title; it becomes the squash commit on `main`. The body starts with
  "Closes #n" (fully done), "Refs #n" (partial) or "No issue: <reason>" (a small fix with no item) on a line of its
  own; "Part of #n" and "Fixes #n" are refused. Then `What:` and `Why:` (a sentence or two each), `Test:` (the test
  added or the check that proves it) and `Changelog:` (one line for users, or `none`). Release notes are built from
  the `Changelog:` lines.
- Commit messages say what changed and where (no backend change under `fix(web)`). Decisions and the options
  considered go in the issue or pull request. A pull request that changes engine, validator, greedy, score or fairness outputs says "outputs change for
  existing data".
- Before every commit, read `git status --short`, `git diff --cached --stat` and `git diff --cached`; before opening a
  pull request, read its full diff. Preserve unrelated work. Work in your own git worktree; never delete through a
  `node_modules` junction (remove the junction first).
- Only one pull request that adds a migration may be armed or queued at a time. Take its next migration number from live `main` at arming.
- Every pull request has one owner until it is merged or closed. The owner watches its run and fixes any failure or
  conflict. A pull request dropped from the queue is fixed at its root cause and queued again; never retry an
  unchanged deterministic failure. A cancelled or skipped check is not a pass.
- Every open PR is watched by its lane; a red PR gets action within 1 h; a lane finishes or closes its open PRs before opening new ones; a PR whose issue is Done is closed.
- For the board check, run `python scripts/pr_hygiene.py <owner/repo>` under the repository App helper locally or with
  `GITHUB_TOKEN` in CI. It lists open PRs with a red result on the current head for over 1 h and no later push.
- Issues and pull requests are used normally and are public. Outside issues are answered by role, never with private
  facts. Outside pull requests are closed with: "Thank you. We close outside pull requests: the licence is
  proprietary and there is no contributor agreement."
- Check a sample by content before bulk-closing issues.

## Review
- [Critical changes](AGENTS.md#critical-changes-one-independent-review-before-landing) get one independent review of
  the full diff, merge base to exact head. Record the verdict on the pull request against its exact head before
  arming auto-merge. Tests verify fixes for review findings. A later critical change requires a new verdict; a later
  push that leaves every critical file as reviewed keeps it.
- Post every independent review result on its PR as one comment line, `VERDICT: GO <40-char head sha>` or
  `VERDICT: NO_GO <40-char head sha>`, alongside the public verdict text so review time can be counted.
- A re-cut that only merges `main` keeps the earlier verdict when the publisher confirms a clean merge (same tree
  replay, same patch). No review for a same-tree re-cut, a rebase, or a test-only change that keeps every assertion.
- The clinical safety paths leave the critical list, CI-only, once the golden scenarios cover every safety rule kind
  and option (#743).
- All other changes use auto-merge on green required CI, with no independent review or lead sign-off. Required CI and
  branch protection apply to every change.
- Review evidence is the verdict line on the pull request at the head it reviewed. A later head it still covers (a
  re-cut that only merges `main`, or a push that leaves every critical file as reviewed) gets a carried verdict line
  naming that head before arming. No receipts, ledgers or digests are kept beyond the deploy-gate audit and build
  provenance.

## Release branches
- Releases, release branches and the scope freeze after a cut follow the engineering standard's release rules.
- v0.1.1 is finished on its existing release branch: see the Releases cut from `main` row in § Deviations.

## Checks
- An ordinary default-branch pull request runs static checks and directly owned tests against the verified base. Static
  checks include lint, typechecking, privacy, generated contracts and the migration head. The fixed unit and
  browser smoke sets are omitted from directly owned plans. The clinical safety, organisation isolation and
  data safety tests run when their areas change. A changed helper loaded through shared test fixtures runs the
  full affected suite. The gate proves any empty suite against the diff and committed test inventory and Checks
  skips browser setup for an empty browser suite.
- Both full suites run when the diff, protected base, ownership, required inventory or selector is unresolved,
  and for CI and test controls, locks, generated client contracts, deleted or renamed test modules, or an
  explicit full selection. The protected affected-unit pilot separately verifies a qualifying unit fixture
  change, its node coverage and text and workflow privacy. Release pull requests use their protected target
  selection. Merge groups and release-branch pushes run the full unit and browser suites.
  A queue push to `main` reuses the successful merge-group reports only after verifying the exact commit, tree, base,
  full test coverage and protected CI controls. Checks seals one UTC allowance date into the shard plan. Reuse
  requires the merge-group gate to have started on that date and its plan to carry the same date. A push without
  that proof runs both suites using the date from Checks. Consumers accept only today or yesterday in UTC,
  including when a rerun retains the original Checks output.
- The required check is `ci-gate`. It checks producer results on every CI event and verifies the selected test
  reports. On a qualifying main push it independently verifies the queue proof, retains the qualification reports
  with their original run identity, and links to that run for the shard reports. If the nightly capacity check
  defers the suites, the gate records the deferral.
- `ci.yml` plans and checks each run, calls `ci-tests.yml` for unit and browser shards, and reports the verdict.
  `working-policy.yml` checks protected changes, `dependency-graph.yml` submits locked dependencies, and
  `image.yml` publishes deployable images; the published build contains public code only. Limits live in the workflows. The [CI timing sample](.github/ci-timings.json)
  records first-attempt timings by job producer and event, using each run's slowest leg of each matrix.
- File a bug for a red scheduled run that day and link the run. Nightly admission applies the capacity check first.
- Every check, build, image publish and release job runs on GitHub-hosted runners, never on a machine of ours. A
  guard fails any workflow whose `runs-on` is not a GitHub-hosted label. No host holds a credential for the
  repository.
- Jobs run in parallel; independent jobs never wait on each other; suites are sharded and shard counts follow
  measured times. Caches hold only dependencies keyed by lock hash, never results.
- Workflows use only GitHub-owned and `docker/*` actions pinned by full commit SHA, with a read-only default token.
  A pull-request job has no secret and no write token; never run pull-request code with either, and never use
  `pull_request_target` on untrusted code. Workflows from forks get no secrets and need approval to run.
- The pre-push hook runs the public commit scan, the configured private text and privacy check, critical review
  verification and target freshness. Tests run in CI. The public privacy check also scans branch and tag
  pushes and merge-group commits. Required CI checks the pull request opener against `.github/privacy-pr-openers.json`.
- The policy guard and trusted verdict run from `main`'s copy. They read policy data from the event's target base
  for pull requests and merge groups, and from the previous commit on a branch push. A newly created release
  branch uses its starting commit, and reader changes land before the policy or ruleset changes they support.
- Dependency pins, lock files and the product modules the checks rely on are allowed and get the label
  `changes what the checks run on` for visibility.
- The required check counts collected tests at the base and the head. A unique same-file function rename with the
  same parameter case IDs is counted separately. Other disappearances require a node-level removal ledger entry.
  An undeclared disappearance fails.
- Baseline source classifications are in `ci/failure-classifications.json`. The trusted gate reads the active
  failure ledger in `ci/known-failures.json`.
- Planted canary tests prove in every run that the reporter reports outcomes honestly.
- Full first-attempt default-branch push and nightly shards can record per-test-file Python and browser coverage in their
  receipts. After the normal verdict, the gate retains a combined test-impact artifact when the entire shard
  inventory has verified coverage receipts. Browser coverage follows assets requested by the test and their TypeScript
  dependencies. The artifact records unattributed source and incomplete test observations.
  Pull requests still use the existing protected selector. Main pushes that reuse merge-group proof use its retained reports.
- Migrations are checked append-only against the target branch (`migrations/safety.py`, `tests/test_data_safety.py`).
- `python scripts/generate_contracts.py` must leave no diff.
- The standard-client agent check runs on every pull request whose diff can affect it and in the full merge-group
  suite under the existing `ci-gate`. A pre-registered test client signs in as a test role, approves access through
  the consent API, lists tools and reads a schedule. With the deployment switch off (the default), check that
  every agent, authorize, consent, token and metadata endpoint returns 404.
- Delivery tooling retries every GitHub read and fetch on a transport error, a 5xx or an HTTP 499 with back-off (15 s,
  30 s, 60 s, 60 s, about 3 min, longer than the measured 30-90 s bursts on the GitHub edge), and on a rate limit
  (60 s, 120 s, ...). A write retries only when it is idempotent (a fast-forward push of one fixed commit, disabling
  auto-merge, a dequeue); any other write that fails on a burst is re-read before it is tried again, never repeated
  blindly.
- Pushed commits carry no Co-authored-by trailers for persons and no AI-tool trailers; the pre-push check refuses
  both. Queue squashes carry GitHub's App-bot author trailer; that is expected.

## Test policy
- No retries to get green, no skipped or quietly removed tests. Fix causes; never re-run an unchanged failure.
  The first test attempt determines the verdict for single-replica pull request, merge group and
  default-branch push plans. Later observations are diagnostic evidence.
- A failing test is repaired by restoring what it asserts. Never weaken, skip, delete, quarantine or
  re-parameterise away a failing assertion.
- A fixed bug in rule resolution, rule checking or auto-scheduling that a small rota reproduces adds or extends a
  golden scenario (`tests/scenarios/golden/v1/`: manifest, scenarios, known gaps, seeded through public API commands)
  with its expected outcome and check, in the same pull request; `scripts/golden_scenarios.py` seeds the pack and
  `tests/golden_checks.py` holds its acceptance checks. When the pack cannot state it (no binding rule,
  outside the CP-SAT path), the pull request says so and the regression test sits with the code it fixes.
  It is the one rule-and-scheduling scenario pack: extend it, never start a second. Department-scale fixtures stay in
  `tests/scheduler_departments.py`.
- A replaced test keeps every assertion, or says for each retired one which design decision made it untrue.
- A known-broken test sits in a visible quarantine with an owner, a fix link and an expiry. Only demonstrated
  flakiness is newly quarantined. Cite at least two CI runs on the same head or merge-queue base showing a failure
  and a pass. A verified pre-gate retry can show both in one cited run. For a product cause, use `product:`, name
  its issue, set the release-blocker flag honestly and expire within seven days. An ordinary pull request never
  edits `tests/quarantine.json`. A pull request that fixes a quarantined test appends its node id to
  `tests/quarantine-retired.json`, which is append-only, so the quarantine only shrinks. Only baseline rows are retired
  that way. Retire an unstable row by changing the quarantine registry. The verdict honours a newly listed
  unstable flake once Working Policy verifies its recovery evidence, and only when the quarantine registry is the
  sole change against the target base. For the merge queue, the comparison covers the exact combined tree.
  New failures block.
- A timing or performance test is never re-run blind: read its recent merge-group history first. If it failed in 3
  or more of the last 10 groups, or misses its budget at its best measurement, it is a real miss: route it to its
  owner and keep it listed.
- Validated correctness, security, privacy, clinical-safety and data-integrity checks block the unsafe change,
  including pull requests already open.
- Regression coverage: every behaviour change is covered at the layers it affects, unit and API tests for logic,
  permissions and contracts, browser tests for affected journeys and shared UI. Use the role list in
  `packages/contracts/schemas.py` (`RoleName`/`ROLE_NAMES`), not a copy. Across the suite, cover empty,
  filtered-empty, loading, failure, read-only, selection, unsaved/saved, populated and department-scale states;
  relevant roles; desktop 1440 and phone 390; light and dark; and the create → save → reload → edit → submit →
  approve → publish journeys. Prefer behavioural assertions over incidental geometry, exact request counts or fixed
  sleeps. An acceptance the owner asks for is run by agents as the critical journeys, with one visual report to the
  owner; automated tests do not replace it.
- After changing a trusted CI script, run every test file that imports or drives it, with the event name unset,
  `pull_request` and `merge_group`, in bounded runs, not only the new behaviour's tests; fake events carry
  `repository.default_branch`.
- Browser tests run only on the hosted runners, never on a local machine, not even one node.
- Local runs: only the affected tests (`python scripts/affected_tests.py --run`), against a disposable local
  PostgreSQL (`TEST_POSTGRES_URL`, `ROTA_ALLOW_DISPOSABLE_TEST_DB=yes`, `ROTA_ALLOW_TEST_ROLES=yes`,
  `CHROMIUM_EXECUTABLE`). Full suites are the hosted runners' job.
- Local runs on a shared machine also follow that machine's private rules (worker cap, time bound, no browser
  tests), kept in the private project brief.
- Critical-change reviews read the code and run short targeted tests, including a fail-before run, each under two
  minutes. Full suites run on hosted runners.
- Wait for states (`expect`, `wait_for`), never fixed times; `tests/test_timing_guard.py` rejects new
  `wait_for_timeout`/`sleep` calls. Browser tests use `sign_in` unless the sign-in form is under test, and create
  data through `h.command(...)` unless the creating UI is under test. Hosted shards set `PW_TRACE_MODE=off` and
  save failure screenshots in `PW_SCREENSHOT_DIR`. For local diagnostics, setting `PW_TRACE_DIR` alone keeps traces
  on failure and saves screenshots in a sibling directory with a `-screenshots` suffix. `PW_CPU_THROTTLE=4` and
  `PW_API_DELAY_MS=800` reproduce a loaded runner.
- Tests use local services and mocks only: never a remote or paid service, never a real secret.

### Verification

Run verification in hosted CI or on a test seat. Developer PCs are excluded.

```sh
python scripts/verify.py --journey people-access --width 390 --theme dark --out .run/verification
```

Use any journey ID in the [JSON feature map](tests/verify_feature_map.json) or `all`, width `1440` or `390`,
and theme `light` or `dark`. Use `--write-map` to regenerate the map. To use an existing synthetic department
whose name ends in `(test)`, add `--base-url "$VERIFY_BASE_URL"`. Set `VERIFY_<ACCOUNT>_USERNAME` and
`VERIFY_<ACCOUNT>_PASSWORD` for `ADMIN`, `COORDINATOR`, `APPROVER`, `STAFF` and `STAFF_PEER`.

Standard output is one JSON document with `journey`, `width`, `theme` and `journeys`. Each journey has an
`id` and `steps` with `name`, `status`, `ms`, `screenshot` and `error`. A failed step gives a nonzero exit code.
For a bug fix, show the same reproduction failing before the fix and passing after it, then run it again on
`main` after merge.

## Environments
- **ci**: per change, on the runner; synthetic data only.
- **dev**: deploys every green build of `main` automatically through the dev admission gate. Test accounts have
  names ending "(test)". Migrations follow the non-production migration rule in § Deploys. A pseudonymised
  department copy may sit in a dedicated install (below).
- **staging** is switched off. Its configuration stays in place so one change can switch it back on.
- The **release-candidate install** deploys each candidate tag automatically through its gate in § Deploys.
  It holds a pseudonymised department copy and uses its own identities and keys.
- **Pseudonymised department copy**: the dedicated dev install and the release-candidate install, each its own
  organisation, built by the Shared Resources Lead. The copy never goes into the shared dev or staging organisation.
- **production** starts as a small alpha with no public address. Agents may operate the alpha production host.
  Each deploy requires the owner's explicit yes after the owner tests the candidate on the release-candidate install.
  Use real accounts only. The owner creates the production administrator account.
- Configuration and secrets are per environment. Secrets live only on the servers, never in the repository, its
  variables or its environments.
- Never copy one environment's data (database, backups, exports, files) into another, and never copy test
  identities or rotas into production.
- Pseudonymised department copy (owner decision, 30 Nov 2026): each dedicated install may hold one in its own
  organisation, built outside the repository from the department's own source records (never from
  another environment), with names, identifiers, contact details and numbers replaced and free text (notes, leave
  reasons) cleared. It is loaded only through the app's import and commands, never as a database copy. It is still
  personal data: the source and any re-identification key stay in approved custody, never on an environment, in the
  repository, in messages, logs or agent context; role-based reads, retention and the leaver workflow apply; a refresh
  replaces it. Nothing from it leaves its server: screenshots, logs, traces, exports and CI artifacts never go into
  public text. Among the environments, real, identifiable data lives only in production. Only the owner and agents may
  access it; before anyone else does, its dates are shifted too.

### Bootstrap a new installation

1. On the POSIX host, create an output directory accessible only to its owner.
2. Run `python scripts/manage.py init-institution` with the first administrator and installation details,
   the recorded `--reason` and `--output` pointing to a new file in that directory.
3. Open the file privately and give the one-time setup link to the first administrator. The command prints the
   file path. If the transaction cannot be confirmed, keep the file private and check whether the installation
   was initialized before retrying with a new file.

## Releases
- Start release-candidate preparation as soon as the milestone's work and candidate criteria are met.
  Track any blocker and its resolution on the affected milestone item.
- Versions are `vX.Y.Z`. Candidate tags use `vX.Y.Z-rc.N`. Both build, scan and publish an image for the exact commit.
- Before every candidate or final tag, qualify the exact tree with the full checks and require zero failed or
  skipped tests. The release tag tool runs `python scripts/check_release_version.py TAG COMMIT` from the target
  commit before creating the tag. Any authorized manual tag creation must pass the same check first.
- Release tags are immutable. The Delivery Lead names the exact commit and the actor allowed by the
  tag-creation ruleset creates the tag on the Master Lead's recorded decision.
- Run a release-candidate session on the release-candidate install for the tagged digest. Exercise the critical
  user journeys and speed gates and retain the results. Rehearse the rollback, check readiness on the previous
  version, then redeploy the candidate. Record both with the deploy before requesting production approval.
- Before every final release tag, the QA Lead sweeps every page for every role (`ROLE_NAMES`),
  desktop 1440 and phone 390, light and dark, the states in § Test policy and the critical journeys, looking at the
  screenshots. Fix the real blockers it finds first.
- Engine/compiler, validator, greedy, score and fairness version constants are bumped once per release, in release
  preparation, never per pull request.
- Run the agent check with the standard client on the release-candidate install for every candidate before
  creating the final release tag. Keep the deployment switch off in production until the owner approves enabling it.
- Release notes are compiled from the pull requests' `Changelog:` lines. They carry a Known issues section built from
  the open issues on the release milestone (blockers and test or CI issues excluded) and a Limitations section; an
  open blocker that ships in a candidate by ruling is added by hand.
- Only the tag build creates a candidate's GitHub Release. Add its notes afterwards by editing that release.
- The final GitHub Release is published from the tag with the release notes above and links back to its milestone.
  The milestone then gets its Release line and is closed.
- Release evidence is the tag, its build provenance and the verdict lines of its pull requests at their exact heads.
  Add a dated correction and disclose any change after approval the same day.

## Deploys

- `image.yml` publishes each scanned `main` or `v*` tag build to the primary and public packages and attests the
  public digest. A tag's public image carries the tag name. Each commit has its own
  image concurrency group. Use exact digests for deploys because out-of-order builds can move the floating `dev`
  tag backwards. Workflows have no deploy access. The receiving system verifies the image ID and revision.
  Deployment commands live in the private runbook.
- **Dev admission gate.** The dev receiver deploys the newest green `main` commit with a scanned public image,
  with no per-build approval. Before startup it verifies the digest and its `image.yml` provenance offline, pinning
  the signer workflow and `refs/heads/main`. It holds the deploy only when a destructive migration above dev's
  current schema revision is missing from the reviewed-destructive list (the non-production migration rule
  below). A failed health check rolls back to the last good digest. The operator record holds the commit, digest,
  time and health result.
- **Release-candidate install deploy gate.** Once the attested image is published and its commit passes the required
  CI gate, the tag build publishes a prerelease with `handoff.json`, reusing an empty draft for the same tag
  on a full rerun. The receiver polls Releases. It uses the handoff for discovery and waits until the
  named tag build attempt and CI gate both read completed with success. It verifies the exact public image
  digest and its provenance against the signer workflow and tag ref.
  It applies the non-production migration rule below and requires a verified backup before a destructive migration.
  It holds one lock across deployment, health and smoke checks, and any rollback. A failed check triggers
  automatic rollback to the last good digest. The deploy record captures the commit, digest, verdict, health and
  smoke results. Booked windows apply only to production deploys.
- Establish each non-production gate once. A critical gate requires an independent review and the Master Lead's
  recorded decision. Thereafter, each passing deploy records an audit row.
- **Production deploy gate.** Use exactly the digest the release-candidate install qualified for the same commit.
  The Delivery Lead puts the production deploy item in Waiting on owner with the release-candidate session report
  and rollback instructions. The deploy takes the pre-release snapshot first (§ Backup and restore). The owner's explicit yes is required for each production deploy.
- **One department per organisation (v0.1.1).** The staff directory reads the whole organisation until issue 1392
  ships. Before each production deploy, the operator confirms that every organisation holding real data has exactly
  one department and records it in the deploy item. Department creation stays operator-only.
- Before production, retain the previous image by digest until the new release is
  healthy. Check `/health/ready` after deployment. On failure, run the approved deploy command from the private
  runbook with the recorded previous digest. Check readiness again and append the outcome to the deploy record.
- Each deploy record captures its decision, commit, digest and health result. Publish the digest with the
  matching GitHub deployment when that integration is available. Keep private operational evidence in the
  append-only deploy audit and reference it from the board deploy item.
- A migration on the reviewed-destructive list runs only with explicit confirmation naming its revision.
  On non-production, the Delivery Lead confirms by adding the revision and its file digest to the list. Only the
  owner confirms on production.
  A new entry needs the Master Lead's decision. Approval for a production deploy and approval for destructive
  real-data work are separate decisions under the project rules.
- **Non-production migration rule.** Dev and the release-candidate install require image provenance and the
  reviewed-destructive list. The list check covers only destructive migrations above the install's current schema
  revision. Revisions it has already applied never hold a deploy. A dedicated install holding the pseudonymised
  department copy follows the Non-production data row in § Deviations before a destructive migration.
- Before redeploying during a diagnosis, save the API and worker logs. Redeployment replaces the containers.

## Backup and restore

- Production alpha (owner decision, 1 Dec 2026): no scheduled backup. The deploy step takes a full database snapshot
  before each release and stops the deploy if the snapshot fails. It writes the snapshot to a second host and keeps
  the last 3. On the first alpha release only, restore it once into a scratch database on the production host to
  prove it works. A snapshot never goes to dev or the release-candidate install. The backup schedules, their targets
  and alerts, and the restore tests below apply outside the alpha.
- Production targets: recovery point 5 minutes (continuous log archiving off the host, a log switch at least every
  60 s), recovery time 1 hour from the decision to restore until health checks answer on the restored data.
- Physical backups: a full backup weekly and a differential daily, kept by time so point-in-time recovery reaches at
  least 14 days back.
- Use `scripts/backup_job.py` for scheduled logical backups. It validates the archive inventory and checksum before
  rotating archives and their manifests. Keep its settings (7 daily, 4 weekly, every archive of the last 7 days).
  For production deploys outside the alpha, verify a fresh backup before each deploy and include the evidence in
  the deploy item. Keep the backup for 30 days after that release goes live. An archive that can hold production
  data follows this retention.
- Off-host copies: a deleted or overwritten backup stays recoverable for 7 days, write-once where it costs nothing
  extra; backups are encrypted at rest. Deploy evidence without personal data is kept 400 days, append-only.
- Alert the operator route on a failed backup job, log archiving over 5 minutes behind, no differential in 26 hours,
  no full backup in 8 days, or a failed restore check. Delivery receives each alert on the production readiness item.
- Before the first production deploy, run one point-in-time restore and one logical restore into an empty scratch
  database, each within the recovery time, and record both below. Then, once per quarter, run
  `python -m scripts.restore_drill` with an approved empty scratch database. Review the migration head and
  table/count report. Record the date, result and evidence reference here without private backup details.
- A new paid service or a larger paid plan for any of this is the owner's decision.

| Restore record | Date | Result and evidence |
| --- | --- | --- |
| Synthetic point-in-time restore after a forced loss of the database host | 2026-11-30 | Passed: recovery time 225 s, recovery point 8 s (issue 1198, Delivery receipt). |
| Synthetic logical restore drill | 2026-11-30 | Passed in 21 s (issue 1198). |
| Point-in-time and logical restore on the production receiving target | Pending | Before the first production deploy. |
| First quarterly production drill | Pending | See the production backup and restore deviation. |

## Deviations

| Rule | Reason | Review date |
| --- | --- | --- |
| One attested artifact across environments | Version tags build and attest a scanned image separately from main. The release-candidate install and production use the same candidate digest. Promoting the candidate digest at the final tag is tracked in issue 1917. | 2026-12-23 |
| Automatic dev and candidate deploys | The receivers are being switched on: dev in issue 1279, then the release-candidate install. The deploy audit holds each deploy. | 2026-12-01 |
| GitHub deployment rows and candidate rollback rehearsal | The deploy audit holds dev and candidate deploy evidence. Matching GitHub deployment rows and a recorded candidate rollback rehearsal follow and do not gate deploys. | 2026-12-23 |
| Non-production data | The two dedicated installs may each hold a pseudonymised department copy (owner decision, 30 Nov 2026; § Environments). It is personal data: before a destructive migration on an install holding it, take a verified backup (§ Deploys) or replace the copy. | 2027-03-01 |
| Scheduled production backups and quarterly restore evidence | Backup and drill tools exist. Production scheduling and a completed quarterly production drill await evidence. | 2026-12-01 |
| Nightly full suite | The hosted schedule starts suites only when capacity allows. Separate nightly quarantine reporting is tracked in issue 1003. | 2026-12-01 |
| Releases cut from `main` | v0.1.1 is close to finished and its fixes are already on `release/v0.1.1`, so it is finished there and its candidate and final tags are cut from that branch. Each fix lands on `main` first and is cherry-picked through a pull request targeting the branch; a fix is written against the branch directly only when `main` has moved too far for a cherry-pick. Its scope is frozen to safety, privacy and data-loss fixes. | When v0.1.1 ships |
| Review verdict after the required checks | Independent reviews read the change before it is pushed, and the publisher arms auto-merge with that verdict, while GitHub still blocks the merge until every required check passes. The review does not yet confirm the check and code-scanning results at the reviewed head; issue 2354 moves it after them once v0.1.1 ships. | 2026-12-09 |
| Zero failed or skipped tests before a v0.1.1 tag | v0.1.1 candidate and final tags may be cut while the release tree passes its checks only with the visible quarantine, on three conditions. No test of a hard limit (mandatory safety rules, CP-SAT generation, golden scenarios, organisation isolation, data safety) is quarantined, skipped or a known failure on the release tree. The count of quarantined tests failing now stays at or below 258, the v0.1.1-rc.12 gate count. Every quarantined test has an open issue with an owner and a due date. Before the first production deploy, no test in the safety, tenancy, privacy and data-safety areas stays quarantined and the rest are halved; the QA Lead owns the burn-down to at most 129 by v0.1.2. | Ends at the first production deploy; review 2026-12-09 |
| First-attempt CI | The exception in Test policy remains until issue 1473 removes it. | 2026-12-01 |
| CI job limits | Browser and ci-gate keep their limits while artifact download stalls in issue 856 and the install budget in issue 1458 remain open. The image job keeps its limit pending more runs of the new scanner, including a tag push. Include release-branch pushes once they run. | 2026-12-01 |
| PR feedback and merge-queue duration | Pull requests run only their affected tests and the merge group runs the full suite. The hosted sample on 3 Dec 2026 measured PR feedback p50 19.6 min and merge groups p50 19.1 min, against under 1 min and under 10 min; the selection and suite-split changes are landing. | 2026-12-10 |
| Formatter coverage | Hosted checks enforce whitespace, generated contracts, Python lint and TypeScript types. Language formatter checks are pending. | 2026-12-23 |
| Required checks and independent verdict | The ruleset also requires the working-policy workflow. The publisher enforces the critical review before auto-merge. | 2026-12-23 |

## Hotfixes
- A hotfix is its own board item. Use the release-branch flow for the patch release. Test the new candidate on
  the release-candidate install and get the owner's yes before deploying to production.

## Security
- Dependabot, code scanning and secret scanning alerts belong to the Delivery Lead. An alert raised by a pull request
  is that pull request owner's to resolve before merge.
- Code-scanning dismissals: record one independent review verdict on the reason, then dismiss with the reason
  recorded on the alert. The project's GitHub App performs the dismissal once it holds security-events write; until
  then the Delivery Lead runs it under the owner's existing login, within the Master Lead's standing approval, and
  reads the alert back.
- The privacy check's inputs are pinned by digest: one changes only through a coordinated pin move by the Delivery
  Lead, never in place, because any change stops all publishing.
- A ruleset change is an approved packet: the change, the body saved before and the readback after, applied only on
  the Master Lead's recorded approval; a change that grants admin or bypass access needs the owner's yes.
- Every free GitHub security feature is on and stays on; nothing paid is enabled without the owner's yes.
- Secrets never enter the repository, its variables or its environments.
- Every main and version-tag build scans one image archive before loading, tagging or pushing it. The scan uses
  the Static checks public patterns on the config and all added layers and verifies the pinned base layer digests
  and installed wheel RECORD hashes. Package metadata findings are allowed only on byte-identical lines at the
  same path in verified base layers.
  The exception table binds historical wheel bytecode findings to a path, class and SHA-256. Image builds disable
  wheel bytecode generation. An unverified input or any other finding blocks publication.
- Security reports go through GitHub's private vulnerability reporting.

## Data retention

- Personal data includes staff directory and contact details, accounts and access records, rota assignments,
  training, requests, availability, preferences, notification and calendar records, and feedback. Records without
  an expiry are kept for scheduling and history. Archiving a draft preserves its contents.
- The application offers administrators an audited leaver workflow. After the person is marked inactive,
  `person.anonymise` clears identifying directory and account fields, private notes, copied delivery addresses
  and unapplied staged payloads. It disables sign-in and revokes active sessions and calendar feeds. Rotas and
  fairness keep a former-staff reference. See `apps/api/services/leavers.py` and `tests/test_leavers.py`.
- Publication and audit evidence is never deleted or rewritten, with two exceptions: the leaver workflow removes
  private leave reasons from availability history, and authentication events age out as described below.
  Publications, audit records and definition history can retain personal references indefinitely.
- Worker cleanup deletes expired sessions after `EXPIRED_SESSION_DAYS`, sign-in attempts after the sign-in rate
  window plus one day, rate-limit rows at their expiry and authentication events after
  `password_login_audit_retention_days`. Mailbox consent expires at `oauth_flow_minutes`. Cleanup removes the flow
  after use, expiry or loss of an active session or eligible access. It removes mailbox connections when access ends.
- The worker clears screenshots at the contract's `screenshot_days` limit and staged edits at the department's
  `bulk_staged_days` limit. The report or lifecycle record remains. Solver resume state expires under
  `generation_resume_days`. See `apps/worker/main.py` for cleanup.
- Each agent tool call records only its time, grant, client, tool, outcome and correlation ID.
- Retain agent call rows for 90 days by default. Set `agent_call_retention_days` in deployment configuration
  (30 to 3650 days), following `password_login_audit_retention_days` in `apps/api/settings.py`. Expire rows in
  batches through the existing authentication-event retention pass in `apps/worker/main.py`.
- Grant, consent and revocation events stay in the audit log indefinitely. Agent call expiry is a data-loss
  critical change and needs one independent review. Its first production run requires the owner's approval
  for the production deploy that ships it, with agent call expiry named in that approval.

## Speed and quality gates
- Measure before setting any limit (timeout, deadline, budget, cap). Raising a limit needs a new measurement and
  is never part of a fix PR. Security, data-protection, resource and fail-closed bounds stay in force. Diagnose
  timeouts at their source.
- Measure speed in the browser on the release-candidate install, on production-class hardware with the same resource
  limits as production. Hold a host lock through the run to prevent any other deploy on that host during measurement.
  Use a written definition of "usable" and record the agreed tolerance with each gate number.
- Before tuning a slow action, get its waterfall (every request, with server and client time).
- **Go-live gate (v0.1.1):** pages ≤ 3 s at 150 people; a 150-person publish succeeds; a
  hand-edit save ≤ 5 s in the browser until the screen is editable again (v0.1.2 target: 3 s). The save number counts
  only when "Saving…" shows at once and the page stays usable, the next edit is possible during the background check,
  the save reply carries the edit's own findings (safety included), and the release notes carry a known-limitation
  line.
- Performance work is measured before and after; the regression budgets in `tests/test_rule_map.py` and
  `tests/test_scheduler_performance.py` hold. CP-SAT is measured on representative workloads with bounded time and
  resources.
- Compare PR feedback and merge-queue wall time with the engineering standard's targets using the timing
  sample linked under Checks.
- **The one admission rule (fair share):** the CI workflow groups runs by pull request to cancel superseded
  runs. Other events have individual run groups. Matrix limits cap the test jobs within a run, and GitHub
  queues excess jobs. Re-measure when runner capacity, jobs per run or pickup time changes, and at least once
  per release. Track the job-pickup p95 against 30 s.

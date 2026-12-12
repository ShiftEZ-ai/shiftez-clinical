# Delivery

Follows engineering standard r54. The Delivery Lead owns delivery, including gates, pipeline faults and CI speed.
The QA Lead owns the Test policy section, nightly-test triage, `tests/quarantine.json`, known failures, known skips, the
frozen baseline, unstable seeds and test skips. Engineering rules are in AGENTS.md and the design contract is in DESIGN.md.

## Branching and merging
- `main` is the trunk. Protected squash merges require green Tier 1 checks and any applicable verdict.
  Update a green branch only for a real conflict or when branch protection requires it.
- Publish each branch directly from its own worktree through the lane's App publisher. The protected
  [pre-push hook](.githooks/pre-push) runs on that push and returns any refusal to the lane. The release tag
  procedure uses its separately authorised identity.
- Set `git config --local core.hooksPath .githooks` and configure `shiftez.privateChecker` to get the hook's
  checks on local pushes. The App publisher loads the hook from the protected default branch.
- Before publishing, run only `python scripts/privacy_check.py` and targeted local tests. Never invoke or probe the
  private pre-push scanners out of band as a preflight oracle; the publishing gate runs them fail-closed on push.
- Use App readback and budgeted host watches only for results that need lane action, such as a fix, revert or
  critical verdict. Start the watch in the same turn (from the publisher's `WATCH <url> head=<sha>` output when
  applicable) and act in the turn the result arrives. Remove watches on parked or handed-off PRs. Give the lead
  any unfinished PR and let armed auto-merge handle routine green results.
- Fetch the target before cutting or pushing a change. The publisher checks target freshness on a push.
- Open one ready PR through the App at the branch's first push so hosted CI starts immediately. Use drafts
  only for unfinished work handed back at the end of a turn or for the temporary case in [Review](#review).
  Link each draft from its item. Arm auto-merge on the ready PR when the applicable review gate permits it.
  Batch findings that share a root cause. Every revision keeps working.
  An unfinished feature may sit behind an existing admin feature flag, off by default, when the off state is safe.
- Every finding is an issue first, one per root cause. A review's non-blocking findings share one follow-up issue,
  one checklist line each; a finding gets its own issue when it is High or Blocker or another lead owns it.
- A pull request's title is imperative and specific. Use one line of at most 70 characters without status tags or
  `YYYY-MM-DD` dates. It becomes the squash commit on `main`. Use `.github/pull_request_template.md` for the body.
  Start with "Closes #n" (fully done), "Refs #n" (partial) or "No issue: <reason>" (a small fix with no item) on a line of its
  own; "Part of #n" and "Fixes #n" are refused. Then `What:` and `Why:` (a sentence or two each), `Test:` (the test
  added or the check that proves it) and `Changelog:` (one line for users, or `none`). Release notes are built from
  the `Changelog:` lines. The required `ci-gate` enforces the title format, issue line and all four body sections
  before merge on `pull_request`, including `edited`. Dependabot and Renovate are exempt from the format check.
- Commit messages say what changed and where (no backend change under `fix(web)`). Decisions and the options
  considered go in the issue or pull request. A pull request that changes engine, validator, greedy, score or fairness outputs says "outputs change for
  existing data".
- Before every commit, read `git status --short`, `git diff --cached --stat` and `git diff --cached`; before opening a
  pull request, read its full diff. Preserve unrelated work. Work in your own git worktree; never delete through a
  `node_modules` junction (remove the junction first).
- Only one pull request that adds a migration may be armed at a time. Take its next migration number from live `main` at arming.
- Every PR has one owner until merge or closure. The lane acts on a red run within 1 h and finishes or closes its
  open PRs before opening new ones. Close an open PR whose issue is Done. A cancelled or skipped required check
  does not qualify the head.
- For the board check, run `python scripts/pr_hygiene.py <owner/repo>` under the repository App helper locally or with
  `GITHUB_TOKEN` in CI. It lists open PRs with a red result on the current head for over 1 h and no later push.
- Issues and pull requests are used normally and are public. Outside issues are answered by role, never with private
  facts. Outside pull requests are closed with: "Thank you. We close outside pull requests: the licence is
  proprietary and there is no contributor agreement."
- Check a sample by content before bulk-closing issues.

## Review
- [Critical changes](AGENTS.md#critical-changes-hard-limit-5) get one independent
  review of the full diff from merge base to exact head. The reviewer returns all findings in one verdict.
  Fix every finding and its other affected instances before resubmitting. Check the fixes with tests or
  live preflight. After a NO_GO or a change to reviewed critical files, the same reviewer checks the
  corrective diff and refuses it if a finding remains open.
- The reviewer records `VERDICT: GO <40-char head sha>` or `VERDICT: NO_GO <40-char head sha>`.
  Read back the exact verdict before repeating an ambiguous write through the App.
- During the [issue 2261](https://github.com/ShiftEZ-ai/shiftez-clinical/issues/2261) transition, give the App
  publisher the independent GO for the exact critical head before its first push. For a ready PR, the publisher
  checks existing comments and posts that GO at publication, before hosted CI finishes. Auto-merge waits for
  `ci-gate` and the other required checks. The transition ends when `review-verdict` is required and bound to the
  independent reviewer App, with enforcement verified as described in § Deviations.
- On PRs, `ci-gate` reads its verdict logic, reviewer list and critical-path list from the protected checkout.
  It refuses a missing, stale, malformed or negative verdict, or unreadable evidence. The gate can carry a GO
  forward when the reviewed critical files have the same modes and contents at the new head.
  It accepts only the latest verdict from an allowed reviewer. If the gate fails before the GO is posted, rerun
  the failed gate job after posting so it reads the new verdict. Keep the manual gate for workflow changes until
  the `review-verdict` transition ends.
  [PR 3142](https://github.com/ShiftEZ-ai/shiftez-clinical/pull/3142) wired verdict enforcement into `ci-gate`.
- Immediately before arming a critical PR that needs a manual check, read back the live PR head and confirm
  the independent GO and manual check both name that exact SHA. If the head moves, including in a base-only
  merge, obtain a new independent GO and repeat the manual check for the new head before arming.
- Until `--no-arm` is installed, publish the manual-check PR as a draft. Do the manual check, read back the
  live head and confirm the GO and check both name that SHA. Run `gated_write.py pr-ready <n> <40-hex head>`
  with that SHA. Repeat the head readback and confirmation immediately before running
  `worker_pr.py automerge <n> <verdict>` with the GO for that same head.
- Once `--no-arm` is installed, publish ready with `push --no-arm` to post the exact-head GO and leave auto-merge
  off. The publisher refuses the option on an armed PR. After the manual check, read back and confirm the head
  as above, then run `worker_pr.py automerge <n> <verdict>` with the GO for that head.
- The verdict is the review evidence. Deploy audits and build provenance keep their own records.
- The clinical safety review requirement applies until the golden scenarios cover every safety rule kind and
  option. Routine dev, CI and synthetic test host changes need passing checks and a ready rollback. Review
  production changes, hosts holding real data, changes that open outside access, and any other critical change
  listed in AGENTS.md.
- The branch ruleset requires zero GitHub pull request approvals. Non-critical changes use auto-merge on green
  required checks without independent review or lead sign-off.

## Release branches
- Cut release tags from `main`. Freeze the cut to safety, privacy and data-loss fixes. Use a temporary release
  branch only for an urgent fix to a shipped version and delete it after that fix ships.

## Checks
### Three-tier target
- **Tier 1, PR gate.** Require `ci-gate`. It uses `if: always()` and fails on failed or cancelled needs.
  A skip counts only when selection records why the check is unnecessary. Against the verified base, select
  affected unit tests and run formatting, lint, typechecking, privacy and any required verdict. Demonstrate that
  the selector catches an affected failure. An unreadable diff, workflow or CI/test controls, shared fixtures or
  configuration, dependency locks, generated contracts, a removed or renamed test module, or unresolved test
  ownership or inventory runs all Tier 1 checks. Verified quarantine retirements use the scoped checks below.
  A pull request into `main` that changes a CI or test control must be tested with every control change on `main`:
  `ci-gate` refuses it when another control change landed after the base its run tested, or when `main` or those
  changes cannot be read. Quarantine files count on neither side, as in unit selection. Merge `main` and push.
  Require `review-verdict` after its App cutover (§ Review).
- **Tier 2, main fast guard.** Each push to `main` builds, typechecks and runs fast integration checks. A shared
  concurrency group cancels superseded guards. Target 2–4 min.
- **Hourly browser sweep.** Test the full browser suite on the selected main tree. Use the range since the
  last green sweep to investigate a red result.
- **Tier 3, full suite.** Run on `main` at least daily. This tier takes browser and end-to-end tests, compatibility
  matrices and full CodeQL out of PR admission, and runs the full unit, integration and property suites. High or
  critical code-scanning findings fail promotion. The exact main SHA that passes everything becomes the last
  known good revision (LKGR). Only that SHA qualifies for DEV promotion or a release candidate. If the suite or
  deployment gate fails, DEV keeps its previous good artifact. See § Deploys and § Releases.
- **Broken trunk.** When Tier 2, the main browser sweep or Tier 3 goes red, Delivery bisects the affected main
  range, including commits whose guards were cancelled. Revert the cause through a Tier 1 PR within about 15 min,
  file the failing test as a bug for the author's lead and run the affected tier to green. Fix forward with a
  regression test. File flaky tests as High-priority bugs and fix or revert them. Test assertions should identify
  the cause of failure.

### Current workflows
- A default-branch pull request runs all Static checks and the protected smoke tests, affected hard-limit tests
  and unit tests selected from the verified diff. A `full-ci` label,
  changes to CI or test controls and tool configuration, dependency locks, generated inputs, shared fixtures or
  unresolved ownership select the full Unit inventory. The label applies when a new PR run starts.
  Checks prints one `PR unit selection: FULL (...)` line per cause. When `main` moved past the PR base in ways that
  can change ownership, the trusted selector reads ownership from the verified base tree instead. A TypeScript
  source with no direct test owner selects the unit tests that read a compiled bundle importing it.
  Python changes under `tests/` select `tests/test_shard_features.py` to check setup requirements across the
  candidate's entire Unit inventory.
  A verified removal-only change to `tests/quarantine.json` selects the Unit files containing the removed nodes
  and the quarantine and policy guard tests, alongside coverage for other changed files. The optional change to
  `tests/quarantine-retired.json` may only append matching nodes. Invalid or unreadable changes to either list
  select the full Unit inventory.
  Small Unit selections can use one job. Larger affected selections and the full inventory use shards balanced by
  committed durations, up to the protected shard cap. On default-branch unit-only PRs, a selection that needs
  more shards than the Unit `max-parallel` (`unit_wave` in `.github/ci-settings.json`) fills whole waves. It adds
  a wave or keeps each file in its full-inventory shard to stay within the longest shard planned from the verified
  Unit inventory. The same bound applies after node splitting. Other affected selections keep plain duration sharding.
  The gate fails if the diff, selection or evidence cannot be verified. Static includes lint, typechecking, privacy,
  the agent context budget, generated contracts, the migration head and the protected pipeline tests. For the default
  branch, Static checks [the tracked UTF-8 byte counts](ci/agent-context-budget.json). Every PR needs
  `context-increase` for context growth.
  Static runs the affected pipeline tests using the bounded `affected_unit_files` output. It runs all pipeline
  tests when the full Unit inventory is selected or the output is too large.
- Default-branch PRs on this route use one Unit replica and zero Browser shards. The affected-unit pilot remains
  available to qualifying default-branch PRs while the protected planner lacks the new route. Release pull requests
  retain their protected target plans.
- `main-browser-sweep.yml` runs hourly on `main`. Its workflow concurrency group keeps sweeps from
  overlapping. Each sweep runs all browser files in at most 36 shards, skips Unit and uses one
  replica with the first-attempt verdict. The reporter files one issue per UTC day and records each failed
  run attempt once, including when the issue has closed.
  Release-branch pushes, the nightly schedule and manual dispatches run both full suites. Nightly and manually
  dispatched runs on `main` collect browser coverage for the candidate selected by Checks. Checks seals one UTC
  allowance date into the shard plan. Consumers accept only today or yesterday in UTC, including when a rerun
  retains the original Checks output.
- The required check is `ci-gate`. It checks producer results on every CI event and verifies the selected test
  reports from the current run.
- `ci.yml` plans and checks each run, calls `ci-tests.yml` for unit and browser shards, and reports the verdict.
  Only `main-browser-sweep.yml` may call `ci.yml`.
  Each shard manages its disposable PostgreSQL container with bounded startup and teardown. A teardown failure
  after evidence upload is reported as a warning, and the hosted runner discards the VM.
  `working-policy.yml` checks protected changes, `dependency-graph.yml` submits locked dependencies,
  `push-privacy.yml` screens each branch and tag push, and `image.yml` scans, attests and publishes deployable
  images and candidate handoffs. Limits live in the workflows. The [CI timing sample](.github/ci-timings.json)
  records first-attempt timings by job producer and event, using each run's slowest leg of each matrix.
- File a bug for a red scheduled run that day and link the run.
- Delivery reads the sweep's run list and workflow state daily. After more than 24 hours without a successful sweep on `main`, Delivery files a Bug and inspects the workflow state first.
  If the workflow was disabled inadvertently, Delivery re-enables it through the approved GitHub App. Otherwise, Delivery investigates scheduling.
- Every check, build, image publish and release job runs on GitHub-hosted runners, never on a machine of ours. A
  guard fails any workflow whose `runs-on` is not a GitHub-hosted label.
- Checks prepares the trusted plan and build inputs before static checks and the selected suites fan out.
  Suite shards follow measured times. Caches hold dependencies keyed by lock hash.
  Run archive downloads allow one second per 2 MB of the listed size, rounded up and bounded to 60–120 seconds.
  The first-attempt merge-group sample in issue 2684 transferred a 211 MB archive in at most 48 seconds on
  completed shards, with three downloads cut off at the old limit. Archive requests log elapsed time and received bytes.
  Default-branch PR shards receive the sealed Checks plan through a bounded job output and build web assets from
  the exact candidate and installed locks. These shards fetch the browser bundle when they need it.
  The gate keeps the Checks plan artifact for verification. The first unit shard replans independently, except
  on a unit-only PR, where the gate re-derives the selection and its shards.
- The CI toolchain build runs when its recipe, workflow, build script, runtime installer or dependency inputs change.
  The image label fingerprints those inputs and the scan policy. The build checks the signed Debian snapshot
  indexes and the locked Chromium and FFmpeg archive hashes, then verifies Python, Node and Chromium offline.
  The build checks the installed dependencies before packaging the ready-to-run image. The image contains the
  installed dependencies and runtimes. The Python and Node package managers are build tools.
  The scan blocks publication for fixable high or critical vulnerabilities. Any exception in the
  [ignore file](.github/ci-toolchain-trivy-ignore.yaml) requires independent review, a reason and an expiry.
  The default branch publishes and attests the scanned image digest for CI adoption.
- Workflows use only GitHub-owned and `docker/*` actions pinned by full commit SHA, with a read-only default token.
  A pull-request job has no secret and no write token; never run pull-request code with either, and never use
  `pull_request_target` on untrusted code. Workflows from forks get no secrets and need approval to run.
- The pre-push hook runs the public commit scan, the configured private text and privacy check, critical review
  verification and target freshness. Tests run in CI. The public privacy check also scans branch and tag pushes.
  Required CI checks the pull request opener against `.github/privacy-pr-openers.json` and validates prospective
  squash identities against `.github/privacy-identities.json`.
- The policy guard and trusted verdict run from `main`'s copy. They read policy data from the event's target base
  for pull requests and from the previous commit on a branch push. A newly created release branch uses its
  starting commit, and reader changes land before the policy or ruleset changes they support.
- Dependency pins, lock files and the product modules the checks rely on are allowed and get the label
  `changes what the checks run on` for visibility.
- The required check compares collected tests at the base and the head. It accepts name or literal label edits for
  standalone functions with direct inputs and plain assertions when both collections prove a one-to-one match.
  Automatic approval also requires the reviewed runner and collection inputs and unchanged PostgreSQL marking.
  A possible rename blocks until it can be proved. A removal ledger row cannot resolve it.
  Give parameter cases stable, descriptive labels before changing their inputs. Genuine retirements require a
  node-level removal ledger entry.
- Baseline source classifications are in `ci/failure-classifications.json`. The trusted gate reads the active
  failure ledger in `ci/known-failures.json`.
- Planted canary tests prove in every run that the reporter reports outcomes honestly.
- Full first-attempt scheduled and manually dispatched runs on `main` can record per-test-file Python and browser
  coverage in their receipts. After the normal verdict, the gate retains a combined test-impact artifact when
  the entire shard inventory has verified coverage receipts. Browser coverage follows assets requested by the test
  and their TypeScript dependencies. The artifact records unattributed source and incomplete test observations.
  Pull requests still use the existing protected selector.
- Migrations are checked append-only against the target branch (`migrations/safety.py`, `tests/test_data_safety.py`).
- The Static checks job typechecks the web project, including `generated.ts`, with the locked TypeScript compiler.
  `python scripts/generate_contracts.py` must leave no diff.
- The standard-client agent check runs on every pull request whose diff can affect it and in the Tier 3 full
  suite under the existing `ci-gate`. A pre-registered test client signs in as a test role, approves access through
  the consent API, lists tools and reads a schedule. With the deployment switch off (the default), check that
  every agent, authorize, consent, token and metadata endpoint returns 404.
- Delivery tooling retries every GitHub read and fetch on a transport error, a 5xx or an HTTP 499 with back-off (15 s,
  30 s, 60 s, 60 s, about 3 min, longer than the measured 30-90 s bursts on the GitHub edge), and on a rate limit
  (60 s, 120 s, ...). A write retries only when it is idempotent (a fast-forward push of one fixed commit, disabling
  auto-merge); any other write that fails on a burst is re-read before it is tried again, never repeated
  blindly.
- Set `TZ=UTC` when committing. CI enforces `+0000` author and committer dates and checks public commit identities
  and identity trailers. The App publisher requires its configured neutral identity and trailer-free branch commits.

## Test policy
- Preserve test and lint coverage when moving checks between tiers. Use the protected test-removal process and
  record two weeks of evidence before removing a test file that only detects change. Keep authorization, privacy,
  migration and concurrency tests.
- Fix failing checks at the root and cite the reproduction and repair. A retry, wider timeout or test skip cannot
  qualify a change. The first test attempt determines the verdict for single-replica plans. See § Deviations for
  hosted dependency setup retries and retained test allowances.
- Repair what a failing test asserts. Keep the assertion when replacing a test, or identify the design decision
  that made it obsolete. Before calling a PR-only failure flaky, show repeated outcomes or an independent
  mechanism and improve the assertion's diagnosis.
- A fixed bug in rule resolution, rule checking or auto-scheduling that a small rota reproduces adds or extends a
  golden scenario (`tests/scenarios/golden/v1/`: manifest, scenarios, known gaps, seeded through public API commands)
  with its expected outcome and check, in the same pull request; `scripts/golden_scenarios.py` seeds the pack and
  `tests/golden_checks.py` holds its acceptance checks. When the pack cannot state it (no binding rule,
  outside the CP-SAT path), the pull request says so and the regression test sits with the code it fixes.
  Extend that pack. Department-scale fixtures stay in `tests/scheduler_departments.py`.
- Fix and retire existing allowance rows. Retire baseline quarantine entries in the append-only
  `tests/quarantine-retired.json` and remove repaired unstable rows from `tests/quarantine.json`. New
  defects must be fixed before merge without adding a skip, quarantine, or known-failure entry.
- A timing or performance test is never re-run blind: read its recent CI history first. If it failed in 3
  or more of the last 10 runs, or misses its budget at its best measurement, it is a real miss: route it to its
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
- Run change checks, including fail-before tests for a critical fix, on approved test hosts. Browser tests and
  full suites run only on hosted CI, never on shared test hosts or developer PCs. Keep tests, lint and builds off
  the operator's PC.
- For focused tests on an approved development machine, use `python scripts/affected_tests.py --run` within
  that machine's bounds and use a disposable database for PostgreSQL tests. On a shared Linux test host, run each
  local `postgres:17` container with `--network host` on a distinct port, or keep one long-lived container per
  worktree; default bridge networking churns host links and drops other sessions' connections. Cap local
  PostgreSQL and solver runs at `pytest -n 2` and `ROTA_SOLVER_WORKERS=2`.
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
- **ci** runs on each change with synthetic data.
- **dev** uses the admission gate in § Deploys. Test accounts have names ending "(test)".
- **staging: none**. The staging configuration is retained. There is no standing release-candidate install: each
  candidate runs on a temporary install with its own synthetic organisation and database, separate from dev, and
  is removed after its checks. The tag workflow still publishes a candidate handoff.
- **production** starts as a restricted alpha. The owner approves each deploy and tests the first installation
  before staff access opens. Use real accounts only. The owner creates the production administrator account.
- Dev and production use the same [Compose definition](infra/compose.yml). Shared Resources publishes it with
  per-environment inputs for image digests, credentials, storage, resource limits and private ingress. The deploy
  wrapper pulls the pinned images and waits for the services to be healthy when starting them. Migration checks
  use the operations profile. Schema changes run through the approved migration entry. Provision the per-install
  identity volume with the managed users file before starting the API. Run account setup through the API service
  so it uses the same identity store as sign-in. Preserve the existing users file when moving an installed service.
- Provision the private password-policy file for the API and its first-administrator commands on each install.
- Configuration and secrets are per environment. Secrets live only on the servers, never in the repository, its
  variables or its environments.
- Never copy one environment's data (database, backups, exports, files) into another, and never copy test
  identities or rotas into production.
- An approved dedicated install may hold a pseudonymised copy in its own organisation. Build it from source
  records with identifiers, contacts and numbers replaced and free text cleared, then load it through the app's
  import and commands. Treat the copy as personal data. Keep source records and re-identification keys in approved
  custody and apply role-based access, retention and leaver rules. A refresh replaces the copy. Keep evidence
  containing that data out of public text. Only production holds identifiable data. Before granting access beyond
  the owner and agents, shift the dates in that data as well.

### Worker job capacity

Set `ROTA_WORKER_INTERACTIVE_SLOTS`, `ROTA_WORKER_LONG_SOLVE_SLOTS` and `ROTA_WORKER_CPU_CAP` consistently on the API
and all workers sharing a database. The defaults are in `apps/api/settings.py`. Drain job workers before changing
these limits together. Each interactive slot reserves one CPU unit. The remaining CPU units are divided among
long-solve slots and bound CP-SAT's worker count. Multiple job workers can use additional long-solve slots.
The default CPU cap of 8 budgets job admission and solver threads. Actual CPU use is governed by the operating
system. On a host with fewer than eight CPUs available to job workers, set `ROTA_WORKER_CPU_CAP` to that CPU count
and keep the slot counts within the cap. Each pool requires at least one slot, so the smallest supported cap is 2.

With two or more interactive slots, checks can occupy at most the configured total minus one. This leaves a slot
for staffing options and planner previews even when several workers are running checks. With one slot, candidate
and check jobs share it.
Each job worker runs one check lane per check slot beside its main loop, so with three or more interactive slots
checks run side by side during a long solve. A catalogue proof runs exclusively of other long solves, feasibility and swap audience jobs.
Operations labels the configured limits as deployment-wide. Its API reports live lease counts for the current department.

Use 4 GiB per job worker process as a starting memory budget for the default slot mix at department scale.
A synthetic month of 150 people and 504 sessions exercised one native generation, one feasibility proof and one
staffing-options job concurrently in the same process. Measure peak resident memory again with representative
rules and sessions before increasing slot limits or running larger rotas.

### Bootstrap a new installation

1. On the POSIX host, create an output directory accessible only to its owner.
2. Run `python scripts/manage.py init-institution` with the first administrator and installation details,
   the recorded `--reason` and `--output` pointing to a new file in that directory.
3. Open the file privately and give the one-time setup link to the first administrator. The command prints the
   file path. If the transaction cannot be confirmed, keep the file private and check whether the installation
   was initialized before retrying with a new file.
4. Once the account has accepted its invitation, run `python scripts/manage.py grant-operator --username <name> --reason <text> --output <file>` on the host with direct database access to grant operator access in its department.

## Releases
- Start release-candidate preparation as soon as the milestone's work and candidate criteria are met.
  Track any blocker and its resolution on the affected milestone item.
- Use annotated `vX.Y.Z` release tags or `vX.Y.Z-rc.N` candidate tags. Both build, scan and publish an image for
  the exact commit.
- Candidate tags require full-suite CI at the exact commit. Use a nightly or manually dispatched run on `main`,
  or a run from a push to the protected release branch, before tagging.
- Before every candidate or final tag, qualify the exact tree with the full checks and require zero failed or
  skipped tests. The release tag tool runs `python scripts/check_release_version.py TAG COMMIT` from the target
  commit before creating the tag. Any authorized manual tag creation must pass the same check first.
  Cut a production release only from a qualified candidate on a Tier 3 LKGR SHA.
- Release tags are immutable. The Delivery Lead names the exact commit and the actor allowed by the
  tag-creation ruleset creates the tag on the Master Lead's recorded decision.
- Qualify the tagged candidate digest on its temporary candidate install while staging is off. Exercise the critical user journeys and
  speed gates. Rehearse rollback to the previous digest, check readiness and redeploy the candidate. Record
  the result with its deploy before requesting production approval (see the rehearsal deviation).
- Before every final release tag, the QA Lead sweeps every page for every role (`ROLE_NAMES`),
  desktop 1440 and phone 390, light and dark, the states in § Test policy and the critical journeys, looking at the
  screenshots. Fix the real blockers it finds first.
- Engine/compiler, validator, greedy, score and fairness version constants are bumped once per release, in release
  preparation, never per pull request.
- Run the agent check with the standard client on the candidate digest for every candidate before
  creating the final release tag. Keep the deployment switch off in production until the owner approves enabling it.
- `.github/release.yml` configures GitHub's generated changelog categories. Compile release notes from the pull requests'
  `Changelog:` lines with the standard GitHub Release sections `Highlights`, `Added`, `Fixed`,
  `Breaking & Upgrade Notes`, `Security` and `Milestone & Full Diff`. Include `Known issues` and `Limitations`
  sections. Build `Known issues` from the milestone's open issues, excluding blockers and test or CI issues.
  Add any open blocker that ships in a candidate by ruling.
- Only the tag build creates a candidate's GitHub Release. Add its notes afterwards by editing that release.
- The final GitHub Release is published from the tag with the release notes above and links back to its milestone.
  The milestone then gets its Release line and is closed.
- Release evidence is the tag, its build provenance and the verdict lines of its pull requests at their exact heads.
  Add a dated correction and disclose any change after approval the same day.

### Release and deploy speed targets

Measure elapsed wall time and report downtime by migration class. Promotion of the single attested candidate
digest at the final tag is tracked in [issue 1917](https://github.com/ShiftEZ-ai/shiftez-clinical/issues/1917).

| Interval | p95 target | Start → end | Evidence |
| --- | --- | --- | --- |
| Eligible LKGR SHA to candidate handoff | ≤2 min | Exact SHA passes full CI and code-scanning gates → handoff published | CI and code-scanning timestamps and prerelease publication time |
| Version tag to qualified RC | ≤10 min | Candidate tag created → checks, rollback rehearsal and healthy redeploy recorded | Tag and candidate deploy audit |
| Owner approval to healthy production | ≤5 min | Owner approves the exact digest → production readiness, version and digest verified | Owner decision and production deploy audit |
| Production user downtime | ≤2 min without a migration, ≤4 min with a rehearsed migration | First user-facing outage or write lock → user access restored and readiness verified | Production deploy audit |

## Deploys

- `image.yml` publishes each scanned `main` or `v*` tag build to the primary and public packages and attests the
  public digest. A tag's public image carries the tag name. Each commit has its own
  image concurrency group. Use exact digests for deploys because out-of-order builds can move the floating `dev`
  tag backwards. Workflows have no deploy access. The receiving system verifies the image ID and revision.
  Deployment commands live in the private runbook.
- **Dev admission gate.** During the transition the intended receiver deploys the newest green `main` commit with
  a scanned public image, with no per-build approval. After cutover, promote the scanned and attested artifact
  for the exact Tier 3 LKGR SHA unattended. Before startup the receiver verifies the digest and its `image.yml`
  provenance offline, pinning the signer workflow and `refs/heads/main`. It holds the deploy only when a
  destructive migration above dev's current schema revision is missing from the reviewed-destructive list
  (the non-production migration rule below). A failed health check rolls back to the last good digest. File a
  Delivery bug for a failed gate, deploy or health check. The operator record holds the commit, digest, time and
  health result.
- **Release-candidate handoff.** After the tag image is attested and the commit passes CI, `image.yml` publishes
  the prerelease and `handoff.json`. Before deploying its artifact, verify the named build attempt and CI gate,
  the exact digest, the signer workflow and the tag ref. Apply the non-production migration rule. Hold the deploy
  lock through startup, health checks and any rollback. The audit records the commit, digest and check results.
- Establish each non-production gate once. A critical gate requires an independent review and the Master Lead's
  recorded decision. Thereafter, each passing deploy records an audit row.
- **Production deploy gate.** Deploy the exact digest qualified in the candidate session for the same commit.
  Include the candidate session and rollback instructions in the approval request. The owner approves each
  deploy. Take the pre-release snapshot before starting (§ Backup and restore). See § Deviations for final tags
  that still build a separate image.
- **One department per organisation (v0.1.1).** The staff directory reads the whole organisation until issue 1392
  ships. Before each production deploy, the operator confirms that every organisation holding real data has exactly
  one department and records it in the deploy item. Department creation stays operator-only.
- Pre-pull the qualified image before requesting production approval.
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
- Before a production migration, stop writes under the deploy lock and verify a recovery point through the
  last committed write. If the online backup cannot recover through that point, take and verify a snapshot
  with writes stopped. Record the verified recovery point in the deploy audit before migrating.
- **Non-production migration rule.** Non-production candidate and dev deploys require image provenance and the
  reviewed-destructive list. The list check covers only destructive migrations above the install's current schema
  revision. Revisions it has already applied never hold a deploy. A dedicated install holding the pseudonymised
  department copy follows the Synthetic non-production data row in § Deviations before a destructive migration.
- Before redeploying during a diagnosis, save the API and worker logs. Redeployment replaces the containers.

## Backup and restore

- For upgrades, take and verify the release snapshot online before requesting production approval.
- Production alpha (owner decision, 1 Dec 2026): no scheduled backup. The deploy step takes a full database snapshot
  before each release and stops the deploy if the snapshot fails. It keeps the last 3 on the production host
  (owner decision, 4 Dec 2026; see the backup-host deviation). On the first install, the snapshot is taken right
  after the schema is created and before any app service starts or real data is loaded. On the first alpha release
  only, restore it once into a scratch database on the production host to prove it works. Keep snapshots in
  production backup custody. The backup schedules, their targets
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
| One attested artifact across environments | Version tags build and attest a separate scanned image instead of promoting the original digest. Promotion at the final tag is tracked in issue 1917. | 2026-12-23 |
| Automatic dev deploys, LKGR promotion and candidate checks on dev | The Shared Resources Lead must fix migration execution in the dev deploy receiver and prove it applies a pending migration. The Delivery Lead then deploys the newest green `main` build, reads back the running digest and resource limits, and qualifies automatic deployment over two consecutive green builds. [Issue 1279](https://github.com/ShiftEZ-ai/shiftez-clinical/issues/1279). | 2026-12-10 |
| GitHub deployment rows and candidate rollback rehearsal | The deploy audit is the record for receiver evidence while deployment-row integration and a recorded candidate rollback rehearsal are pending. The rollback command is in the operator runbook because it needs the receiving environment's configuration. | 2026-12-23 |
| Synthetic non-production data | An approved dedicated install may hold a pseudonymised copy for realistic acceptance. Treat it as personal data and verify a backup before destructive migrations or replace the copy. | 2027-03-01 |
| Scheduled production backups and quarterly restore evidence | The initial production alpha uses an approved pre-release snapshot and an initial restore rehearsal. Scheduled backups and quarterly production restore evidence apply after the alpha. | 2026-12-09 |
| Backups on a second host, encrypted at rest | Owner decision, 4 Dec 2026: during the alpha, snapshots stay on the production host and are not separately encrypted. Losing that host loses the data and its snapshots together. Moving copies off the host and encrypting them is the next backup step, before staff are invited. | 2026-12-09 |
| Nightly quarantine reporting | Separate nightly reporting for retained quarantine is tracked in issue 1003. Its implementation started on 8 Dec in a separate change. The scheduled nightly runs from 4 to 6 Dec were cancelled, and their causes are fixed on `main`. Proof waits for the first hosted nightly run after the issue 1003 change lands. | 2026-12-10 |
| Tier 1 PR gate, review timing, verdict enforcement and required checks | The publisher refuses the first push of a critical head without an independent GO covering that head. The Delivery Lead retires that rule only after a separately reviewed policy and publisher cutover makes the independent reviewer App's `review-verdict` status a required check and Delivery verifies its enforcement and the review and code scanning evidence for the exact merge candidate. [Issue 2261](https://github.com/ShiftEZ-ai/shiftez-clinical/issues/2261) and [issue 2354](https://github.com/ShiftEZ-ai/shiftez-clinical/issues/2354). | 2026-12-12 |
| Critical-path scope | [PR 3036](https://github.com/ShiftEZ-ai/shiftez-clinical/pull/3036) linked AGENTS.md to `ci/review_required_paths.txt`. The list covers paths outside the standard's critical classes, including dependencies, install files and broad API and infrastructure patterns. The publisher also retains a PR's critical classification when the diff shrinks. The Master Lead decides whether to narrow the list or retain a standing deviation. [Issue 2261](https://github.com/ShiftEZ-ai/shiftez-clinical/issues/2261). | 2026-12-15 |
| Existing test allowances | Legacy quarantine entries still honoured by the gate include known failures. The QA Lead clears ineligible entries as their causes are fixed. The Delivery Lead limits admission to proven flaky tests outside authorization, privacy, migration, concurrency and safety rules. Each entry needs a High Bug with a named owner and due date. Delivery enforces the 10-entry cap, makes entries block again at expiry after at most 14 days, and removes or escalates them in the daily check. [Issue 3219](https://github.com/ShiftEZ-ai/shiftez-clinical/issues/3219). | 2026-12-11 |
| Zero failed or skipped tests before a v0.1.1 tag | The approved exception retains visible failures and reviewed skips. On the exact release tree, the QA Lead verifies that every quarantined test has an open issue with an owner and a due date. At most 258 quarantined tests may fail. Hard-limit tests must stay out of quarantine, known failures and skips. Before the first production deploy, the QA Lead clears safety, tenancy, privacy and data-safety quarantine and halves the rest. [Issue 3244](https://github.com/ShiftEZ-ai/shiftez-clinical/issues/3244). | Ends at the first production deploy, review 2026-12-10 |
| CI setup retries | The hosted browser dependency install still retries a mirror or installation failure so it can produce test evidence. PR 3186 cuts the install from 3 attempts to 2 of 600 s each. Across 2,156 runs from 1 to 8 Dec, online fallback installs took 549 s at p99.9, and all 5 stalls recovered on the second attempt. The 2-attempt bound stays unproven on a live runner until an online fallback install runs; the last one ran on 3 Dec. The root fix in issue 1458 is one verified, version-matched browser package input, which retires the per-shard online installs. Test verdicts use first attempts as described above. | 2026-12-15 |
| CI job limits | Browser, Checks, `ci-gate` and image publishing keep longer limits than the timing sample supports while artifact transfer and browser setup are addressed and more image runs are measured (issues 856 and 1458). In the week to 8 Dec, the browser job p95 was 1,069 s. The browser limit can come down only after the online fallback install is retired, because one stall plus a slow shard needs about 41 min. The slowest impact-mode unit shard takes 17.2–17.6 min against the 20 min unit limit, and the 27 Nov timing sample predates impact coverage. Include release-branch and tag events in measurement. | 2026-12-15 |
| Tier 1 feedback and merge-queue duration | Over the 24 hours to 08:00 UTC on 8 Dec, 218 completed PR runs into `main` took p50 17.6 min and p95 76.5 min from run creation to `ci-gate` completion, against the 2 min p95 target. Most runs that fanned out Unit shards ran at most four at once, below the configured limit of 12. `main` has no merge queue, so no merge-queue duration is measured. The inventory of jobs moved to Tier 3 still needs to be recorded. | 2026-12-11 |
| Formatter and pre-commit coverage | Hosted static checks enforce whitespace, generated contracts, Python lint and TypeScript types. Language formatter checks and a staged-file pre-commit hook are pending. | 2026-12-23 |
| Dependency update groups and PR review | The dependency graph submits the locked dependencies for alerts. Weekly grouped update configuration and a PR dependency-review workflow are absent. | 2026-12-23 |
| Code-scanning alert dismissal | Until the project App has security-events write, Delivery uses the authorised operator session for a reviewed dismissal and reads the outcome back. | 2026-12-23 |
| Release and deploy speed targets | Timing evidence is incomplete, and recorded candidate qualification and production deploys exceeded their targets. The Delivery Lead clears the gap when recorded p95 meets each target. | 2026-12-18 |

## Hotfixes
- Track a hotfix on its own item. For an urgent fix to a shipped version, use the temporary release-branch
  flow. Qualify the candidate digest and get the owner's yes before deploying to production.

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
- Security reports go through GitHub's private vulnerability reporting. When removing an exposure from an issue,
  PR or comment, remove each affected saved revision and verify the current text and remaining revisions with
  the privacy check. Delivery includes edit history in its leak sweep.

## Data retention

- Personal data includes staff directory and contact details, accounts and access records, rota assignments,
  training, requests, availability, preferences, notification and calendar records, and feedback. Records without
  an expiry are kept for scheduling and history. Archiving a draft preserves its contents.
- The application offers administrators an audited leaver workflow. After the person is marked inactive,
  `person.anonymise` clears identifying directory and account fields, private notes, copied delivery addresses
  and unapplied staged payloads. It disables sign-in and revokes active sessions, calendar feeds and agent grants.
  Rotas and fairness keep a former-staff reference. See `apps/api/services/leavers.py` and `tests/test_leavers.py`.
- Publication and audit evidence is never deleted or rewritten, with two exceptions: the leaver workflow removes
  private leave reasons from availability history, and authentication events age out as described below.
  Publications, audit records and definition history can retain personal references indefinitely.
- Worker cleanup deletes expired sessions after `EXPIRED_SESSION_DAYS`, sign-in attempts after the sign-in rate
  window plus one day, rate-limit rows at their expiry and authentication events after
  `password_login_audit_retention_days`. Mailbox consent expires at `oauth_flow_minutes`. Cleanup removes the flow
  after use, expiry or loss of an active session or eligible access. It removes mailbox connections when access ends.
- Admitted foreground activity stores one timestamp and deadline per session plus its policy context. The worker
  removes these records in bounded batches once their sessions are gone. PostgreSQL stores them in the same database
  as the sessions. File-backed SQLite uses a companion database in the same directory so it can record activity
  during a write to the main file. To retain active sessions in a local copy, stop writers and use a WAL-aware
  SQLite backup for each database before restarting them. Restore both backups from the same copy.
- The worker clears screenshots at the contract's `screenshot_days` limit and staged edits at the department's
  `bulk_staged_days` limit. The report or lifecycle record remains. Solver resume state expires under
  `generation_resume_days`. Search checkpoints stay private until an eligible result passes canonical
  validation. A lost lease can finalize a committed result or run another attempt when the budget permits.
  Continue carries elapsed search time from the preceding run or clash phase. The frozen manifest records the terminal
  state and the retained result, including when a worker fails or a run is cancelled. See `apps/worker/main.py` for cleanup.
- When auto-schedule continues after a clash, completion replaces the earlier candidate evidence for that run in
  the same transaction as its result. Failure or cancellation removes unreferenced clash evidence in the same
  transaction as the terminal run update. Like expiring solver resume state, this derived solver output falls
  outside the data-safety limit.
- Each agent tool call records only its time, grant, client, tool, outcome and correlation ID.
- Retain agent call rows for 90 days by default. Set `agent_call_retention_days` in deployment configuration
  (30 to 3650 days), following `password_login_audit_retention_days` in `apps/api/settings.py`. Expire rows in
  batches through the existing authentication-event retention pass in `apps/worker/main.py`.
- The worker prunes expired single-use agent consent requests in bounded batches. Grant, consent and revocation
  events stay in the audit log indefinitely. Agent call expiry is a data-loss critical change and needs one
  independent review. Its first production run requires the owner's approval for the production deploy that ships
  it, with agent call expiry named in that approval.

## Speed and quality gates
- Measure before setting any limit (timeout, deadline, budget, cap). Raising a limit needs a new measurement and
  is never part of a fix PR. Security, data-protection, resource and fail-closed bounds stay in force. Diagnose
  timeouts at their source.
- Measure candidate speed in the browser with production-equivalent resources. Hold the deploy lock through
  the measurement.
  Use a written definition of "usable" and record the agreed tolerance with each gate number.
- Before tuning a slow action, get its waterfall (every request, with server and client time).
- **Go-live gate (v0.1.1):** pages ≤ 3 s at 150 people; a 150-person publish succeeds; a
  hand-edit save ≤ 5 s in the browser until the screen is editable again. The save number counts only when
  "Saving…" shows at once and the page stays usable, the next edit is possible during the background check,
  the save reply carries the edit's own findings (safety included), and the release notes carry a known-limitation
  line.
- Performance work is measured before and after; the regression budgets in `tests/test_rule_map.py` and
  `tests/test_scheduler_performance.py` hold. CP-SAT is measured on representative workloads with bounded time and
  resources.
- Use the latest 150 first-attempt PR gate runs for feedback. Measure wait from creation to start, setup from
  start to the first lint or test step and execution from there to completion. Report misses against the Tier 1
  targets of p95 at most 2 min, p50 under 1 min, pickup under 5 s and setup under 15 s. Use the timing sample
  under Checks. Whenever `main` uses a merge queue, also measure its wall time. The daily delivery record
  includes first-commit-to-main lead time and where it waited.
- Proposal reconciliation uses the department's existing diagnostic time. The deployment setting
  `ROTA_PROPOSAL_SUBSET_SEARCH_PERCENT` in `apps/api/settings.py` reserves part of that time for finding a safe subset.
- PR runs cancel superseded runs for the same PR. After each push to `main`, `conflict-cancel.yml` cancels a PR CI
  run when GitHub reports its own PR's current head as `CONFLICTING`. That head cannot merge, and its `ci-gate`
  does not pass after the cancel. Unknown mergeability, or a head with open PRs into another base, keeps the run.
  The current CI workflow groups other events by run ID.
  The Tier 2 guard and main browser sweep coalesce pending runs. Push privacy and other per-event screening
  use a unique run group with cancellation off. Each workflow run fits the
  `pool` in `.github/ci-settings.json`. Matrix limits run shards in waves, and `tests/test_ci_job_pool.py`
  fails any workflow that exceeds the cap. GitHub queues excess jobs. Shrink Tier 1 when PR checks queue.
  Re-measure when runner capacity, jobs per run or pickup time changes, and at least once per release.
  Track the job-pickup p95 against 30 s during the transition.

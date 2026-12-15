# Orchestrator runbook (and current state)

For the lead Claude session that dispatches ticket agents, reviews, and merges. Read with `TICKET_STANDARD.md` (how tickets are written and verified) and `docs/AGENT_BRIEF.md` (what build agents follow). **Read `docs/agents/LESSONS.md` first** (problems already hit and solved; add an entry whenever you get stuck and solve something). Tickets live in **Toka** (§0), not on GitHub. The plan's entry point is the index ticket **BE#351** (find its EF number with `toka view BE#351`).

## 0. Tickets live in Toka (since 2026-12-15)

All 1,022 GitHub issues of the three repos (backend, frontend, landing) were imported into one Toka project, **EximFlow**, at https://toka.magicagents.online (identifiers `EF-1` … `EF-1022`, then new ones). **GitHub issues are frozen history: nobody reads or writes them any more.** Pull requests, branches and CI stay on GitHub.

Use the `toka` command for every ticket read and write (never `gh issue`). Install and sign in once per machine:

```
install -m 755 scripts/agents/toka.py ~/.local/bin/toka     # needs ~/.local/bin on PATH
cp docs/agents/toka_map.json ~/.config/toka/map.json         # lets toka resolve old BE#123 / FE#54
toka login                                                   # opens the browser; token in ~/.config/toka/token.json
```

| Task | Command |
|---|---|
| Read a ticket (add `--comments` for the thread) | `toka view EF-123 --comments` (the old `BE#123` / `FE#54` also work) |
| Pick work: Ready column, epics excluded, highest priority first | `toka ready --limit 30` |
| Start / finish / block | `toka move EF-123 "In progress"` / `"PR open"` / `Done` / `Blocked` / `"Needs spec"` |
| Comment (amendments, stop reasons, merge notes) | `toka comment EF-123 "text"` or `toka comment EF-123 - < file.md` |
| Labels | `toka label EF-123 --add risk:high --remove model:sonnet` |
| Create | `toka new --title "…" --body-file spec.md --column "Needs spec" --labels model:sonnet,area:backend --parent EF-45` |
| Search | `toka find "text"` |

**Mapping from the GitHub labels.** The board columns replace the `status:*` labels: `status:agent-ready` → **Ready**, `status:in-progress` → **In progress**, `status:pr-open` → **PR open**, `status:blocked` and `status:needs-owner` → **Blocked**, `status:needs-spec` → **Needs spec**; closed as completed → **Done**; closed otherwise → **Canceled**. The other labels (`model:*`, `risk:*`, `size:*`, `wave:*`, `area:*`, `epic:E##`, `type:*`, `country:*`) are unchanged on the ticket, plus `repo:backend|frontend|landing` to say which repo a ticket belongs to. Sub-issues are child tickets (`parent`). Milestones V1–V1.5 are Toka milestones. Every imported description starts with a link back to its GitHub issue.

Sections below were written for GitHub issues: read "label `status:X`" as "column X", "`gh issue edit/comment/close`" as `toka label/comment/move`, and `#<n>` of an old ticket as `BE#<n>`. New tickets: branch `t/ef<number>-<slug>`, worktree `t-ef<number>`, PR body line `Ticket: EF-<number>`.

## 1. Paths

| What | Where |
|---|---|
| Backend main checkout (on `main`) | `/Users/kushaldulani/Documents/projects/nt/eximflow/eximflow-backend` |
| Frontend main checkout | `/Users/kushaldulani/Documents/projects/nt/eximflow/eximflow-frontend` |
| Ticket worktrees | backend `eximflow-wt/t-<issue#>`, frontend `eximflow-frontend-wt/t-<issue#>`, branch `t/<issue#>-<slug>` from `origin/dev` |
| Backend contract for the frontend | `eximflow-wt/dev-contract` (detached at `origin/dev`); refresh after every backend merge: `git -C eximflow-wt/dev-contract fetch -q origin && git -C eximflow-wt/dev-contract checkout -q --detach origin/dev && (cd eximflow-wt/dev-contract && make openapi)` |
| Cloud gate (default; #664, FE #240) | `scripts/agents/cloud-gate.sh <pytest args>` (backend) / `scripts/agents/cloud-gate.sh "<vitest args>" "<playwright args>"` (frontend): runs the ticket's gate on GitHub's runners from a throwaway `gate/*` branch; prints PASSED/FAILED + run URL |
| Docker gate (local fallback only, max 3 heavy test runs at once) | `scripts/agents/docker-gate.sh <command>` (in any backend worktree) |

GitHub: owner `kushalninjatech` (gh CLI logged in as kushalninjatech; push over SSH). Orchestrator may merge PRs (`mcp__github__merge_pull_request` is allowed). Build agents never push or merge; they commit, the orchestrator pushes and opens the PR.

## 2. The loop (per ticket)

1. **Pick** from `toka ready` (Ready column, epics excluded), highest priority first (see §6). Check *Owns* doesn't overlap a ticket in progress.
2. **Prepare:** `git -C <repo> worktree add -q -b t/<n>-<slug> <wt path> origin/dev`; `toka move EF-<n> "In progress"`.
3. **Dispatch** a fresh agent (not a fork) with the template in §4. Model: the ticket's `model:` label (`model:haiku`, `model:sonnet`, `model:opus`); `risk:high` always means Opus. Never dispatch a `type:epic` issue: epics are never built, so their `model:` label is always `model:haiku`. **Always pass the model explicitly** (Agent tool `model`, workflow `agent({model})`): an omitted model falls back to the session model (Opus), which is how most Sonnet tickets ran on Opus before 2026-12-05. `batch-wave.workflow.js` resolves the model from the labels, skips tickets with no `model:` label, and caps a wave at 6 tickets.
4. **On report:** rerun yourself in the worktree: `make lint`, `uv run mypy`, `uv run lint-imports`, `uv run pytest -q -p no:cacheprovider tests/scripts <the ticket's hermetic tests>`, and the ticket's Docker tests through `scripts/agents/cloud-gate.sh` (never locally). Frontend: `scripts/agents/cloud-gate.sh "<vitest paths>" "<e2e specs>"` (Playwright runs there, not on the Mac).
5. **Review:** blind Opus review (template §5) for every `M`, every `risk:high`, and every Sonnet-built ticket except small mechanical ones; docs-only: orchestrator mechanical checks (paths exist, fields covered, `tests/scripts`).
6. **Fix round:** `SendMessage` to the *same* agent with the numbered defects (it keeps its context). Repeat 4–5 only for what changed.
7. **Merge:** `git fetch && git rebase origin/dev` in the worktree; resolve adjacent-append conflicts by keeping both blocks; re-chain migrations if two heads (`make heads-fix`, or the `alembic-heads` bot does it on open PRs after a dev push; §3i); `make api-coverage` refreshes row statuses (commit no totals and no `VERIFY.md`, #797); add an `API_PLAN.md` row for any new route with `x-screens` (else `tests/scripts/test_api_coverage.py` fails); push; open PR (body: what changed, AC evidence, review outcome, verification); **merge when GitHub CI's `check` is green** (on a PR: lint, types, boundaries, api-coverage, audit, secrets and the *affected* tests; the full suite runs on the push to `dev`; see §3i); then refresh `dev-contract` if the API changed.
8. **Unblock:** move tickets whose blockers merged from Blocked to Ready (`toka move EF-<n> Ready`) with a comment.

Per batch (or daily): one full gate on `dev` through the docker gate (`EXIMFLOW_REQUIRE_DOCKER=1 make check`, ~50 min) unless CI already covers it.

## 3. Policies learned (batch 1, 2026-12-03)

- Blind review caught real bugs in 6 of 8 tickets, for **both** models (a safety hole in #23, a "false Deep" in #21, a test that tested nothing in #18). Keep it for M/risk tickets.
- Sonnet passed first time on a small ticket once the brief's "Lessons from review" existed; feed every recurring review finding into the matching `docs/lessons/<area>.md` (one-line rule + one-line why).
- Agents stop correctly when a ticket is wrong (#23): amend the ticket in a comment (scope, which tests may change and how), then resume the same agent.
- Orchestrator misses so far: not running all of `tests/scripts` and `make lint` on review (both now standard).
- Frontend types must be regenerated from the fresh `dev-contract` right before merging a frontend PR (the backend moves underneath). Since FE #138 the frontend commits the contract: `pnpm contract:sync <path to dev-contract/openapi.json>` copies it to `contracts/openapi.json` and regenerates the client; CI runs `pnpm api:check`. Bump the operation-count pin in `tests/unit/api/ops.test.ts` with it.

## 3b. Policies learned (batch 2, 2026-12-03)

- **CI is now a real full-suite gate** (#369): 12 test shards (by test file, `PYTEST_SHARD_*` in `tests/conftest.py`) + `static` + aggregate `check`; ~15 min wall-clock. Before #369, `check` timed out at 20 min on every PR (batch 1 merged without a full CI run; the local gate later confirmed dev green). CI also runs on pushes to `dev`/`stage` (#375). Repo is public: hosted runners are free, but the account runs ~20 jobs at once (one PR = 17 jobs).
- **Run waves through the workflow** `scripts/agents/batch-wave.workflow.js` (build fresh per ticket → independent checker → blind Opus review → one fix round → re-check). Pass tickets as `args.tickets` (`ref` (EF-123), `n, repo, wt, branch, model, review, risks, extra`). Resuming a stopped ticket = same script with `extra` "RESUMING: read the latest issue comment".
- **Migration tickets merge as a train**: stack the reviewed, unpushed branches (each = previous + own commits, migrations re-chained in order) with a fresh Opus "train builder" agent; open all PRs; let only the tail PR's CI run (cancel the others: the tail = dev + whole train); merge in order. Before each merge: `scripts/agents/train_step.sh <wt> <branch>` (merges dev in, resolves prefix-type append conflicts with `train_resolve.py`, refreshes API_PLAN row statuses (no totals or VERIFY.md since #797), lint, single head (`scripts/ci/alembic_heads.py --check`), tests/scripts, pushes). Don't touch a branch another agent is stacking on: use a temp worktree and `git push origin HEAD:<branch>`.
- **Never force-push** (blocked). Rebase only branches that were never pushed; afterwards use GitHub update-branch or merge `dev` in.
- **Tickets don't auto-close** (PRs merge into `dev`, and Toka has no PR link): after each merge `toka comment EF-<n> "merged in PR #<pr>"` then `toka move EF-<n> Done`.
- **New English keys need ar/fr/es** (locale parity tests): the frontend checker runs the whole `pnpm vitest run`, not only the ticket's paths.
- **Frontend e2e already fails on `main`** (`/payments/ageing` at 1024, overflow at 390 px, touch targets): pre-existing; merge on a green `check` until the follow-up fixes it.
- **Typed-client regeneration** needs label/mock updates when the backend adds enum values, and bumps the operation-count pin in `tests/unit/api/ops.test.ts`.
- **Pack tests follow the tier** (#374): new packs below Deep need only identity checks; `tests/packs/test_tax_id_check.py` tables and `docs/reference/verify_register.yaml` are append-only for pack tickets; `tests/packs/pack_baseline.py` is orchestrator-owned (raise `ROW_FLOOR` when a ticket deepens a row).
- **Agents stop well on wrong tickets** (6 stops this batch, all real): answer with an issue comment that amends ACs/Owns, then resume.

## 3c. Policies learned (orchestrator session 3, 2026-12-03)

- **Trains break on stale test premises, not just on code.** Train 2's tail failed on existing tests that hard-coded "a country without a pack" (BR, SG) or assumed every pack declares something. Fix such tests on `dev` first, in a test-only PR (#394: `tests/packs/no_pack.py::country_without_a_pack()` picks it from the registry). Never patch them on the tail.
- **A product bug found on the tail goes on the branch that introduced it**, then gets merged forward through the later train branches (#25's declaration fallback; #128's duplicate `FactStatus` enum). Before branches are pushed, rebase. After they are pushed, merge each branch into the next (`git merge <prev>` in each worktree, in order), push all, cancel every CI run except the tail's.
- **After a squash merge, merge the predecessor's final branch first.** The next train branch shares no history with the squash commit, so `train_step.sh` alone conflicts on everything. In the next worktree, run `git merge origin/<previous branch>` first, then `train_step.sh`. `scripts/agents/train_next.sh <n> <branch> <prev-branch>` does both.
- **Two classes with the same name break OpenAPI.** FastAPI then names both schemas by module (`app__core__..__FactStatus`), the public `FactStatus` schema disappears, and the frontend's typed client loses it. Reviewers: grep each new `class X(StrEnum)` name across `app/`.
- **The Docker gate drops `DYLD_*` variables** (macOS SIP strips them when they pass through `env`/scripts). WeasyPrint/pdfium tests then *skip* locally, and an agent's "passed" means less than it says. CI on Linux runs them. For PDF work, pass the variable through `--env-file` or run the PDF tests outside the gate (they are hermetic).
- **`gh pr checks` exits non-zero when any check fails.** A watcher must use `gh run view <id> --json status,conclusion`. After `gh run rerun`, wait until the status leaves `completed` before waiting for it to finish.
- **Waves stop on real ticket gaps (4 of 15 this session: #128, #196, #283, and #55 earlier).** Answer with an amendment comment: decide, widen *Owns* minimally, re-scope ACs, split out a new ticket if needed (#396). Then resume in the next wave with `extra: "RESUMING: read the LATEST issue comment"`.
- **Wave cost:** a 5-ticket Opus wave ≈ 2.5M subagent tokens and 45–90 min. A 4-ticket mixed wave ≈ 0.8M and 12 min.

## 3d. Policies learned (orchestrator session 4, 2026-12-04)

- **Run mypy before every push of a merged branch.** A keep-both conflict resolution appended an identical block twice (`AI_RUN_*` in copy.py); lint, heads and tests/scripts all passed and dev's `static` job went red. `scripts/agents/train_step.sh` now runs `uv run mypy` too.
- **`train_resolve.py` keeps one side of `docs/product/API_PLAN.md`,** which has hand-written rows; it silently dropped #45's `GET /exceptions` row. After any merge, run tests/scripts (test_api_coverage catches it) and restore the row. Better: take the other side, re-add the ticket's own rows, regenerate.
- **A train PR that conflicts with dev gets no CI.** Before relying on a stacked train's tail CI, merge the predecessor's final branch and dev into every branch, push, then wait for the tail run on that head.
- **Each squash merge to dev starts a full dev run;** older dev runs are cancelled by the workflow's concurrency, so only the newest counts.
- **Never edit a bash script while a background job runs it:** bash reads scripts as it executes, and the running copies break. Copy to a new file instead.
- **Parallel orchestrators:** say which tickets and migration ids each owns; when dev breaks, check for an open fix PR and message the other sessions before opening one. A PR's green CI ran on its old base, so two fixes for the same breakage can both merge and cancel out (#435 + #436 → #442). Details in `docs/agents/LESSONS.md`.
- **CI image pulls flake** (`ImageNotFound redis:…`): `gh run rerun <id> --failed`, then merge.

## 3e. Policies learned (session s5, country packs, 2026-12-04/05)

Details, commands and the rest are in `docs/agents/LESSONS.md`.

- **Deep-pack waves stop on tests that pin a pack's exact contents.** Seen: the verified-only pack list, coverage EXPECTED rows, ROW_FLOOR, exact parameter, key, registration and retention sets, and "a pack with no schema" examples. Before dispatching a pack wave, grep that pack's tests for exact sets on the lists the wave extends, and fix them first in one test-only PR (#435, #447, #457 did this). Every pack dispatch `extra` says: never assert exact sets; if only coverage EXPECTED/ROW_FLOOR fail because the pack got deeper, finish and report the values.
- **The coverage row and ROW_FLOOR are orchestrator commits on the ticket branch.** Compute with `tests.packs.test_coverage.depths` and `scripts/agents/floor_auto.py`; floors only go up.
- **One ticket per country per wave; the next wave builds on the unmerged train tail** (`base` option), so a country's chain never waits for CI. Siblings for the same pack built in parallel (EU #197/#211/#218) cost manual merges (repeated keyword arguments, ADR sections). Prefer a chain for one pack.
- **Pack trains without migrations** still merge as trains (only the tail runs CI). Stack with `scripts/agents/stack_fix.py` and check for duplicate register ids after every keep-both.
- **Workflow:** `prebuilt` re-runs review on a stopped-but-built ticket; `approved` stops the checker failing on orchestrator commits.
- **Two orchestrators, one dev:** look for an open hotfix PR and message the other sessions before fixing dev (#435/#436 removed both copies of a duplicated block; #442 restored one).
- **A pack that can't state the law** with the core types gets a small core ticket, never a workaround (#166 → #444).

## 3f. Policies learned (session de, core E08/E10/E11/E06/E12 tickets, 2026-12-04/05)

- **Premise stops moved from packs to registries.** Exact-set tests on the report catalogue, timer kinds, `ViewPage`, import kinds per role and the compose snapshot stopped 5 of 18 tickets. Relax them on dev in a test-only PR when you can (#456, #464, #478). Otherwise use an orchestrator commit on the branch, passed as `approved`. Only the tail's CI finds the ones outside the ticket's packages: budget one premise round per train.
- **Real ticket gaps get options, not guesses.** #299 (who the "salesperson" is; the engine can't see request filters) and #301 (goods receipts are PO-bound) are blocked with options and a recommendation on the issue. A report needs a migration id for its CHECKs: ask the owner up front (0537/0538).
- **Build agents read shared docs from their own worktree.** Pointing them at another worktree's path made two of them commit there.
- **Merging core trains:** `scripts/agents/train_go.sh` per step. After the train, diff dev against the CI-tested tail on the shared files (this caught an unreachable `return` that keep-both had left). A stack on another train's unmerged tail is built by merging that tail, not rebasing onto it.
- **Waves of 4–6 mixed tickets ≈ 1.8–2.2M subagent tokens and 40–80 min each.** Three trains (6 + 4 + 2 tickets) plus 4 singles merged in ~6.5 h.

## 3g. Policies learned (session s6, invoice tax, export controls, acceptance cases, 2026-12-05)

Details are in `docs/agents/LESSONS.md`.

- **Research a guard ticket's inputs before dispatch.** #60's AC4 asked finalise to require an e-invoice reference that every scheme builds from the invoice number finalise assigns. Research found it, and the AC was amended before review (send/share gate → #496). Ask: does the guarded action itself create what the guard needs?
- **A refusal on the default happy path is a premise round of its own,** often several. #60 needed one test-only PR (#492: an idempotent `live_lut` helper), one orchestrator commit for tests that merged in the meantime (#66's legends, reports helper), and one for app code (the demo seed). Budget a full-CI round on the ticket's PR to enumerate the rest, and grep `app/seed/` as well as `tests/`.
- **When another PR merges into code the ticket touches, merge dev and re-run CI before merging** (#116 landed before #60). A green run on the old base proves nothing about the pair.
- **Dispatch the first new acceptance case alone.** The harness carried four IN/DE-only premises: the case-list pin, the UTC vs company-day statement window, a USD base currency, and India's realisation process. Three builders in parallel all stopped on the same two. Premise fixes: #495, #501. Harness extension: #506.
- **Test-only branches built on a squashed tail:** `git merge -X theirs origin/dev`, then check `git diff --stat origin/dev HEAD` shows only the branch's own new files. To try a fix on an old-base branch, `git cherry-pick -n` it; never merge across a squash.
- **Approve Owns widening in the dispatch, not after.** API_PLAN/SCREEN_INVENTORY rows (#115, #116), the compose `loader.py` step (#66, #116) and hook installs in `main.py`/`celery_app.py` (#69, #116) were needed every time. Saying so in `extra`/`approved` saved checker rounds.
- **Wave cost:** a 5-ticket Opus wave with review ≈ 2.5M subagent tokens and ~55 min; acceptance cases ≈ 0.3–0.5M each; three research agents ≈ 0.65M in total.

## 3f. Agents and token budget (ADR 0250 §10)

- Dispatch with `subagent_type`: `builder` (Sonnet) by default, `builder-opus` for `risk:high`/`model:opus`, `reviewer` (Opus) for blind review, `mech` (Haiku) for renames/translations/label chores. `Explore` is overridden to Haiku.
- Builders read only the ticket, `docs/AGENT_BRIEF.md` (≤4KB core) and the matching `docs/lessons/` files; final report ≤120 words.
- Measure every trial with `uv run python scripts/agent_usage.py --since <day> [--ticket <n>]` (cumulative tokens per subagent, totals per model per day).

## 3h. Policies learned (session s7, s6 follow-ups, 2026-12-05)

Details are in `docs/agents/LESSONS.md`.

- **Spec drafts in parallel, one fresh Opus agent per ticket, in a read-only worktree on dev.** Six specs took ~10–25 min wall-clock (≈1.2M tokens). The agents can't comment on other issues (the classifier blocks it): they put cross-ticket notes in their own ticket body, and the orchestrator posts them.
- **Put research in the owner question.** The owner answered "research what other software does" to the bare $2,500 EEI question. A 3-minute research agent (regulation on govinfo, Census FAQ, Federal Register, vendor docs) got a decision in one more question.
- **Stack on unmerged branches instead of waiting** (`base` option): #278 on #506, #497 on #506, #510 on #500, the evidence wave on a pushed integration branch (`s7/evidence-base` = the export train tail + #511), #525–#527 on #498, #524 on both train tails. Nothing waited for a merge to start building.
- **CI is the bottleneck: about one PR run at a time** (17 jobs per run, ~20 concurrent). Cancel every non-tail run right after each push, including the second run GitHub starts when the PR is opened. Make new tickets the tail of an existing train rather than new singles. One green tail can prove a train plus whatever it was stacked on (#549 covered 13 PRs).
- **One merge script per train**, written to a new file: wait for the tail (`statusCheckRollup`, at least 17 completed checks), merge the head PR, then `train_go.sh` for each step. Never parse `gh pr checks` text: gh prints hint lines into it.
- **Pre-approve the §9 premises in the dispatch,** and let the builder commit them separately as "test: premise for #N (orchestrator-approved)". Before dispatching a ticket on a stacked base, grep the base's *new* tests for the facts it changes (#515 needed P2 and P3 from #514's and #512's new tests).
- **Siblings that remove register entries must not be resolved keep-both.** It re-adds what each sibling deleted (#525–#527). Run tests/packs after every stack_fix and drop the re-added ids.
- **Wave cost:** ~25 builds with review ≈ 9M subagent tokens over ~3 h. Most wall-clock went to CI queueing, not building.

## 3i. CI after #719 (2026-12-09): what runs when

- **Pull request:** `plan` (scripts/ci/select_tests.py) + `static`, `api-coverage`, `audit`, `secrets`, and `affected-tests` (1–6 jobs, 4 xdist workers each). `plan` maps the diff against the base branch to tests: changed tests, tests importing the changed modules (through app imports, not through `deps.py`/`router.py`/`main.py`), tests filed under the change's domain (folder or file name), tests that name a changed data file, the OpenAPI contract tests for `app/api`/`app/schemas` changes, the migration round trips only when `alembic/` or `app/models/` changed, and always `tests/scripts` + the RLS-on-every-table test. The **full suite** runs instead when the PR touches the `app/core/` foundations (`__init__`, `config`, `middleware`, `tenancy`, `exceptions`, `logging`, `tracing`, `clock`, `ids`; other `app/core/` modules follow the import graph since #797), `app/db/`, `app/main.py`, any `conftest.py`, `pyproject.toml`, `uv.lock`, `alembic/env.py`/`alembic.ini`, `infra/postgres/init.sql`, `tests/sharding.py`, `.github/workflows/`, the selector itself, or when the selection exceeds 40% of the test files.
- **Registry appends (#797):** a PR whose diff to a registry file (`permissions.py`, `constants.py`; and `app/core/copy/__init__.py`, `app/api/deps/__init__.py`, `app/api/v1/router.py`, `app/models/__init__.py`, which tickets no longer edit since #799: `app/core/copy/base.py` and `app/api/deps/base.py` are full triggers, feature modules follow the import graph) only *adds* lines counts as the names it defines (new top-level `NAME =`, `def`, `class`, first-party import targets, each with its own indented body) or changes (`NAME[k] = v`, `NAME.update(...)`, `NAME += ...`, `NAME.method(...)`). Selected: the app modules that mention one of those names as a word, the modules its imports name (a router include selects that endpoint's tests, a models append its model module), and the tests that import the registry directly. A removed or changed line (a moved block too) runs the full suite (`<path>: edits existing lines`), and so does an added line inside an existing definition: a new enum member, a role-set entry, a line in an existing function or import list (`<path>: changes inside an existing definition`). Non-Python files under `app/core/` (the copy catalogs) are full triggers. The plan JSON's `registry` lists the names; the 40% rule still applies, so a change to a widely used name (`OPS`, `SUBJECT_LABELS`) usually ends up full.
- **One Alembic head (#797):** `static` runs `scripts/ci/alembic_heads.py --check` on every event. After a push to `dev` that adds a migration, `alembic-heads.yml` runs `--fix --base origin/dev` on each open, non-draft PR to `dev` from this repo that adds a migration, and pushes the re-chain commit to that PR's branch only (never dev/stage/main). With `CI_BOT_TOKEN` (owner step) the push starts CI; without it the bot comments that `check` needs a rerun (add `ci:full` or push). Exit 2 (split base, two new roots) → a comment; a person re-chains.
- **Generated files (#797):** PRs commit no API plan totals and no `docs/reference/VERIFY.md`. A green `check` on a PR says nothing about the totals; they are printed in the `api-coverage` job summary of every push to `dev` (or locally `uv run python scripts/api_coverage.py --totals`), and VERIFY.md is that run's `verify-report` artifact (or `make verify-report` locally, git-ignored).
- Docs-only PRs (`docs/**`, `*.md` outside `app/` and `tests/`) run no tests unless a test names the changed file; `check` is still green. The job summary of `plan` lists the chosen files and the reason.
- **`ci:full` label** on a PR forces the full suite (adding the label starts the run; other labels start nothing and cancel nothing). Use it for train tails, for anything risky the selector can't see (behaviour reached only through the app, a shared helper used by name), and before merging a PR whose selective run looks too small.
- **Push to `dev`/`stage`/`main`, `merge_group`, nightly (03:00 IST, on `dev`) and `workflow_dispatch`:** the full suite, 8 shards × 4 xdist workers (#798: 9–16 min a shard, ~16 min wall; shard times vary ±30% with the runner's CPU, not with the packing). Every merge therefore gets exactly one full run (on `dev`), not two. A red `dev` run is the new signal that a selective PR missed something: fix forward first.
- **`check`** is the one result to watch: green only when every job that had to run passed and the tests that ran are the ones `plan` asked for. Job names stay `static`, `tests (N)`, `api-coverage`, `audit`, `secrets`, `check`; new are `plan` and `affected-tests (N)`. The number of checks per run now varies (a docs PR has 6, a selective PR ~7–12, a full run 12): wait for `check`, never for a fixed count (the old "at least 17 completed checks").
- **Merge queue ready:** `merge_group:` runs the full suite, so when the repos move to an organisation, turning on the queue with `check` required makes every merge tested on the combined head.
- **Durations:** full runs upload `durations-<shard>` artifacts; `test-durations.yml` (weekly) merges them into `tests/shard_durations.json` for packing and for the selector's shard count (`MAX_SHARDS` 8, `SHARD_BUDGET_S` 1800). The seconds are measured on 4 busy workers, so a job takes about a quarter of its budget; last refreshed in #798 from run 48502807275 (1,171 files, 331 min).
- **Integration stack (#798):** each xdist worker starts its own Postgres (tests-only `fsync`/`synchronous_commit`/`full_page_writes` off, data on tmpfs), Redis, Qdrant and RustFS, migrates once into the `eximflow_tmpl` template and clones its database from it; `private_stack` clones too (no second migration). Each worker prints `stack ready in …s (containers …, migrate …, clone …)` in the job log.
- **Agent gates** (`cloud-gate.sh`) run both pytest steps on 4 xdist workers.

## 4. Dispatch prompt template (build agent)

```
You are a senior <backend|frontend> engineer on EximFlow. Implement ticket <EF-n> exactly as written. Tickets live in Toka: use the `toka` command for every ticket read and write, never `gh issue`.
1. Read the ticket and its comments: `toka view <EF-n> --comments`.
2. Read docs/AGENT_BRIEF.md and the docs/lessons/ files matching the ticket (index docs/lessons/README.md) in your worktree. The ticket wins where they differ.
3. Worktree: <path>, already on branch <branch> from dev. Work only there. Run `uv sync` / `pnpm install --frozen-lockfile --prefer-offline` first.
4. Migrations: keep the reserved revision id; down_revision = current head (`uv run alembic heads`).
5. Commit, then run the gate on GitHub's runners: backend `scripts/agents/cloud-gate.sh <the ticket's test paths/-k>`, frontend `scripts/agents/cloud-gate.sh "<vitest paths>" "<e2e specs>"`. Never Docker tests or Playwright on this Mac; never the full suite (CI runs it). Fix and rerun until PASSED.
6. Commit on your branch (message ends with the Co-Authored-By line). Do not push your ticket branch, merge or rebase (cloud-gate.sh pushes only a temporary `gate/*` branch and deletes it).
7. Final message = the PR description (.github/pull_request_template.md) with branch, final sha, and the tail of every verification command. If you stop on a stop condition, put the ticket comment text in your final message.
Keep going until every AC is proven by a passing test you ran.
```

## 4a. Cloud builders (Claude Code cloud sessions; pilot 2026-12-09)

Build agents can run in Claude Code cloud VMs (Ubuntu, 4 vCPU, 16 GB, Docker) instead of on this Mac. Pilot: FE #224 and BE #653 built, reviewed, fixed and gated from cloud sessions; BE #47 stopped correctly on a ticket gap in 95 s. Docker/testcontainers (415 integration tests in ~12 min) and Playwright (preinstalled Chrome) both run in the VM. Details and timings: `LESSONS.md` "Cloud builders".

**One-time setup (owner):** the Claude GitHub App installed on both repos (without it the VM gets a bundle, no `origin`, and pushes fail with 403); each repo trusted once in a local `claude` (`cd <repo> && claude`, accept "trust this repository"; covers all worktrees). The default cloud environment (Limited network + package managers, no setup script) is enough: `uv sync` ~4 s, `pnpm install` ~8 s. No GH_TOKEN: `gh` is proxy-authenticated for REST (`gh api`, `gh run list/watch`); GraphQL commands (`gh issue view`, `gh pr …`) return 403 in the VM.

**Dispatch** (from the ticket worktree, after pushing the branch; `--cloud` needs a TTY, hence `script`):
```
git -C <repo> worktree add -q <wt> -b t/<n>-<slug> origin/dev && git -C <wt> push -q -u origin t/<n>-<slug>
toka move EF-<n> "In progress"
cd <wt> && script -q /tmp/launch-<n>.log claude --model sonnet --cloud "$(cat prompt-<n>.md)" </dev/null >/dev/null 2>&1
grep -ao 'session_[A-Za-z0-9]*' /tmp/launch-<n>.log | head -1        # the session id
```
Follow-up (fix round, "push and gate"), same session keeps its context and local commits:
```
cd <wt> && script -q /tmp/f-<n>.log claude -p "$(cat fix-<n>.md)" --cloud <session_id> </dev/null >/dev/null 2>&1
```
`--model` must be passed (the session runs the model you launch with; the pilot's ran `claude-sonnet-5-5`).

**Prompt = §4 template with these changes:** the VM has no Toka login, so paste the output of `toka view EF-<n> --comments` into the prompt file (do not give the VM a Toka token); ignore Mac paths in the ticket (work in the VM checkout, `git checkout t/<n>-<slug>`); backend: start Docker first if `docker info` fails (`nohup dockerd >/tmp/dockerd.log 2>&1 &`), run the ticket's Docker tests in the VM with `EXIMFLOW_REQUIRE_DOCKER=1 uv run pytest …` as the feedback loop, then `scripts/agents/cloud-gate.sh …`; frontend: Playwright in the VM only with a temporary, uncommitted config extending `playwright.config.ts` with `launchOptions: { executablePath: "/usr/bin/google-chrome", args: ["--no-sandbox"] }` (the Playwright browser download is blocked), the gate is the real check; **push the ticket branch** (`git push origin t/<n>-<slug>`, never others); if `git push`/`gh api` says "GitHub access to this repository is not enabled", call `add_repo` with `access: "push"`; the final message holds the PR description, final sha, gate URL. The orchestrator opens the PR from the Mac (GraphQL is blocked in the VM).

**Monitor without reading transcripts:** watch the branch and the gate refs from the Mac (`git ls-remote origin refs/heads/t/<n>-*`, `gh api repos/<repo>/git/matching-refs/heads/gate/t-<n>`, then `gh run view <id>`). A stop pushes nothing, so also read the session's end once per check (`RemoteTrigger get_run_log` with the session id: newest 200 events, 20–40K tokens, so not more than every 15 min; the last `result:` line is the final message).

**Afterwards:** the proxy rejects branch deletions, so every cloud gate leaves its `gate/*` branch: run `scripts/agents/gate-cleanup.sh` from the Mac (deletes only branches whose gate runs have finished).

**Parallel:** cloud builders cost no Mac CPU; the limit is GitHub's ~20 concurrent jobs. A gate is one job; a backend PR's CI is 17. Run up to 4–6 cloud builders at once; expect gates to queue 0–10 min behind PR CI.

## 5. Review prompt template (blind, Opus)

```
You are a senior reviewer. Review one implementation of ticket <EF-n>. Read the ticket and comments (`toka view <EF-n> --comments`). Standard: TICKET_STANDARD §8, AGENT_BRIEF and the matching docs/lessons/ files.
Code: worktree <path>; diff `git -C <path> diff origin/dev...HEAD`. Static checks/tests already pass. Read-only; hermetic tests allowed.
Look for real defects: <ticket-specific risks>. Output (< 450 words): scores 1–5 (correctness, tests, scope, conventions), defects with file:line and severity (blocker/should-fix/nit), verdict.
```

## 6. Token economy (pipeline v2; research in `research/token-efficiency.md`)

Cost ≈ turns × context re-read per turn. In order of payoff:
1. **Restart the orchestrator session** when its context gets long (rule of thumb: after ~15–20 merged tickets, or once a session has run ~4–6 hours, or when replies slow down). Before restarting, update §7 below and the index issue.
2. Sonnet by default; Opus only for `model:opus`/`risk:high` and reviews; Haiku for mechanical work (translations, counts, renames).
3. Build agents start fresh (never fork the orchestrator: forks inherit its whole context).
4. Reviews get the ticket + diff only, capped turns; Sonnet first pass for small tickets.
5. CI is the full-suite gate; agents run only affected tests locally.
6. Batch a country's pack chain (identity → customs → money → acceptance) in one agent session.
7. Trials pending owner OK: Ponytail plugin (minimal-code), LSP/Serena code navigation, output-trimming hook. A/B on ~10 tickets each before adopting.

## 7. Current state (update before every restart)

**CI (#719, 2026-12-09):** PRs run the affected tests (or the full suite when `plan` says so, or with the `ci:full` label); every push to `dev` runs the full suite once, in 8 shards × 4 xdist workers (#798). Watch `check`, not a check count. Details in §3i.

*As of 2026-12-05 01:15 IST (end of orchestrator session 4). Three orchestrator sessions ran in parallel from ~18:40: this one (trains 5–7 + singles), eximflow-b5 (country packs) and eximflow-de (E08/E10/E11/E12 backend batch). Each owns its tickets; see #351 for theirs.*

- **Backend `dev`**: Alembic head **0520** after this session's merges. CI on `dev` pushes is the full gate.
- **Merged this session (backend), all issues closed:**
  - **train 4**: #283 (#405), #318 (#406; orchestrator test amendment: the `{claim_id}` ban dropped, `claims` is a resource), #185 (#407), #253 (#408), #319 (#409).
  - **#410** external invitations in the auth directory (#412; ADR 0450). Owner item: Clerk's "Membership required" must be off before portal sign-in.
  - **train 5**: #40 (#413), #41 (#414), #45 (#415), #46 (#416), #51 (#417), #210 (#418), #36 (#419), #50 (#420), #186 (#421), #396 (#422), #323 (#423), #255 (#424).
  - **train 6**: #349 (#426), #214 (#427, option C: 403 `share_link_needs_approver`, no new action type), #274 (#428), #241 (#429), #411 (#430; ADR 0451, migration 0581).
  - **train 7**: #235 (#432), #233 (#433).
  - **singles**: #249 (#425), #173 (#445; migration 0520 re-chained onto 0433), #259 (#434), #111 (#431).
  - **fixes**: #436 + #442 (copy.py duplicate block, see LESSONS), #443 (RFQ tests read events by type).
- **Merged (frontend), issues closed:** #45 (#176), typed-client sync (#177), #7 (#178), #46 (#179), #61 (#180), #136 (#181), #44 (#182).
- **Open / not merged:** nothing from this session's queue (train 4, #396, E10, E11 and frontend #44–46 #61 #136 are all merged). Open backend PRs at stop belong to eximflow-b5 (packs: #457–#463) and eximflow-de (#455; its in-progress tickets are #324 #308 #295 #285 #220 #199 #146 #74). No open frontend PRs.
- **Orchestrator decisions this session (in the issue comments; the owner may revisit):**
  - #318: `/claims/{claim_id}` allowed (claims is its own resource).
  - #214: share links take option C (members without `approvals:decide` asking for commercial values or downloads get 403 `share_link_needs_approver`).
  - #233: option (a), B/L particulars block renders only when set; the compose_service hooks were accepted.
  - FE #44: backend shape wins; desk accuracy moved desk-local; scope widening accepted.
  - FE #46: `DesksApi.wake` keeps a placeholder `DeskTurn` from the 202.
  - #111: copy.py labels + one appended inventory test accepted.
- **Follow-ups to ticket:**
  - #235: RFQ sending proposes with `automation=FOLLOW_UPS`; a dedicated automation key needs an approvals CHECK migration.
  - #233: with no incoterm `master_values.freight_terms` is null but si.html.j2 prints "Collect".
  - #173: no index on `external_access_grants (tenant_id, subject_type, subject_id)`; `redirect_url` is null until the portal sign-in ticket.
  - FE #46: `wake` should return `DeskWakeRead`; `turnsOf` should take the cap; `GET /desks` is still mocked (backend #67).
  - FE #44: desks accuracy http stub; `?job=` validation; `pendingCount` ICU plural.
  - #40: no indexes on its date-range queries. #61 FE: the http e2e suite has not been run (needs a seeded backend). FE sync: `trade_flow` hardcoded "direct"; mock rule engine skips rules without a document type; 7 operations have no screen. #396: events carry no amounts; `payments:write` → `finance:write`. #255 route sits under /orders/sales-orders.
  - Carried over from session 3: see git history of this section (PR #404).
- **Owner decisions open:** `docs/product/DECISIONS.md` and #351; ADR 0250 decision 9; ADR 0301 §6; the decisions above. `eximflow-backend` is a **public** repository.

## 7b. Country-pack stream (session s5 = eximflow-b5, 2026-12-04 18:40 → 12-05 02:15 IST)

- **Backend `dev`** = `15c75cbd` after this stream's merges (no migrations; Alembic head unchanged by it). `dev-contract` refreshed at `15c75cbd`; `make openapi` clean. Locally on that commit: mypy passes and 4069 tests in tests/packs, tests/scripts and the country-pack endpoint tests pass.
- **Merged, 18 tickets (issues closed):**
  - **Wave 1** (#437–#441): #113 AE identity, #129 CA identity, #143 MX identity, #159 ZA identity, #190 EU export schema (ADR 0330).
  - **Train 2** (#447–#454): #183 US registrations / de minimis, #134 CA customs, #140 CA incentives, #148 MX customs, #151 MX tax, #167 ZA money, #114 AE customs.
  - **Train 3** (#457–#463): #444 levy base uplift (core), #197 EU import, #211 EU e-invoicing, #218 EU retention, #176 US customs, #126 AE VAT.
  - **Test-only premise PRs:** #435 (+ the duplicated copy.py block), #447, #457. **Docs and tools:** #446 (LESSONS.md, `stack_fix.py`, `floor_auto.py`, workflow `prebuilt`/`base`/`approved`).
- **Ready next:**
  - **#166** ZA customs: unblocked, agent-ready. Use #444's `base_uplift` for ZA import VAT; the build notes are on the issue.
- **Blocked:**
  - Acceptance tickets #256 (AE), #275 (CA), #276 (MX), #280/#287 (US, probably duplicates), #289 (EU), #278 (ZA). Their pack prerequisites are merged; all wait on #60 (plus #69 for AE and #116 for US). Their pre-flight file `tests/integration/e2e/cases/__init__.py` doesn't exist on dev although #32 is closed: check before dispatching.
  - Destination requirements #132 and #133.
- **Orchestrator decisions (on the issues; the owner may revisit):**
  - #113: `record_retention("AE")` = 8 years from issue (so 7-year corporate-tax records are never deleted early).
  - #114: an 8-digit tariff line outside a free zone is a warning (Dubai Customs Notice 02/2026).
  - #166: blocked on core ticket #444, not faked with a pseudo-levy.
  - #211: *Owns* widened by one `# --- #211` block in `CountryPack.narrowed_to`, where a member state's own treatment shadows the union row.
  - #218: member-state `record_retention` shorter than some national periods is left to #73 (note on #73).
  - Mexican sources are cited as the official URL plus the Internet Archive copy read.
- **Follow-ups to ticket:**
  - **Owner, #126:** the verified `UAE_E_INVOICE` row is stale against Ministerial Decisions 66/2026 and 197/2026. It needs expert re-verification or approval to edit.
  - **#148:** DTA fixed-amount cases need a fixed-amount levy type; the core doesn't normalise pedimento numbers with spaces.
  - **#197:** EU import VAT rates before 2025-07-01 aren't loaded (only EE, FI, RO, SK have dated rows).
  - **#176:** US entry numbers aren't normalised (hyphens optional); nothing warns on a 7501 filed after 10 working days.
  - **#211:** Italy's 2022 SDI phase holds two rules in one phase (`EInvoiceScheme` allows one phase per date).
  - **#218:** IE tax records count from issue, not completion of the transaction; AT/FI/SE start events should count from the end of the financial year.
- **Worktrees** `eximflow-wt/t-<n>` for all 18 tickets, plus `packs-premise-us-params`, `packs-premise-eu`, `agents-lessons` and `s5-clean-stop`, are kept (branches are never deleted).

## 7c. Core-ticket stream (session de = eximflow-de, 2026-12-04 22:37 → 12-05 ~05:15 IST)

Ran in parallel with s4/f4 (trains 5–7) and s5/b5 (country packs). Queue: E08 shipments/documents, E10 reports, E11, E06, E12.

- **Backend `dev`** after this session: Alembic head **0532** (chain 0520 → 0431 → 0432 → 0441 → 0437 → 0358 → 0531 → 0537 → 0440 → 0442 → 0528 → 0529 → 0532). `dev-contract` refreshed.
- **Merged (16 tickets), issues closed:**
  - **train S3-1:** #199 (#466), #220 (#467), #324 (#468), #285 (#469), #146 (#470), #308 (#471).
  - **train S3-2:** #295 (#474), #317 (#475), #325 (#476), #284 (#477).
  - **train S3-3:** #294 (#482), #316 (#483).
  - **singles:** #74 (#455), #110 (#473), #89 (#479), #122 (#480).
  - **test-only premise fixes:** #456 (report catalogue / P0 isolation), #464 (timer kinds ≥), #478 (ViewPage ≥).
- **Blocked on the owner** (options and a recommendation are on each issue):
  - **#299** sales report: who the "salesperson" is (new `sales_orders.owner_id` vs the commission rep vs `created_by`). The engine change (`ReportSqlContext.params`, `Report.group_as_parameter`) is approved in principle. Migration 0538 stays reserved. Rebuild from dev (the old worktree is based on a pre-train #295).
  - **#301** job work: goods receipts are PO-bound. Recommended option B: a subcontracting PO backs each job-work order.
- **Owner-reserved ids:** migrations 0537 (#295, used) and 0538 (#299).
- **Orchestrator decisions (in the issue comments):**
  - #110: re-point router tests to intake_classify.
  - #308: `GET /settings/cases` needs trade:read.
  - #295: opt-in `Report.default_filters`; single-valued buyer/currency filters.
  - #284: a part-paid guarantee keeps its timers and lapses.
  - #316: import-kind registration edits accepted; import duplicates don't count on the enquiry.
- **Follow-ups to ticket:**
  - #199 split/merge doesn't move #220 DG declarations or #285 document sets, and quality inspections keep the source `shipment_id`.
  - #220: a final declaration isn't marked stale when the product's DG data changes.
  - #285: `lc_id` isn't checked against the set's shipment; a merged file made before an item became cost-bearing stays viewable.
  - #295: the report engine's GROUPING SETS may double count in the existing currency groups (receivables ageing, realisation pending).
  - #146: hide input costs from roles without cost visibility; check the product is made in a party country.
  - #316: an HMAC timestamp/nonce against replay; expression indexes for the dedupe lookups.
  - #325: DOC-15 isn't in SCREEN_INVENTORY.
  - #122: confirm ECR's OCI referrers support at the first real release.
  - #308: the `return` link type now has a target (#294) and can be enabled.
  - Duplicated markers already on dev before this session: `# --- #410` in copy.py and `# --- #233` in compose/context.py (CI green; check whether both are intended).

## 7d. Invoice tax, export controls and acceptance stream (session s6 = eximflow-77, 2026-12-05 07:12 → ~12:30 IST)

Ran alone on the backend (de and b5 had stopped; d1 works on the landing site).

- **Backend `dev`** = `f029f8ff` after this session's merges. Alembic head **0582** (#116, `export_control_decisions`, → 0532). `dev-contract` refreshed after #116.
- **Merged, 11 tickets (issues closed):**
  - **Train T1** (#488–#491): #166 ZA customs, #115 export-control API, #66 invoice legends, #69 proof-of-export tasks.
  - **Singles:** #116 export-control checks (#493, migration 0582), #60 finalise tax checks (#494).
  - **Train T3** (#501–#507): #275 CA, #276 MX, #289 IT + PL, #256 AE, #287 US acceptance cases.
  - **Test-only premise PRs:** #492 (`live_lut` for IN invoices), #495 (any number of case files; step 10b on both sides of UTC), #501 (USD home country). **Docs:** #487 (reservations), this PR (§3g, §7d, lessons, research notes in `docs/agents/research/s6-*.md`).
- **Acceptance:** eight home countries now run the 13-step AI-off test: AE, CA, DE, IN, IT, MX, PL, US. Step 10c (tax treatment + proof-of-export task) runs unmarked for all of them.
- **Blocked:** #278 ZA acceptance, on #506 (the harness's `Proceeds` must carry a country's own realisation process). Branch `t/278-za-acceptance` @ `14a6a2d5` holds the finished case file.
- **Closed as duplicate:** #280 (of #287).
- **Orchestrator decisions (on the issues; the owner may revisit):**
  - **#60 AC4:** finalise never refuses for a missing e-invoice reference (finalise assigns the number the reference is built from). The snapshot records `e_invoice.required`. A send/share gate is #496.
  - **#60 proformas:** no refusal checks, but they are snapshotted.
  - **#116 AC6:** the drawdown reversal stays, but can't run while ADR 0098 forbids cancelling a cleared declaration (#500).
  - **#116 routes:** under `/orders/sales-orders/…`; screen SO-02i.
  - **#256:** an 8-digit tariff line for a non-Gulf export (the AE pack's `tariff_digits`), not the ticket's 12.
  - **#289 AC2:** covered by #60's tests, not by case files.
  - **Demo seed:** the demo company files a synthetic LUT valid to the end of the Indian financial year.
- **Owner decisions open:** US \$2,500 EEI test (domestic and foreign origin summed vs separate, #497).
- **Draft follow-up tickets (spec to finish before agent-ready):** #496 e-invoice send/share gate, #497 US EAR regime and AES codes, #498 e-invoice labels per scheme, #499 evidence-rule gaps, #500 #116 follow-ups, #506 acceptance harness `Proceeds`.
- **Other follow-ups:**
  - No shared step states an e-invoice scope or asserts the snapshot's `e_invoice` (gap C1 in `docs/plans/C-acceptance-gaps.md`).
  - MX EFIRMA isn't in the MX case (no synthetic value given).
  - US ABA 099999999 and Schedule D 5301 still need checking.
  - Shared step 8 posts a placeholder ITN reference.
  - Flaky: `tests/api/test_ratelimits.py::test_webhooks_are_limited_per_provider` (401 vs 429 once in CI, 3/3 locally).
  - #66: the QR prints as text (compose has no QR helper).
  - #115: licence search filters in Python.
- **Worktrees kept:** `eximflow-wt/t-{60,66,69,115,116,166b,256,275,276,278,287,289}`, `t-60-premise`, `t-60-combined`, `s6-reservations`, `s6-acc-premise`, `s6-acc-usd`, `s6-clean-stop`. The old `t-166` holds a stale s5 train and is not #166's branch.

## 7e. s6 follow-ups stream (session s7 = eximflow-d1, 2026-12-05 19:40 → 12-06 00:40 IST)

Ran alone on the backend. Other sessions merged #528 and #532 (agent tooling) meanwhile.

- **Backend `dev`** after this session: Alembic head **0585**; the dev CI run after both trains passed (chain 0582 → 0583 #500 → 0538 #299 → 0530 #301 → 0586 #510 → 0585 #513). `dev-contract` refreshed. Locally on dev after the trains: mypy passes; tests/scripts, tests/packs and tests/services give 10,675 passed.
- **Merged, 25 tickets (issues closed):**
  - **Singles:** #506 acceptance harness `Proceeds` (#522), #496 e-invoice send/share gate (#533), #278 ZA acceptance (#534).
  - **Pack train** (#535–#538, #546–#548): #498 e-invoice reference labels, #518 MX evidence, #521 ZA evidence notes, #497 US EAR/AES/EEI (owner decision C), #525 VN restated on Decree 254/2026, #526 IN IRN pattern + SEZ, #527 AE/EG reference labels.
  - **Export + evidence train** (#523, #529–#531, #539–#545, #549; one tail CI): #500 export-control follow-ups (0583), #299 sales report + salesperson (0538), #301 job work (0530, ADR 0414), #510 licence give-back (0586, owner decision B), #513 EXIT_CONFIRMATION (0585), #511 `EvidenceRule.any_of`, #512 `Deadline.day_of_month`, #514 EU, #516 AE, #517 CA, #519 EG, #515 PL evidence.
  - **Last:** #524 ZA verified evidence row restated (#550), built on both train tails.
  - **Docs:** #509 (reservations), this PR.
- **Acceptance:** nine home countries now pass the 13-step AI-off test: AE, CA, DE, IN, IT, MX, PL, US, ZA.
- **Owner decisions this session (on the issues):**
  - **#497:** option C. The US $2,500 EEI test treats domestic and foreign origin separately (15 CFR 30.37(a), Census FTR FAQ), with an info note when only their sum is over $2,500.
  - **#510:** option B. A person with approval rights gives a drawdown back with a reason (audited). Drawdowns can also be recorded by hand.
  - **Stale verified rows:** editing them is approved (PR #486 pattern). Done for VN (#525), IN (#526), AE/EG (#527) and ZA (#524).
- **Orchestrator decisions (on the issues):**
  - #497 E7–E10 premises.
  - #511 *Owns* widened to `coverage._tier_invoice_tax`.
  - #496 premise: `ShareLinkService(send_gate=…)`, with an open gate in the hermetic rig.
  - #515 P2 and P3 premises.
  - #301: the `subjects.py` registry block.
  - #525–#527 may edit #498's test.
- **Reserved / used ids:** migrations 0583, 0538, 0530, 0586 and 0585 are used, and 0584 was released. ADRs used: 0453 (#496), 0454 (#497), 0455 (#500 + #510 §5) and 0414 (#301).
- **Still open:**
  - **#520** IN evidence: blocked on #346.
  - **#499:** the parent stays open until #520 lands.
- **Follow-ups to ticket:**
  - **#299:** orders from accepted quotations don't apply the salesperson default.
  - **#301:**
    - bill lines can't be allocated to a job work order (vendor-bill changes are needed);
    - return-due reminders reuse `EXPIRY_REMINDER`;
    - `allowed_loss_pct` has no server default.
  - **#496:**
    - a credited, in-scope invoice with no reference blocks its CI for good;
    - older merged DOCUMENT_SET versions aren't gated (#222 should cover them).
  - **#510:** the hook's skip on a given-back line is permanent; a drawdown can be recorded by hand on a cancelled shipment.
  - **#513:** `TRADE_RECORD_TYPES` lacks EXIT_CONFIRMATION, so there is no default retention.
  - **#515:** day-of-month deadlines don't move off weekends or holidays (Ordynacja art. 12 §5).
  - **#497:** `eccn_if_controlled` fires only after an ITN.
  - **#278:** the acceptance README case list lacks ZA; step 11 is still named `irm_ebrc`.
  - **#511:** the `EVIDENCE_TASKS['closed']` copy still says "every document".
  - **Italy:** the TU IVA (D.Lgs. 10/2026) renumbers the IT legal references from 2027-01-01.
- **Worktrees kept:** `eximflow-wt/t-{278,299,301,496,497,498,500,506,510,511,512,513,514,515,516,517,518,519,521,524,525,526,527}`, `spec-{496..500,506}`, `s7-reservations`, `s7-evidence-base`, `s7-clean-stop`. The old `t-299` and `t-301` were moved to `t-299-stale` and `t-301-stale`. Branch `s7/evidence-base` is kept.

## 7f. Queue-drain stream (session s8, 2026-12-06 00:21 → ~05:00 IST)

Ran alone on both repos. It drained the whole agent-ready queue in 5 waves and 5 merge trains.

- **Backend `dev`** = `0015b5bb`, Alembic head **0535** (chain 0585 → 0587 → 0560 → 0311 → 0443 → 0359 → 0535). `dev-contract` refreshed at `0015b5bb`.
- **Merged, 22 backend tickets (issues closed):**
  - **Train 1** (#552–#556): #85 SES mailer, #320 Terminal49/DCSA verification, #321 ShipsGo (migration **0587**, re-numbered from the builder's 0415), #98 web push (0560), #237 seed modules.
  - **Trains 2–3** (#557–#565): docs #178, #184, #208, #209, #188 (re-baselined), #227, #228; #56 read-swift; #101 entity-scoped reports.
  - **Train 4** (#566–#570): #87 AWS KMS, #112 intake bank-change phrasings, #61 invitation preview (0311), #331 PAdES signing (0443), #73 retention per record type (0359).
  - **Train 5** (#572–#574): #225 capability register, #338 API translations, #332 Google Drive (0535).
- **Frontend:** #13 HTTP smoke in CI (PR #184). The first baseline came from the CI artifact of run 47576668979; merge when `check` + `smoke` pass (e2e fails on main already).
- **Queue:** no agent-ready tickets left in either repo. New, not agent-ready: #571 (timer reminders in the recipient's language), #575 (margin approval 409 in the smoke).
- **Orchestrator decisions (on the issues; the owner may revisit):**
  - #56: Owns widened by the `swift_text.v1` registry line and two `app/main.py` upload/body-limit lines.
  - #188: re-baseline BUILD_PLAN to measured dev numbers; rows not decidable quickly are `unverified`.
  - #73: option 1, the one assertion at `test_workspace_delete.py:218` became pack-accurate (8 years from FY close); 0359 adds `retention_basis` and `retention_start_assumed`; coverage EXPECTED rows raised for US/EU/CA/JP.
  - #332: option A, a non-message `save_to_drive` action with recipient class `own_storage`, always-confirm by default; Google Drive only (OneDrive and Dropbox left unverified in the register).
  - #112: the bare Indonesian "mohon transfer ke rekening" is not held on its own (it is on ordinary invoices); change-cue phrasings are.
  - #321: outside-Owns enum, production check and provider CHECK migration accepted (needed for AC1).
- **Follow-ups noted, not ticketed:** #56 LC eval cases not wired into the extraction runner; #237 role-keyed users and UTC `today`; #338 500 responses stay English; #87 check against a real KMS key; #13 margin-approval 409 (#575).
- **Cost:** 65 Sonnet agents ≈ 64M and 34 Opus agents ≈ 179M cumulative tokens (`agent_usage.py`; Opus = reviews + `model:opus` tickets).

## 7g. Follow-ups stream (session s9, 2026-12-06 08:59 → ~13:40 IST)

Specced and merged the s8 leftovers. Two waves (Sonnet + Haiku, ~0.65M subagent tokens), one backend train.
- **Backend `dev`** = `b773fdfc`, Alembic head still **0535** (no migrations).
  - **#575** (PR #577): the smoke's 409 was `margin_not_below_floor`; the demo seed now sets a 10% margin floor after `DemoFlows.run()`. Already-seeded environments (showcase VPS) need a reseed.
  - **#571** (PR #578): the five timer handlers render per recipient inside `copy_language`. Visible Spanish today is only the email footer: `expiry_reminder` and the helper groups have no es/fr/ar catalog (follow-up, not ticketed).
- **Frontend:** #185 (PR #186) freezes `Date` at midday in the purser hooks test. #187 (PR #188) drops the two margin-approval 409 entries from `docs/build/smoke-baseline.json`; merge when `check` + `smoke` pass.
- **Queue:** no agent-ready tickets in either repo.
- **Follow-ups noted:** translations for `expiry_reminder`/`EXPIRY_WHEN`/`SCRIPS`/`BANK_GUARANTEES`/`BANK_FACILITIES`/`JOB_WORK`; #575's AC3 ETag-header assertion needs `DemoClient` to expose headers.


## 7h. V1 picks and follow-ups (session s10, 2026-12-07 15:15 → ~19:45 IST)

Ran alone on both repos. Opened the s9 follow-ups, specced six V1 tickets (one Opus spec agent each), built them in two waves and merged three backend trains plus one frontend PR.
- **Backend `dev`** = `2393bf99`, Alembic head **0590** (chain 0535 → 0588 (#64) → 0592 (#30) → 0590 (#28)).
- **Merged, 15 backend tickets (issues closed):**
  - **Train 1** (#584–#587): #580 / #582 / #583 es/fr/ar catalogs for the timer reminder groups (EXPIRY_WHEN, SCRIPS, BANK_GUARANTEES, BANK_FACILITIES, JOB_WORK, CASES, expiry_reminder title; stored-record keys stay English; headers `# review: pending-native-speaker`); #581 `DemoClient.call_full` returns headers; #575's margin round trip asserts the ETag.
  - **Train 2** (#591–#595): #34 `GET/PUT /ai/settings`; #64 AG2 wave base (six AI switches, four desk automation keys, 0588, ADR 0456); #345 India customs sources (s.25(6) small-duty waiver as a to-verify parameter; courier export cap removed 1 Apr 2026); #30 demotion and report-wrong (0592, ADR 0459); #28 `POST /workspaces` (0590, ADR 0457).
  - **Train 3** (#596–#598): #588 AG2 router tasks, schemas and stub prompts; #590 daily caps and the anomaly hold; #589 the autonomy digest. It took three CI runs: #588 lacked `AI_RUN_TASK_SUMMARIES` labels (fixed on #588 and merged forward), then `tests/integration/tracking/test_exceptions_api.py` failed twice on a `created_at` tie. The order-independent test fix rides in #589's squash.
- **Frontend:** #8 typed-client re-sync 737 → 892 operations (PR #190), regenerated from dev `2393bf99` after train 3; merged when `check` and `smoke` passed (e2e fails on main already).
- **Orchestrator decisions (on the issues; the owner may revisit):**
  - #64: option (c). The four desks stay out of `SHADOW_FEATURES` (409 on shadow) until a desk-runtime shadow ticket adds desk `ShadowJob`s and a dry-run path.
  - #345: the waiver cites s.25(6) (CBIC text), not the ticket's s.25(7); no courier cap parameter (cap removed).
  - #28: daily limit answers 409 `workspace_limit`; activation and `workspace.created` are two transactions (documented in ADR 0457).
  - FE #8: the catalogue test exempts party role `agent` until #143; `check-wording` skips the generated `operations.gen.ts`; stale FEFO fixture dates fixed.
- **New tickets:** #580–#583, #588 (split from #64), #589 / #590 (split from #30), FE #189 (`submit_lc_application` missing from the frontend `NEVER_AUTOMATIC`).
- **Cross-ticket notes posted:** #80–#83, #94, #99 (ADR 0456, blocked by #588 until it merged, the evidence `min_length` and Decimal amounts notes), #108 (parent migration 0588), #138 (`submit_booking_request`), FE #10 (#28's error codes).
- **Follow-ups noted, not ticketed:** a desk-runtime shadow ticket (needed by #80–#83 AC5); #28's event-outbox gap; #345's ICES scheme codes 06/20/47/73/99 missing from the pack, port code `INMUNUB` (7 chars), the ICEGATE port list licence; #34's desk-case budget default (column 5 vs ADR 0210's USD 0.50; an owner should confirm); whether raising a demoted policy clears `demoted_at` (#30).
- **Queue:** V1 tickets unblocked by this session but needing a re-spec first: #67, #94, #99, #108 (after #64/#588), FE #10 (after #28), FE #21/#23/#24/#26/#29/#30/#31/#78/#138 (after FE #8; re-check each one's other blockers).
- **Cost (from agent completion notices; `agent_usage.py` found no transcripts for this session):** about 19 Opus runs (6 specs, 5 builds, 8 reviews) ≈ 2.9M tokens, 6 Sonnet builds ≈ 0.9M, 3 Haiku builds ≈ 0.27M. The account hit the weekly Opus limit once at ~15:28. After the account switch, every stopped agent resumed with SendMessage and lost no work. CI was the bottleneck: train 3 took ~3.5 h over three tail runs.

## 7i. Next V1 batch (session s11, 2026-12-08 13:50 → ~16:00 IST)

The owner said "go with 0.50 for the desk budget, and do whatever is good based on research". The orchestrator decided engineering choices itself and recorded them on the issues.
- **Backend `dev`** = `1f4e8037`, Alembic head **0597** (chain 0590 → 0593 → 0597). After the merges, on `dev`: 20109 hermetic tests pass, and the contract has 901 operations (`dev-contract` refreshed).
- **Merged, backend:**
  - **PR #606:** the desk-case AI budget defaults to USD 0.50, the owner's decision. Migration 0593 moves rows still on 5 that nobody saved.
  - **The train** (#607–#610):
    - #67: desks overview and next steps.
    - #108: the AG3 base (0597, ADR 0463). Tenant exports omit `approval_action_tokens.token_hash`.
    - #99: `POST /reports/ask`.
    - #94: Draft with AI (quotation, party and contact). `narrow_choices` now narrows `list[Annotated[str]]` and keeps list limits.
- **Merged, frontend:**
  - #138 (PR #191): contract snapshot and `api:check`.
  - #21 (#192): reports on the real API.
  - #30 (#193): master lists.
  - #31 (#194): support and access requests.
  - #24 (#195): sign-in policy.
  - #29 (#196): onboarding.
  - #26 (#197): consistency view.
  - #23 (#198): Tally.
  - Contract sync to 901 operations (#199).
- **What the reviews caught** (blind Opus; all fixed before merge):
  - #94: the person's filled currency, customer and tax country were overridden by model offers in the resolvers.
  - FE #21: `q`/`rate_source` sent to reports that don't define them, which got a 422.
  - FE #29: typed lanes said "saved" but nothing stored them. The screen now says they are a guide; storage is E06.
  - FE #26: `role: lc` rows, and decided findings in the mock.
  - FE #23: the tile counted "needs a look" as "failed".
- **Orchestrator decisions (on the issues):**
  - #94: option A for `narrow_choices`.
  - FE #26: the mock follows the backend column order. Archived templates move to backend #611.
  - New English keys in frontend PRs get their ar/es/fr translations in the same PR (separate commit): `check:catalogues` requires it.
  - FE smoke baseline: `/reports/[key]` saved views 422 is a known failure until backend #603.
- **New tickets:**
  - #600 (Purser `run_report`) and #601 (report-question evals), both split from #99.
  - #602 (desk cases not limited to the member's entities).
  - #603 (saved report views contract).
  - #604 (Draft with AI message kind and vision) and #605 (`form_drafts` evals), both split from #94.
  - #611 (`include_archived` on document templates).
- **Notes posted:** #124/#125/#127/#130/#131 (AG3 ADR is 0463, not 0267); FE #11 (the access button now lives in #31).
- **Not ticketed yet:**
  - FE follow-up for Sync now (after backend #29).
  - FE follow-up for archived templates (after #611).
  - FE follow-up for master-list `in_use` (after backend #47).
  - Cleanup of obsolete `settings.security` keys.
  - 429 missing from the support/access OpenAPI.
  - Desk-runtime shadow ticket.
- **Owner questions:** a signed Tally bridge installer needs paid code signing; until then the screen has no download link.
- **Queue:** FE #10 (Clerk sign-in; risk:high, held), FE #78, FE #138's doc lines (done here), FE #47 (desks UI: map key/title/deadline), FE report-ask and draft screens now that their routes are in the contract; backend #600–#605 and #611 need specs.

## 7j. Frontend V1 batch and backend specs (session s12, 2026-12-08 16:33 → 17:55 IST)

Ran alone on both repos. Six frontend tickets specced (one fresh Opus agent each), built by `model:` label, blind Opus review on each non-mechanical one, fix round via SendMessage, e2e run by the orchestrator one at a time (`--workers=1`, `E2E_PORT=3110`), merged one by one after `check` + `smoke`. Backend #612 (s11 notes) auto-merged after CI.
- **Backend `dev`** = `7551127b` (s11 notes only; no code merged this session). Alembic head still **0597**, 901 operations.
- **Merged, frontend:**
  - FE #189 (PR #201): `submit_lc_application` in `NEVER_AUTOMATIC`; Haiku build, orchestrator-checked, no review (mechanical).
  - FE #55 (#203): Reports "Ask in words" on `POST /reports/ask`. Highlights split to FE #202 (after backend #107).
  - FE #78 (#204): cost-sheet incentives from the pack's dated rates; unverified rates count only after a confirm sent with the save.
  - FE #47 (#206): desks overview, mode switch, Next steps on shipment/invoice/enquiry. `key/title/deadline` → `code`/`id` (`<desk>:<key>`)/`due_at`.
  - FE #10 (#210): Clerk sign-up, sign-in, invitations, reset (Opus build, risk:high).
  - FE #54 (#211): Draft with AI on quotation, party, contact (composer deferred to FE #209).
- **Frontend `dev`** = `76abd50` after #211. Every PR test-merged `origin/dev` locally before merging; none needed a pushed merge.
- **Owner decisions (FE #10, 2026-12-08):** sign-up methods email+password + Google; public sign-up; password reset inside our `/reset` page. No Clerk keys needed for the PR; the live check stays with backend #43 (`pk_test_`/`sk_test_` + `@clerk/testing`, which only the owner adds). Clerk dashboard settings to apply when keys exist are in PR #210's body.
- **What the reviews caught (all fixed before merge):**
  - FE #10: `safeNext` open redirect (`/\evil.com`), now auto-followed by the new continuation effect; a retry after a failed org activation created a second workspace; signed-in people on dead/other-account invite links were sent home silently (orchestrator: AC4 wins over the spec's Decision 6).
  - FE #54: tracked drafts survived a quotation switch and were reported against the new body; drafts open/in flight at unmount never got an outcome.
  - FE #78: "you confirmed this rate" shown while the next save would drop the confirm.
  - FE #47: two tests that couldn't fail (`[data-ai-mark]` never rendered; rollback indistinguishable from refetch).
- **Orchestrator decisions (on the issues):** FE #189 pins `NEVER_AUTOMATIC` against a test-local list (exposing it in OpenAPI is a nice-to-have); FE #55 scoped to Ask only; FE #54 scoped to the three merged kinds; FE #10 AC4 over Decision 6.
- **Backend specs (agent-ready, one Opus spec agent each via a workflow, ~1.0M tokens):**
  - #600 `run_report` Purser tool (sonnet, M, no migration).
  - #601 report-question evals (sonnet, M). #605 `form_drafts` evals (sonnet, M). Both edit `evals/nightly.py` SUITES and `tests/evals/test_nightly.py` lines 102/130: stack #605 after #601 and keep both names (form_drafts sorts first).
  - #602 desk cases limited to the member's entities (**opus, risk:high, migration**: `desk_cases.entity_id` + backfill + trigger).
  - #603 saved views contract (sonnet, M, **migration**: `saved_views.sort/columns/display`; `groups_only` on `GET /reports/{key}`).
  - #604 Draft with AI message kind + vision (opus, M, no migration). Production `OCR_PROVIDER=none` sends every scan to vision (≤ USD 1.00/draft) — revisit before launch.
  - #611 `include_archived` on document templates (sonnet, S).
- **New tickets:** backend #613 (Purser tools ignore entity limits; risk:high). Frontend #202 (report highlights, after #107), #205 (Approvals J/K e2e fails on dev: All shows 18, expects 17), #207 (saved views after #603), #208 (archived templates after #611), #209 (composer drafts after #604).
- **Notes posted:** FE #22 (desk-case scope already done by FE #46; re-scope), backend #107, #152 (`run_report` → MCP read scope), #96/#97 (prompt versions, eval samples, FE ticket per kind), #264/#281 (apply view sort/columns), #600/#603/#604/#611 (their FE follow-ups).
- **Not ticketed:** expose `NEVER_AUTOMATIC` in OpenAPI; FE `PURSER_TOOLS` needs `run_report` after #600 (fold into the next contract sync); stored cost-sheet incentives are untyped in the contract; the incentive preview never returns `fx_missing`; desks need a `shadow_supported` flag; `form_drafts` switch shows under "Other" on Settings › AI; API_PLAN.md line 424 is a stale duplicate drafts row.
- **Queue:** build the backend specs: a migration train #602 → #603 (reserve ids above 0597), singles #600, #611, #604, then #601 → #605 stacked. Then FE #205, the follow-ups as their blockers land, and backend #613 (spec first).

## 7l. Security, entity scope and V1 trains (session s14, 2026-12-09 13:00 → ~19:00 IST)

Ran beside s13 (which owned #615/#625/#628 and FE #207/#218). One fresh Opus spec agent per ticket, build by `model:` label, blind Opus review on every ticket, fix round via SendMessage, then merge. Backend merged as two migration trains plus singles; frontend one by one after `check` + `smoke` + e2e and a local test-merge of `origin/dev`.
- **Backend `dev`** = `0cd2d567` (#704). Alembic head **0615** (chain 0603 → 0610 → 0614 → 0612 → 0613 → 0615). s14 used 0610–0616; the owner's planning session reserved **0700–0779** (migrations) and ADRs 0700–0749 for its spec sprint: stay below 0700.
- **Merged, backend:**
  - Train 1 (tail PR #638 green): #617 (PR #634, API keys carry the member's entity limits; `entity_forbidden` request-log outcome, mig 0610), #350 (#636, import LC presentations, mig 0614), #618 part 1 (#637, entity scope on documents, threads, messages, sent messages, freight quotes via the ADR 0130 listener + link registry), #138 (#638, AG4 wave base + URL guard that pins checked addresses, mig 0612).
  - #346 (#633, IN GST invoicing: dated IRN phases from six CBIC notifications).
  - Train 2 (tail PR #667 green): #339 (#665, pack-driven government data files, mig 0613), #340 (#666, IRP response read-back only), #168 (#667, platform operators, /ops/v1, platform workspace, mig 0615).
  - #704 (test-only: the access-migration round trip reloads reference data; it emptied `ports.time_zone` for later tests in its shard).
- **Also merged, backend:** #347 (PR #642, IN banking/incentives: RoDTEP 50% cut dated 23.02–22.03.2026, rates from 2026-04-01 unverified until a customs broker reads Notif 74/2025-26, AD code ≤ 7 alphanumeric per DGFT eBRC spec v1.3). It carried the shared-DB downgrade test fix (`tests/integration/downgrade_helpers.py`; PR #718 closed as superseded): tests that downgrade the shared DB stalled on migrations that refuse to downgrade (0610/0612/0614, 0460/0491/0498) and left later tests without `tenants.is_platform`.
- **Merged, frontend** (`dev` = `0cfe5f6` after s13/planning merges): FE #213 (PR #220: 6 stale tests, 4 regressions, and the combobox no longer opens on focus — the real cause of the keyboard Escape failures), FE #215 (#219), FE #166 (#223), FE #165 (#222: reads need `integrations:manage`, the spec's `tenant:read` was wrong), FE #221 (#225, toasts lift above drawer action bars). **Dev e2e has no known failures now** (the FE #213 set is gone).
- **Orchestrator decisions (recorded on the issues):** #617 fix with mig 0610 (refused requests not logged `allowed`); #618 split (#631 approvals part 2, mig 0611, now agent-ready; #632 quote approval handler); #618 leak fix (sent messages in the party log) in the same PR; #138 URL-guard hardening in the PR, `idna` declared; #339 parser catch-all, lines reconciliation, formula neutralising; #340 re-scoped (IRP schema needs a per-line GST rate → upload file moved to #640) and rows matched on seller GSTIN/type/date; #347 RoDTEP cut dated from the official texts, April-2026 rows unverified; #168 staff org refused on /api/v1, writes need the operator role.
- **New tickets:** BE #631 (agent-ready), #632, #635, #639 (export e-way bill), #640 (per-line tax rate + IRP upload file), #641 (e-BRC fields); FE #221 (done), #224 (toasts hidden behind modal `<dialog>`).
- **Notes posted:** #520, #347, #340, #156, #157, #179, #169, #171, FE #163 (`accept_lc_discrepancies` in NEVER_AUTOMATIC).
- **Not ticketed:** FE label for the new API-key request-log outcome `entity_forbidden` (fold into the next contract sync); backend still tags API-key ops `x-screens: SET-18` (should be SET-19); UAE/EU gov-file kinds (IT SDI, PL KSeF) on #339's mechanism.
- **Owner questions:** none raised. #63 (paid real-model eval run) was not started — it needs the owner's go-ahead and budget.
- **Tooling:** `scripts/agents/session-gate.sh` (per-session cap on gated Docker runs). The planning session is moving agent gates to GitHub runners (`scripts/agents/cloud-gate.sh`, FE #241).
- **Cost:** ≈ 7–8M subagent tokens (8 spec agents, 15 builders incl. fix rounds, 14 blind reviews); `agent_usage.py` found no rows for this session's transcript path.
- **Queue:** #631 (agent-ready, mig 0611 → down_revision = head); then the planning session's ~100 agent-ready V1 tickets.


## 7-s15d. CI throughput (session s15d = eximflow-73, 2026-12-10 10:55 → ~16:00 IST)

Goal from the owner: merge to `dev` ~4× faster without lowering safety. Plan and measurements: `eximflow-wt/s15a-handoff/CI_SPEEDUP_PLAN.md`.

- **Merged:**
  - **#797 (PR #801, e7db191c).** PRs no longer commit generated text: the API_PLAN totals are printed with `scripts/api_coverage.py --totals` (also in the dev job summary), and `docs/reference/VERIFY.md` is git-ignored and uploaded as the `verify-report` artifact. New required step "One Alembic head" (`scripts/ci/alembic_heads.py --check`, `make heads-check` / `make heads-fix`) and the bot `.github/workflows/alembic-heads.yml`, which re-chains open PRs after a dev push that adds a migration. Registry-append-aware test selection (see §3i).
  - **#798 (PR #811, 4bca9b88).** Template DB `eximflow_tmpl` (one migration per container; the worker DB `eximflow_worker` and every `private_stack` DB are clones), tests-only Postgres settings on tmpfs, 8 shards, durations refreshed.
- **Measured (full run, wall time):** before 20.8 min (6 shards, shard jobs 12.5–19.7 min); after 16.4 min (8 shards, shard jobs 10–15.5 min). 10 shards gave 14.4 min but takes 16 of the ~20 concurrent jobs.
- **PR runs:** in a replay of 40 dev merges, full runs went from 27 to 25 with the (fail-closed) registry rule. The PR-side gain needs **#799** (split `copy.py`/`deps.py`/`router.py`/`models/__init__.py`). #799 is agent-ready but **held for a quiet window** agreed by every session.
- **Biggest real gain:** PRs no longer go CONFLICTING on generated files. GitHub silently runs no CI on a conflicting PR; check `gh pr view <n> --json mergeable` when a push shows no run.
- **Owner steps pending** (`eximflow-wt/s15d-handoff/OWNER_CHECKLIST.md`): free GitHub org, transfer both repos, Claude GitHub App on the org, ruleset on `dev` with the merge queue (squash; batches 1–5; backend requires `check`, **frontend requires `ci`**), optional `CI_BOT_TOKEN` for the heads bot. Both CI workflows already have `merge_group:`. After the move: replace `kushalninjatech/...` in scripts and docs, and change §2 step 7 from "merge when green" to "enqueue" (`gh pr merge <n> --squash` enqueues once the queue is required).
- **Session rules used:** when the owner pauses CI for a priority run, every session holds pushes and merges and cancels its own runs. A session must not cancel another session's runs if that session's permissions refused it. Shard measurements compare the shards' own step times, which queueing barely changes.
- **Next options (owner decisions):** 10–12 shards after the org move; larger or paid runners; a ticket to speed up the slowest test files (the acceptance journey alone takes 766–1,154 s).

## 7m. Credits, ops console, desks and seeds (session s15c = eximflow-96, 2026-12-10 ~08:00 → ~21:00 IST)

Ran in parallel with s15a (`eximflow-88`: packs and core, its own trains S1–S3) and s15d (`eximflow-73`: CI throughput). Handoff notes: `eximflow-wt/s15c-handoff/STATE.md`. Lessons: LESSONS.md "Credits, ops console, desks and seeds".

- **Merged (all issues closed):**
  - Train 2: #714 #96 #645 #520 #80 #81 (PRs #733–#738).
  - Train 3: #710 #711 #708 #679 #132 (#760–#764).
  - Train 4: #133 #153 #656 #657 #226 #263 #267 #269 #271 #272 #242 (#769–#780).
  - Train 5: #707 #730 #63 #766 (#789–#791). Also #785 (test clock freeze).
  - Train 6: #741 credit policy (0791), #713 sign-up approval, #747, #715 holds (#804–#807).
  - Train 7: #795, #709 pause at zero credits (owner option A), #717 usage limits (0794), #796 atomic sign-up audit (#813–#816).
  - Train 8: #82 Collections desk, #83 Sales desk, #712 operator emails, #277 seed coverage (#842–#845).
  - Train 9: #809 seat limit on every join path, #716 platform AI override (0708) (#854–#855). Dev head after: 1402bd3c, Alembic head 0708.
- **Owner decisions recorded:** #709 = A (pause at zero, rescoped on #741's policy). #741 = runaway cap off when grant and cycle credits are both 0.
- **Open / next:**
  - #849 (owner): should "all AI off" also hold automatic actions? Recommendation A.
  - #820 (demo seed gaps found by #277): built, reviewed (changes requested, then approved) and open as PR #856; merge when its CI is green.
  - #750–#758, #767, #768, #786, #792 (eval and desk follow-ups) are claimed by s15c and not yet dispatched.
  - #187 and #224 (paid billing) are V1.2; not dispatched.
- **Process notes that worked:**
  - Every ticket got a blind Opus review, and most reviews found a real defect (see LESSONS "Reviews keep paying").
  - One cloud gate per train tail, plus the Mac hermetic suite (`--ignore=tests/integration`), then the tail's `ci:full`. `train_go.sh` merges each step. Afterwards, compare dev's train files with the tested tail sha.
  - Migration races with s15a: whoever is green first merges and messages; the other runs `make heads-fix` (or lets the alembic-heads bot do it) and reruns its tail.
  - The org move (Eximflow) and two CI freezes were held cleanly: nothing was pushed until the owner or s15d said resume.
## 7n. Backend core and Expodite parity (session s15a, 2026-12-09 night → 12-11 00:40 IST)

Ran beside s15b (frontend), s15c (credits, admin, desks, packs, seeds; trains 2–6) and, from 12-10 late morning, s15d (CI throughput). Pipeline as §7l: Opus spec check, builder by `model:` label, blind Opus review on every ticket, fix round, cloud gate, then one PR per ticket. Migration PRs went one at a time and were re-chained onto the live head right before opening; non-migration PRs ran beside them (max 2 PRs in CI); from 12-10 afternoon, trains S1–S3 and onboarding stacked 3–8 tickets with one tail CI each. Helpers lived outside the scratchpad in `eximflow-wt/s15a-handoff/bin` (`ship.sh`, `watch_merge.sh`, `resolve_rebase.sh` keep-both, `reinsert_api_rows.py`, now `scripts/agents/reinsert_api_rows.py`).
- **Backend `dev`** = `e89a0a66`. Alembic head **0718**.
- **Merged (ticket → PR):** #651 (#726), #646 (#729), #678 (#742), #650 (#744), #702 (#743), #649 (#745, mig 0720), #216 (#748), #701 (#759, mig 0731), #311 (#749), #240 (#778), #306 (#781), #335 (#783), #329 (#787), #300 (#788, mig 0438), #644 (#794, mig 0745), #252 (#800, mig 0435), #631 (#802, mig 0611), #746 (#808), #675 (#810, mig 0748), #29 (#817), #48 (#819), train S1: #35 (#826), #322 (#827), #264 (#828, mig 0494), #688 (#829), train S2: #107 + #652 (#831; #830 closed, its commits rode in #831), #668 (#832), #669 (#833), #182 (#834, mig 0801), #179 (#835, mig 0324), #291 (#836, mig 0465), #647 (#837, mig 0732), #682 (#841), #703 (#858, mig 0733), train S3: #223 (#846), #685 (#847), #686 (#848), onboarding train: #684 (#850), #687 (#851), #689 (#852), #690 (#853), #692 (#860), #700 (#861), #674 (#859, mig 0746), #670 (#862), #681 (#863, mig 0721), #632 (#869, mig 0772), #680 (#872, mig 0718). Script fix: #825 (cloud-gate keeps the gate branch until its run completes; `UNKNOWN` exit 4). Fixes: #740 (two Alembic heads after parallel merges), #765 (KYC date bomb in `test_masters_ext_acceptance`). #643 closed (fixed by #704).
- **New tickets:** #746 (outbox post-send hooks, ADR 0750; built this session), #264 re-specced (internal action `approve_report_schedule`, owner option A; built this session). #291 waits on #746.
- **Coordination:** every merge to dev makes the other sessions' open PRs conflict (`API_PLAN.md` totals, `copy.py`, `deps.py`, `models/__init__.py`), so sessions announced train tails and held merges for each other (s15c train 6; s15d's CI change #797/#801). The owner held all CI at 13:03 for the CI speed-up (#797 → #798); s15a cancelled its runs and resumed after.
- **Flakes seen:** `tests/integration/compose/test_ai_assist.py::test_a_verbatim_quote_and_an_offered_variant_are_used` (once, green on rerun).
- **Test fixes on merge:** #681 read `self._r.sets.db` in the set service, which broke the hermetic fake (now a repository method); #632's `quotations.source_approval_id` FK made the FK sort cyclic and broke the workspace purge (now `use_alter=True`, guard test #870).
- **Earlier test fixes:** #631's test made its own logistics desk case for a shipment; since #81 the desk opens one per shipment (unique per subject), so the test reuses it.
- **Lessons:** `LESSONS.md` entries dated 2026-12-10 (s15a).
- **Left:** #870 (FK-cycle guard test, filed from #632, sonnet S); #799 (s15d's CI throughput C: split copy.py/deps.py/router.py/models `__init__`, the main cause of CONFLICTING PRs, do it first); #224 and #187 (agent-ready, opus); 11 `status:needs-spec`, 10 `status:needs-owner`; ~161 `status:blocked` need a sweep (some blockers have merged, e.g. #670 was still labelled blocked); ~15 stale `status:in-progress` labels. Owner to-do: #700 AC5 live recording needs API keys for two model families. Frontend: an owner-dashboard profit tile for #670's `/dashboards/owner/profit` is still to be filed.


## 7o. V1 backend trains J–Q (session s18 = eximflow-1c, 2026-12-11 17:30 → 12-12 ~07:00 IST)

Took over from s16 beside s17/s19 (frontend, eximflow-0e). Mac only: the cloud check stalled at `add_repo` (the Claude GitHub App is not installed on the Eximflow org), so every ticket ran locally with at most 4 agents, hermetic pytest only, and integration tests on GitHub via `scripts/agents/cloud-gate.sh`. Pipeline per ticket: Opus builder, blind Opus review (`s18-handoff/review-brief.md`, pack tickets also `pack-lessons.md`), one fix round, then a merge train (`s18-handoff/bin/push_train.sh` then `train_merge.sh`, one `ci:full` tail per train). Speed mode: scoping decisions were posted on the issue; only money, keys and legal went to the owner.
- **Backend `dev`** = `bc89d9f3`. Alembic head **0904**.
- **Merged (ticket → PR):** #979 (#982), #981 (#983); train J: #262 (#984), #189 (#985), #212 (#986), #160 (#987), #972 (#988); train K: #117 (#999), #135 (#1000), #174 (#1001), #144 (#1002), #970 (#1003), #866 (#1004), #672 (#1005); train L: #693 (#1010), #677 (#1011), #200 (#1012), #671 (#1013); train M: #1006 (#1016), #1007 (#1017), #1009 (#1018), #895 (#1019), #978 (#1020), #980 (#1021), #333 (#1022), #880 (#1023), #894 (#1024), #896 (#1025), #876 (#1026); train N: #1014 (#1033), #1015 (#1034), #942 (#1035), #881 (#1036), #694 (#1037), #662 (#1038), #639 (#1039), #883 (#1040), #884 (#1041), #281 (#1042); train O: #943 (#1046), #944 (#1047), #695 (#1048), #697 (#1049), #1030 (#1050), #1031 (#1051), #1032 (#1052), #989 (#1053), #971 (#1054), #1027 (#1055), #885 (#1056), #1029 (#1057); train P: #997 (#1059), #1044 (#1060), #1045 (#1061), #696 (#1062), #683 (#1063), #691 (#1064), #878 (#1065), #879 (#1066), #1043 (#1067); train Q: #998 (#1068, mig 0904), #1058 (#1069). Parent #499 closed (all children merged).
- **New tickets:** #1027 (#281 nit), #1028 (licensed DG list, needs owner), #1029–#1032 and #1044–#1045 (s19's FE asks), #1043 (IN import IGST recoverable, from #971), #1058 (caution line per currency, from #998). All merged except #1028.
- **Eval suites without live recordings:** #696 (classification), #683 (template from a sample) and #691 (onboarding import) merged with their grader, replay gate and an owner-run recorder; the feature switch or low-cost route stays off until a committed recording passes. Recorders require an explicit opt-in that is not the default (`--live`, or `LLM_PROVIDER_MODE=live` exported) plus a key, checked before any SDK client is built. #1008 (rank prompt v3) waits on the owner's re-record: 9151acfa has the v3 prompt and 2 cases.
- **Coordination:** after every train, s19 got the FE-relevant list and regenerated `openapi.json`; s19's asks became tickets within the hour.
- **Lessons:** `LESSONS.md` entries dated 2026-12-12 (s18).
- **Left (owner):** live recordings for #1008, #696, #683, #691 (keys for two model families); #1028 (DG list licence); install the Claude GitHub App on the Eximflow org (eximflow-backend, eximflow-frontend) so cloud sessions can push and open PRs. Follow-ups once recordings pass: flip `ai_hs_suggest_enabled` (#696, top3 ≥ 0.9), switch `template_from_sample` to the low-cost route (#683), flip the onboarding switch plus `tests/core/test_onboarding_contract.py:191` and ADR 0724 (#691).

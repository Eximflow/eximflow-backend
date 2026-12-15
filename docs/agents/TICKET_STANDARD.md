# Ticket standard: how EximFlow work is written for AI coding agents

*3 Dec 2026. Applies to `eximflow-backend` and `eximflow-frontend` (a copy lives in each repo; the backend copy is canonical). Owner: the orchestrator (lead session). Sources: Anthropic Claude Code best practices and context-engineering posts, GitHub's Copilot coding-agent guidance, Devin and Codex task guides, spec-driven development (spec-kit, Kiro); see the research notes linked at the end.*

The rule behind everything here: **the ticket is the prompt.** An agent (usually Sonnet) gets the issue text, the repo, and its brief (`docs/AGENT_BRIEF.md`). It cannot see conversations, the owner's decisions, other agents' work in flight, or anything we "just know". If a new senior engineer couldn't finish the ticket from the issue alone, the ticket isn't ready.

---

## 1. Roles

| Who | Does | Never does |
|---|---|---|
| **Owner** | Decides product scope, countries, pricing, paid services; approves promotion to `main` | — |
| **Orchestrator** (lead session, strongest model) | Writes epics and tickets; reserves migration ids and ADR numbers; owns the single-writer files (§5); dispatches agents; pushes branches; opens PRs; reviews; merges to `dev`; promotes `dev → stage → main` | Leaves a ticket ambiguous; merges without the evidence in §8 |
| **Agent** (Sonnet by default; Opus for tickets labelled `model:opus` or `risk:high`, ADR 0250 decision 10) | Implements exactly one ticket in its own worktree and branch; writes the tests; runs the ticket's verification commands; commits; writes the PR description (§7) | Merges, rebases, pushes anything but its own ticket branch, edits files outside the ticket's *Owns* list, edits or skips existing tests, widens scope |

## 2. Lifecycle and git flow

```
issue (agent-ready) ──dispatch──▶ agent works in worktree on branch t/<issue#>-<slug> from dev
      ──commit──▶ orchestrator pushes branch, opens PR → dev (body = agent's PR description)
      ──review (§8)──▶ fix rounds (same agent, one batched review) ──▶ squash-merge to dev
dev ──(batch green, smoke)──▶ PR dev → stage ──(owner OK)──▶ PR stage → main (production)
```

- One ticket = one branch = one PR. Branch name: `t/<issue-number>-<short-slug>` (e.g. `t/142-lots-list-endpoint`).
- Worktrees: backend `../eximflow-wt/t-<issue#>`, frontend `../eximflow-frontend-wt/t-<issue#>`.
- Status labels move with the work: `status:agent-ready` → `status:in-progress` → `status:pr-open` → closed by the merge (PR body has `Closes #<n>`). `status:blocked` when a dependency or question stops it.
- Nothing is deleted: branches stay after merge unless the owner asks.

## 3. Epics and tickets

**Epic** (label `type:epic`) = the spec for one outcome, written by the orchestrator: why, user-visible result, design decisions, the contracts (tables, routes, payloads, screens), the ticket list (sub-issues) and the waves. Agents read the epic but never implement it directly.

**Ticket** (label `type:task`) = one vertical slice or one module change with one verifiable outcome:

- Size `S` (≤ ~6 files, ≤ 5 ACs) or `M` (≤ ~15 files, ≤ 8 ACs). Anything bigger is split. There is no `L`.
- A backend endpoint family and the frontend screen that consumes it are **two tickets**: the backend one merges first (it creates the contract), the frontend one depends on it.
- Contract-first: when several tickets rely on a shared contract (a table, a schema, a route), a wave-0 ticket creates it and merges first.

**Waves** inside an epic: `wave:0` contracts (migration, models, schemas, route stubs) → `wave:1` parallel implementation on disjoint files → `wave:2` integration, e2e, wiring. Merge to `dev` between waves.

## 4. The ticket template (every section, in order; write "None" rather than delete)

Tickets live in Toka (see ORCHESTRATOR §0). Write the body in markdown with the sections of `.github/ISSUE_TEMPLATE/agent-task.md` (kept as the template) and create it with `toka new --title … --body-file <file>`. What each section must contain:

### 1. Outcome and why
Two to four sentences: what is true when this is done, who benefits, why it matters. Name the screen ids (`SHP-20`), Build Map row (`BM-87`) and API_PLAN section where they exist.

### 2. Context the agent cannot see
- **Decisions already made** (quote the owner decision or ADR; "do not re-decide").
- **Invariants and hazards** that apply here (tenant isolation, approvals, outbox, money, packs, manual twin, "never say agent").
- **The exact contract**: table columns with types and constraints; route, method, permission, request and response schema (field names and types), status codes and error `code`s; event names; screen fields. Paste it, don't summarise it.
- **Read first**: paths with *what to learn from each* (an exemplar slice to copy, the ADRs that govern it).

### 3. Where to work
- **Owns** (may create and edit): explicit paths or globs.
- **Append-only** (may add a clearly delimited block, never change existing lines): e.g. `app/core/permissions.py`, `app/core/constants.py`, `messages/en/<ns>.json`.
- **New feature modules** (not append-only): a new feature adds its own modules and edits none of `app/core/copy/__init__.py`, `app/api/deps/__init__.py`, `app/api/v1/router.py`, `app/models/__init__.py` (#799): strings in `app/core/copy/<feature>.py` (ending with `localize_groups(globals())`; extending an existing group from a feature module is fine: it is loaded by the package's discovery), providers in `app/api/deps/<feature>.py` (callers import from those modules), an endpoint module in `app/api/v1/endpoints/` with a module-level `router` and `ROUTER_ORDER` (found by discovery), a model module in `app/models/` (found by discovery). List them under *Owns*.
- **Read-only**: files to read and copy patterns from.
- **Do not touch**: everything else, and always the single-writer files in §5.
- **Reserved ids**: migration `revision` + `down_revision`, ADR numbers, permission names, timer kinds, event types (the orchestrator reserves them so parallel tickets never collide).

### 4. Requirements (acceptance criteria)
Numbered `AC1…ACn`, each observable and binary, each mapped to a named test.
- API / backend behaviour in EARS style: `WHEN <trigger> THE SYSTEM SHALL <response>`; `IF <error condition> THEN THE SYSTEM SHALL <4xx + code>`.
- UI in Given/When/Then, including loading, empty, error and no-permission states and the 390 px phone layout.
- Every data ticket has a **tenant-isolation AC** (tenant B can't read or change tenant A's rows: 404) and a **permission AC** (a role without the permission gets 403).
- Every write has: audit + event, `If-Match` on versioned records, `Idempotency-Key` on creates that support it.

### 5. Non-goals
What looks related but is out of scope (with the ticket number that owns it, if any). Always includes: no refactors outside *Owns*, no new dependencies unless listed, no docs or features beyond the ACs.

### 6. Step-by-step plan
Ordered steps for the parts where order or approach matters, at the "senior engineer briefing a capable mid-level engineer" altitude: which pattern to copy, which service to extend, which trap to avoid. Not variable names. Example for a backend slice: model → migration (reserved id) → repository → schemas → service → `app/api/deps/<feature>.py` → endpoint module (`router` + `ROUTER_ORDER`) → tests → regenerate generated files.

### 7. Examples
At least one concrete request/response pair (JSON) or UI walkthrough with synthetic data, and the edge cases that must behave a specific way (rounding, time zones, empty lists, archived records, other currency, AI off).

### 8. Verification (the agent runs every command and pastes the tail of each output into the PR)
Scoped commands only (never the full 17k-test suite; the orchestrator runs that). See §6 for the standard commands per repo. Name the test files and test functions that must exist.

### 9. Dependencies
- **Blocked by** `#n` (merged to `dev`), each with a **pre-flight check** command that proves it exists (e.g. `grep -rn "def get_lot_service" app/api/deps/`). If the check fails: stop, comment, label `status:blocked`.
- **Blocks** `#m`, and the contract they rely on (which must not change without the orchestrator).
- **Conflict risk**: tickets in flight touching neighbouring files.

### 10. Definition of done
Checklist mirrored by the PR template (§7).

### 11. Stop conditions
Stop and report (don't guess, don't improvise) — write the comment text in your final message; the orchestrator posts it on the issue — if: the ticket contradicts the code or an ADR; a required change is outside *Owns*; a dependency's pre-flight check fails; a test can only pass by weakening an existing test or rule; a third-party API can't be verified (then build the interface + fake + `TODO(verify)` as the brief says, and note it). For product questions the brief doesn't settle, choose the option safer for customer data and money, record it in the PR under "Decisions I made", and continue.

## 5. Single-writer and generated files

Parallel agents collide on shared files. These belong to the orchestrator; tickets never list them under *Owns*.

| Repo | File | Rule |
|---|---|---|
| backend | `pyproject.toml`, `uv.lock` | New dependency only if the ticket lists it (name and version); otherwise stop |
| backend | `alembic/versions/*` (existing), `alembic/env.py` | Create only the reserved migration file; never edit existing ones; the orchestrator re-chains at merge |
| backend | `app/core/copy/__init__.py`, `app/api/deps/__init__.py`, `app/api/v1/router.py`, `app/models/__init__.py` | Never edited by tickets (#799): the re-export lists are frozen (`tests/scripts/registry_frozen.json`), routes and models are found by discovery. A new feature adds its own modules: strings in `app/core/copy/<feature>.py` (ending with `localize_groups(globals())`; extending an existing group from a feature module is fine: it is loaded by the package's discovery), providers in `app/api/deps/<feature>.py` (callers import from those modules), an endpoint module in `app/api/v1/endpoints/` with a module-level `router` and `ROUTER_ORDER` (found by discovery), a model module in `app/models/` (found by discovery) |
| backend | `app/core/permissions.py`, `app/core/constants.py` | Append-only blocks marked `# --- #<issue> <title>`; the orchestrator resolves adjacent-append conflicts at merge |
| backend | `openapi.json`, `docs/product/API_PLAN.md` | Generated: run `make openapi api-coverage` at the end (API_PLAN.md: row statuses only, no totals block; #797); on conflict the orchestrator regenerates on `dev` |
| backend | `docs/reference/VERIFY.md` | Not committed (git-ignored, #797): `make verify-report` writes it locally; the latest copy is the `verify-report` artifact of the latest `ci` run on `dev`. `make verify-report-check` checks the register |
| backend | `Makefile`, `.github/*`, `tests/conftest.py`, `tests/integration/conftest.py`, `CLAUDE.md`, `docs/AGENT_BRIEF.md`, `docs/product/*` (except where a docs ticket owns it) | Orchestrator only |
| frontend | `package.json`, `pnpm-lock.yaml`, `next.config.ts`, `eslint.config.mjs`, `playwright.config.ts`, `vitest.config.mts`, `.github/*`, `CLAUDE.md`, `AGENTS.md` | Orchestrator only |
| frontend | `lib/api/schema.d.ts`, `lib/api/operations.gen.ts` | Generated from the backend's `openapi.json` on `dev` (`pnpm api:types`); a ticket regenerates only when it says so |
| frontend | `components/shell/*` (sidebar, nav), `components/ui/*`, `components/patterns/*`, `app/globals.css` | Shared design system: only tickets that own them |
| frontend | `messages/<locale>/*.json` | English: append keys in the ticket's namespace only. Other locales: translation tickets only |

## 6. Standard verification commands

Backend (inside the ticket's worktree; Docker running; tests use testcontainers, so parallel agents don't share a database):
```
make lint                      # ruff check + format check over app, tests, scripts, alembic, evals, loadtests (the gate's exact scope)
uv run mypy                    # strict, whole package
uv run lint-imports            # layer boundaries
EXIMFLOW_REQUIRE_DOCKER=1 DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib timeout 1800 \
  uv run pytest -q -p no:cacheprovider <the ticket's test paths> tests/integration/test_rls_all_tables.py tests/integration/test_migrations.py
make openapi api-coverage && make api-coverage-check verify-report-check heads-check   # commit no totals, no VERIFY.md (#797)
uv run pytest -q -p no:cacheprovider tests/scripts   # plan/verify/coverage checks: every ticket (a new route needs its API_PLAN row)
```
Agents run the gate on GitHub's runners, not the Mac: commit, then `scripts/agents/cloud-gate.sh <pytest args>` (it runs every command above plus the ticket's tests, on 4 pytest-xdist workers; #664, #719). Tests must stay xdist-safe: no random values in parametrised test ids (a UUID is shown as `<uuid>`; random bytes are not), no reliance on row order without `ORDER BY`, and never downgrade the shared test database (use the `private_stack` fixture; tests/integration/conftest.py). The PR's CI runs the tests `scripts/ci/select_tests.py` picks for the diff; add the `ci:full` label for the full suite. Local Docker runs are a fallback only, through `scripts/agents/docker-gate.sh` (at most 3 at once).

Migrations: keep the ticket's reserved `revision`, but set `down_revision` to the head on your branch at the time you start (`uv run alembic heads`), not the head the ticket was written against. If another merge to `dev` splits the head, `make heads-fix` (or the `alembic-heads` bot on the open PR, #797) re-chains your first new migration onto `dev`'s head; CI's `static` job fails while there are two heads.
Frontend:
```
pnpm typecheck && pnpm lint && pnpm check:wording
pnpm vitest run <the ticket's test paths>
```
Frontend gate on GitHub's runners: `scripts/agents/cloud-gate.sh "<vitest paths>" "<e2e spec(s)>"` (typecheck, lint, wording, strings, catalogues, api:check, vitest, then the named Playwright specs in mock mode). Never run Playwright locally (one run at a time on this machine).

## 7. Pull request description (filled by the agent; `.github/pull_request_template.md`)

`Closes #<n>` · what changed (5 lines max) · AC → test mapping table · pasted command outputs (tail) · files changed outside *Owns* (should be none, else why) · migrations and reserved ids used · decisions I made · items still to verify · noticed but not done.

## 8. Review checklist (orchestrator, before merging to `dev`)

1. **Scope**: `git diff --stat dev...` touches only *Owns* (new feature modules included) + append-only blocks; no drive-by refactors, docs or dependencies.
2. **Test integrity**: no existing test modified, deleted, skipped or xfailed; new tests assert behaviour (not mocks of themselves, not values copied from the implementation). Spot check: revert the production change and confirm the new tests fail.
3. **AC coverage**: each AC has its test; tenant-isolation, permission and error-path tests exist.
4. **Evidence**: rerun the ticket's commands; don't trust pasted output alone.
5. **Contract**: routes and fields match the ticket exactly; generated files regenerate cleanly; the frontend typechecks against the regenerated client; no invented endpoints, fields or library APIs (grep each new symbol).
6. **Multi-tenant safety**: RLS on new tables, no raw SQL bypassing the session, migration reversible, single Alembic head after re-chaining.
7. **UI**: loading/empty/error/no-access states, phone layout, accessibility, wording rules; run the screen in the app.
8. **Fake-completion tells**: `TODO`/`pass`/`NotImplementedError`, broad `except`, commented-out code, suspiciously small diff, claims without output.
9. **Merge hygiene**: rebased on latest `dev`, scoped checks green after rebase.
10. One batched review per round; if the same defect shows up in several PRs, fix this standard or the brief, not just the PR.

A fresh-context reviewer (a separate Opus session that never saw the author's reasoning) reviews **every ticket built by Sonnet**, and every `M` or `risk:high` ticket whatever the model (ADR 0250 decision 10). Docs-only tickets may be reviewed by the orchestrator with mechanical checks (paths exist, fields covered, verify-report test).

## 9. Labels

| Group | Labels |
|---|---|
| type | `type:epic`, `type:task`, `type:bug`, `type:chore` |
| status | `status:agent-ready`, `status:in-progress`, `status:pr-open`, `status:blocked`, `status:needs-owner` |
| area | `area:backend`, `area:frontend`, `area:packs`, `area:ai`, `area:docs`, `area:ops` |
| size | `size:S`, `size:M` |
| wave | `wave:0`, `wave:1`, `wave:2` |
| model | Exactly one per issue. `model:sonnet` (default); `model:opus` (`risk:high`, access control or security, a migration touching 3 or more tables, cross-cutting design, regulatory research whose legal source isn't verified yet); `model:haiku` (mechanical: translations, renames, counts, copy edits, label or data chores; also every `type:epic`, `[INDEX]` and parent tracker, since they are never built) |
| risk | `risk:high` (auth, tenancy, money movement, approvals, migrations, regulatory facts) |
| country | `country:<iso2>` for pack work |
| epic | `epic:<code>` on every ticket of an epic (e.g. `epic:E02`) |

Dispatch query: `is:open label:status:agent-ready -label:status:blocked -label:type:epic`. Epics are never dispatched.

## 10. Country-pack tickets (regulatory facts)

Facts about a country's law (deadlines, rates, document names, ID formats, filing rules) are the highest-risk content an agent writes. Every pack ticket requires:
- The agent researches current **official** sources (customs authority, tax authority, central bank, trade ministry, official gazette) and cites the URL and access date next to each datum.
- Every datum carries `verified=False` and an entry in `docs/reference/verify_register.yaml` until a qualified person signs it off; the orchestrator never flips `verified`.
- If no official source is reachable, the datum is left out (with a `TODO(verify)` and the register entry), never guessed.
- The country's acceptance scenario (13-step test with that country as home) is a separate wave-2 ticket.

## 11. Pre-flight checklist before a ticket gets `status:agent-ready`

- A new hire could do it from the issue alone.
- Every AC is binary and mapped to a test.
- Every command runs as written on today's `dev`.
- *Owns* doesn't overlap any ticket in progress.
- Blockers are merged; pre-flight checks pass.
- Size S or M; reserved ids filled in.
- Not one of the categories that need the owner (`status:needs-owner`): paid services, new production infrastructure, legal text, prices.

---
Research notes behind this standard: Anthropic, *Claude Code best practices* (code.claude.com/docs/en/best-practices); *Effective context engineering for AI agents* and *Effective harnesses for long-running agents* (anthropic.com/engineering); *Prompting Claude Sonnet 5.5* (platform.claude.com docs); GitHub, *Get the best results from Copilot coding agent* (docs.github.com); Devin, *Instructing Devin effectively*; OpenAI Codex prompting and AGENTS.md guides; GitHub spec-kit; Kiro specs.

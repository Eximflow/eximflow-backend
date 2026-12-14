# 0269 · Regulatory watch, pack change proposals and published accuracy (platform operators)

- Status: accepted
- Date: 2026-12-09
- Extends: ADR 0210 §9 (regulatory watch runs are never billable) and §10 (packs stay code; AI
  never edits a pack), ADR 0119 §3 (second factor from Clerk's `fva`), ADR 0066 (auth-failure rate
  limit), ADR 0037 (Clerk webhooks), ADR 0006 (no Postgres enums)
- Ticket: #168 (epic E05), wave 0 of regulatory watch. The plan (`docs/plans/AI-agentic.md` "AG6")
  called this ADR 0219 and the migration 0128; 0269 and 0615 were the free ids. #169, #171 and
  #172 append to it.

## Context

Regulatory watch (AG6) watches regulators' pages, proposes pack changes with citations, and has
EximFlow staff review them; accepting one produces a patch for normal code review (ADR 0210 §10).
Staff need an API tenant credentials can never reach, an audit of what staff change, and a tenant
row for platform-level AI runs so `ai_runs`, budgets and RLS work unchanged. The tables the next
tickets fill land first, shaped after the frontend's mock contract
(`eximflow-frontend/lib/api/regulatory-watch/types.ts`) so #171 needs no migration.

## Decision

1. **Operator identity.** A request is from a platform operator when (1) the Clerk session token's
   active organisation is the staff organisation (`OPS_STAFF_ORG_ID`), (2) the user is active and
   has an unrevoked `platform_operators` row (role `operator` or `reviewer`), and (3) the second
   factor was verified recently: `fva` age at most `OPS_STEP_UP_MAX_AGE_MINUTES` (default 10).
   An `amr`-only token (no age) is not recent. No new Clerk call: the token carries everything.
   TODO(verify): the `strict_mfa` window is 10 minutes (register `ENG-CLERK-STRICT-MFA-WINDOW`).
   `fva` is the age at token issue, not at the request: with Clerk's ~60 s session-token lifetime
   plus verification leeway, the effective window is about 11 minutes for a 10-minute setting.
2. **Order of refusals.** No or invalid bearer: 401. Workspace API key, unset or blank staff
   organisation, any other organisation (every tenant token), no identity, inactive user, no
   active operator row: 403 `operator_only`. Only a real operator without a recent step-up gets
   401 `step_up_required` with `max_age_minutes`, so non-operators learn nothing about step-up.
   Every refusal counts towards the per-IP auth-failure limit and is logged as
   `ops_access_refused` with the reason and organisation, never the token.
3. **`/ops/v1` placement.** Mounted at the app root (not under `/api/v1`), with the operator check
   as a router-level dependency (`app/api/ops/v1/router.py`), so every route added later is covered.
   `require_operator(*roles)` narrows a route to roles (#171's approve/reject). No JIT provisioning
   on `/ops`: operators already have a user (Clerk's `user.created`); the first is granted with
   `scripts/ops_operators.py`.
   **Writes are deny-by-default:** a router-level `ops_write_guard` lets any method but GET, HEAD
   and OPTIONS through only for role `operator`; an endpoint widens it explicitly with
   `ops_write_roles(...)` (e.g. #171's approve/reject for reviewers).
4. **OpenAPI.** `/ops/v1` routes are in `openapi.json` with the single tag `ops` and the security
   scheme `OpsSession`; `error_statuses` documents 401 and 403 for the tag. The public subset
   (`x-public`) never includes them.
5. **The staff organisation is never a workspace.** `ClerkSyncService` ignores `organization.*`
   and `organizationMembership.*` events of the staff organisation (`clerk_sync_staff_org_ignored`);
   `user.*` events still sync. As defence in depth, `AuthService.resolve` refuses any token whose
   organisation is the staff organisation with 403 `staff_org_not_a_workspace`, even if a tenant
   somehow carries that id, and startup logs `staff_org_is_a_workspace` when one does.
6. **Platform system workspace.** One `tenants` row with `is_platform = true`, fixed id
   `00000000-0000-4000-a000-000000000001`, slug `eximflow-platform`, `home_cell` `platform`, no
   members and never an organisation (`ck_tenants_platform_has_no_org`; `uq_tenants_platform`
   allows one). Platform AI runs use `PlatformOpsService.platform_context()` (actor `system`) and
   the existing `ModelRouter`. The daily sign-up re-screen skips it (it is never flagged); other
   nightly fan-out jobs (retention, usage rollup, shadow comparison, learning) see it with no rows
   and none suspends or bills a workspace; billing exclusion of its runs is #169's. The downgrade
   tombstones it (`status = 'deleted'`) so tenant rows carrying its id stay valid; a re-upgrade
   revives it.
7. **Seven global tables** (no `tenant_id`, no RLS), reached only through
   `app/repositories/platform_ops.py`: `platform_operators`, `ops_audit`, `reg_sources`,
   `reg_snapshots`, `pack_change_proposals`, `pack_updates`, `published_ai_metrics`. Grants are
   the narrowest that work: SELECT, INSERT, UPDATE for the four maintained tables; SELECT, INSERT
   only for the append-only `ops_audit`, `reg_snapshots` and `pack_updates`; no DELETE on any.
   A hermetic test pins which modules may import `app.models.platform_ops`.
8. **Audit scope.** `ops_audit` records operator actions (writes), one row each in the same
   transaction as the change (`PlatformOpsService.audit`): here granting and revoking an operator
   from the command line (`actor_label` `cli`); a concurrent duplicate grant is refused by
   `uq_platform_operators_active` and answers "already an operator". Reads are not audited.
   Residual risk: `ops_audit` is protected by grants only (the app role can't update or delete
   it); the table owner (migration role) can still rewrite it, and there is no hash chain.
9. **No AI task here.** Regulatory-watch tasks (#169) follow low-cost routing (ADR 0013 Amendment
   2): `reg_relevance` on the cheapest model that passes evals, `reg_change_extract` frontier with
   a second opinion from another family. AI never edits a pack.

## Later tickets

- **#169** (regulatory watch fetch and detection): `reg_sources` routes under the ops router,
  writes `reg_snapshots` and `pack_change_proposals`, runs under `platform_context()`, and owns
  the usage-meter and billing exclusion of platform runs (ADR 0210 §9).
- **#171** (proposal review and pack updates): approve/reject with
  `require_operator(OperatorRole.REVIEWER, OperatorRole.OPERATOR)`, `pack_updates` rows, the patch
  for code review; `operator_only` for tenant tokens on its operator-only routes.
- **#172** (published accuracy): writes `published_ai_metrics` and serves the public read.

Each appends its modules to the import allow-list in `tests/api/test_ops_contract.py`.

## Consequences

- Staff access needs three things at once (organisation, allow-list row, fresh second factor);
  losing any one closes `/ops` for that person, and an unset staff organisation closes it for all.
- Operator management is CLI-only until a write route is specified.

## #169 regulatory watch: fetch, detection and AI proposals

- **Sources.** `GET/POST /ops/v1/reg-sources`, `GET/PATCH /ops/v1/reg-sources/{id}` (PATCH with
  `If-Match`); writes audited (`reg_source.created` / `reg_source.updated`). `schedule` is display
  text built from `fetch_interval_hours`. URLs pass the outbound URL guard when saved.
- **Fetching** (`app/clients/web_fetch/`): SSRF guard on every hop with pinned addresses, robots.txt
  (RFC 9309), 5 MB, 20 s, html/pdf/xml/json only. Robots refusal sets `blocked_by_terms`, other
  failures `failing`.
- **Detection without AI.** A copy whose SHA-256 differs from the last is stored (object storage,
  key by hash) as a `reg_snapshots` row with `changed = true`: the "source changed" item, listed by
  `GET /ops/v1/reg-changes`. Unchanged copies are not stored again.
- **Schedules** are timers in the platform workspace (`regwatch.check` per source,
  `regwatch.collect` per batch step); handlers enqueue worker tasks (`app/workers/regwatch.py`).
- **AI** (`regulatory_watch` switch, `AI_REGULATORY_WATCH_ENABLED`; migration 0915 widens the
  settings CHECK): `reg_relevance` then `reg_change_extract` in batch mode; the second opinion is a
  second batch of `reg_change_extract` with `exclude_family=` the first answer's family. Targets
  are datum paths built from the pack (`<PACK>.realisation.period_months`,
  `<PACK>.parameters.<key>`, `app/services/regwatch/targets.py`). Code drops a proposal whose quote
  is not verbatim in the stored page (whitespace runs count as one space), whose target does not
  resolve, or whose value equals the current one.
- **Billing.** `UsageMeter.record` records nothing for the platform workspace, so platform runs
  never use an allowance or credits.

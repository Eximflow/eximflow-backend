# Lessons log: problems we hit and how we solved them

Every orchestrator and build agent reads this before starting. **When you get stuck on something and solve it, add an entry** (newest first within its section): what happened, the fix, and the rule that prevents it. Keep entries short, concrete and reusable. Use this format:

```
### <short title> (<date>, <session or ticket>)
- **Symptom:** what you saw (error text, failing test, stuck step)
- **Cause:** why it happened
- **Fix:** what solved it (commands, files)
- **Rule:** what to do from now on
```

This file is append-only and not single-writer: any session or agent may add entries, in a docs PR or alongside a ticket's PR. Rules that build agents must follow every time also go into the matching `docs/lessons/<area>.md` (index `docs/lessons/README.md`). Policies for orchestrators also go into `ORCHESTRATOR.md` §3.

---

## Coordination between parallel orchestrator sessions

### Every merge to dev breaks the other session's open tails (2026-12-10, s15a + s15c)
- **Symptom:** s15c re-merged trains 3 and 4 (16 branches) onto dev five times in an hour; s15a's #748 and #778 went green and then could not merge (CONFLICTING), so each needed a dev merge and another full run.
- **Cause:** every PR touches the same generated or append-only files (`docs/product/API_PLAN.md` totals, `copy.py`, `deps.py`, `app/models/__init__.py`), so any merge makes every other open PR conflict, and GitHub runs no CI on a conflicting PR.
- **Fix:** the sessions agreed on merge windows: the session landing a long train asks the others to hold merges that touch `deps.py`/`API_PLAN.md` until its train lands.
- **Rule:** before merging, ask whether another session has a train tail in CI; if so, hold until it lands or agree a window. Merge watchers must report `STATE OPEN` after a merge attempt as a failure (it means the PR conflicted), not exit 0.

### Gate watchers in three sessions drained the shared REST quota (2026-12-10, s15a)
- **Symptom:** 00:22–00:44 IST every `gh` call returned 403 (rate limit); gates and merge watchers stalled, and some printed FAILED for runs that had passed.
- **Cause:** `cloud-gate.sh` ran `gh run watch --interval 20` and three orchestrator sessions each had several gates and watchers open, all on one token's 5000 calls/hour.
- **Fix:** `scripts/agents/cloud-gate.sh` now polls `gh run view` once every 90 s; merge watchers poll every 120 s.
- **Rule:** poll GitHub no faster than every 90 s per watcher. A FAILED line printed while the API answers 403 is a polling artefact: check `gh run view <id> --json conclusion` before acting on it.

### Parallel merges left dev with two Alembic heads (2026-12-10, s15a + s15c)
- **Symptom:** after #729 (s15a) and s15c's train merged, dev had two heads; fix PR #740 re-chained 0715 onto 0736.
- **Cause:** #729's CI ran on a base from before s15c's train added migrations; both were green on their own bases.
- **Fix:** #740 (one head again).
- **Rule:** before merging a PR that adds a migration, check that dev gained no migration since the PR's base (`gh api repos/<repo>/compare/<base>...dev`); if it did, merge dev, re-chain, rerun CI. Only one migration PR in CI at a time per session, and message the other sessions after every migration merge.

### Another session's build agents wrote into my docs worktree (2026-12-04, s5 + de)
- **Symptom:** eximflow-de's #220 and #199 builders, told to read LESSONS.md, appended entries to it in **my** `agents-lessons` worktree (where the file existed, before #446 merged): one local commit and one uncommitted edit.
- **Cause:** the file existed only in that worktree, and "read and add lessons" was taken as permission to write there.
- **Fix:** kept the entries, committed them locally, and shipped them in the next lessons PR.
- **Rule:** build agents put new lessons in their own worktree's `.scratch/PR.md` under "Lessons". The orchestrator moves them into LESSONS.md in a docs PR. Agents never edit files in another worktree.

### Two sessions fixed the same dev breakage: dev ended up with neither copy (2026-12-04, s5 + f4)
- **Symptom:** a train merge left the `# --- #40 AI runs API` block twice in `app/core/copy.py` (mypy: 8 `no-redef`). Session s5 opened #435 and session f4 opened #436, and each removed one copy. With both merged, mypy failed with `attr-defined` because the block was gone. #442 restored it.
- **Cause:** both sessions saw dev red at the same time and neither checked for an open fix.
- **Fix:** restore exactly one copy (#442).
- **Rule:** when dev breaks, first run `gh pr list -R kushalninjatech/eximflow-backend --state open --search "fix in:title"` and check the other sessions (`ListAgents`, then `SendMessage`). If a fix PR already exists, comment on it; don't open a second one. Keep the hotfix PR to the fix only.

### A merged train can leave an append-only block twice (2026-12-04, s5)
- **Symptom:** an identical `# --- #<issue> …` block appears twice in a shared append-only file (`copy.py`, `deps.py`, `router.py`).
- **Cause:** after a train merge, the conflict resolution kept "ours" for a hunk whose "theirs" already held the same block.
- **Rule:** after every train merge, run `uv run mypy` (catches redefinitions) and `grep -c "# --- #<issue>" <file>` for each append-only block the train touched.

---

## Country-pack tickets (E07)

### Pack tests pin the read date of sources (2026-12-05, s7, #498 #497)
- **Symptom:** two re-citation tickets hit `assert source.endswith("(read 2026-12-04)")` / `"read 2026-12-04" in s` (test_eu_einvoice.py, test_us_customs.py). Re-reading a source on a later day fails an unrelated pack test.
- **Fix:** orchestrator test-only commits: `re.search(r"read \d{4}-\d{2}-\d{2}", s)` (437a2409, 94b94252).
- **Rule:** tests assert that a source *has* a read date, never which one. Before dispatching a re-citation ticket, `grep -rn 'read 20' tests/packs` and relax exact dates in the premise commit.

### A "pre-approved premise" list goes stale when an earlier ticket in the same chain adds a pinning test (2026-12-05, s7, #515 after #514)
- **Symptom:** #515 stopped. #514 (merged into its base) had added `test_eu_evidence.py::test_ac3_variants_copy_union_evidence`, which pins PL = the union rule. #515's §9 premise list predated it.
- **Rule:** before dispatching a ticket stacked on siblings, grep the base's *new* test files for the facts the ticket changes, and add any hits to the approved premises.

### The first country cases beyond IN/DE hit four harness premises (2026-12-05, s6, #275 #276 #289 #287 #278)
- **Symptom:** all three case builders stopped. (1) `acceptance/test_cases.py` asserted `discover() == ["DE", "IN"]` (3 tests). (2) Step 10b's buyer statement closed at 20000 instead of 0 for CA and MX, but only between 00:00 UTC and local midnight.
- **Cause:** (1) an exact-set premise in the harness's own tests. (2) The journey dates payments with `TODAY = clock.now().date()` (UTC), while `GET /parties/{id}/statement` ends on `tenant_today()`. West of UTC the payments were "tomorrow".
- **Fix:** test-only PR #495: subset plus sorted order; the statement runs to `TODAY + 1 day`. Proved by running MX at 05:06 UTC, inside the failing window.
- **Later in the wave:** (3) a USD home country: steps 2b and 3 sent a USD→USD rate (`fx_same_currency`); fixed by #501 (skip the rate when the base is USD). (4) A second realisation country (ZA): steps 2b and 11 hard-code India's IRM/eBRC process and the 'Bank advice' stage, which needs a harness extension (#506), not a quick fix.
- **Rule:** time-dependent failures in shared steps are time-zone bugs until proven otherwise. Reproduce inside the window (or set the case's timezone to UTC as a probe), and fix the step, never the case. Dispatch the first new case alone, so harness premises surface once instead of once per builder.

### Integration tests pin pack premises too, and only CI runs them all (2026-12-05, #126)
- **Symptom:** train 3's tail CI failed once: `tests/integration/invoice_tax/test_invoice_tax_api.py::test_ac3_pack_without_treatments[AE-AED-AE]` used AE as "a pack with no tax treatments", and #126 (UAE VAT) adds them. The ticket's own verification paths (tests/packs, tests/integration/packs) never ran this file.
- **Fix:** `tests.packs.no_pack.pack_without_treatments()` picks the pack from the registry (like #394's `country_without_a_pack()`). It's in the train's test-only head PR (#457), merged forward through the train.
- **Rule:** before dispatching a pack ticket, grep **all** tests for the country code as a premise: `grep -rn '"<CC>"' tests | grep -v "tests/packs/test_<cc>"`. Fix every example-of-absence ("a pack without X") in the test-only PR, and replace hard-coded countries with registry pickers.

### Raising ROW_FLOOR automatically (2026-12-04, s5)
- `uv run python scripts/agents/floor_auto.py <CC> <issue>` reads `tier_of(get_pack(code)).rows` and raises `pack_baseline.ROW_FLOOR[code]`, never lowering it. Run it on each pack ticket branch as an orchestrator commit.

### EU and member-state tests pinned exact sets too (2026-12-04, #197 #211 #218)
- **Symptom:** all three EU builders, running in parallel, stopped on six exact-set assertions:
  - `test_pack_facts.py`: EU retention member states, IT retention codes, IT/FR e-invoice lists
  - `test_registrations.py`: `codes("DE")`
  - `test_country_packs_endpoints.py`: EU retention member states
  - `test_eu_customs.py`: IMPORT_DECLARATION stays generic
- **Fix:** one test-only branch, `t/packs-premise-eu`, merged into all three siblings, which checks the existing values are present. DE's own rows stay exact, because they test member-state isolation.
- **Rule:** before dispatching a pack wave, grep that pack's tests for `== {`, `== [` and `codes(` on the lists the wave will extend, and fix those premises first in one test-only branch. That's cheaper than a stop per ticket.

### Deep-pack tickets stop on tests that pin today's pack contents (2026-12-04, #113 #129 #143 #159 #183 #114 #148)
- **Symptom:** every builder stopped, correctly, because an existing test failed and the ticket forbids editing tests. Seen so far:
  1. `tests/packs/test_pack_facts.py::test_standard_packs_carry_only_verified_legal_facts_except_flagged_starts` lists packs that may only carry verified facts. A Deep ticket adds `to_verify` facts (TICKET_STANDARD §10).
  2. `tests/packs/test_coverage.py` `EXPECTED[<cc>]`: the computed depth rises.
  3. `tests/packs/test_programmes.py::test_us_drawback_types_follow_19_usc_1313` pinned the exact US parameter set.
  4. `tests/packs/test_customs_schemas.py` used AE as its example of "a pack with no declaration schema".
  5. A previous ticket's own test pinned the exact `keyed_facts()` of its pack (`test_mx.py`, `test_ae.py`).
- **Fix:**
  - 1, 3, 4 and 5: a test-only premise fix (its own PR, or its own branch at the head of the next train): remove the pack from the list, compare against a subset, move the example to `_global`.
  - 2: an orchestrator commit on the ticket's branch with the computed row.
- **Rule:**
  - Build agents: never assert the exact set of a pack's facts, keys, parameters, notes, treatments or declarations. Assert that yours are present (`>=`), because later tickets for the same pack add more.
  - If `test_coverage.py` EXPECTED or `tests/packs/pack_baseline.py` ROW_FLOOR fails only because your pack got deeper, don't stop and don't edit them. Report the new values in the PR. The orchestrator sets them.
  - Put this sentence in every pack ticket's dispatch `extra`.

### Computing the coverage row and tier rows for a pack (2026-12-04, s5)
Run in the ticket's worktree (orchestrator; these values go into `test_coverage.py` EXPECTED and `pack_baseline.py` ROW_FLOOR, and a floor only ever goes up):
```
uv run python -c "import sys; from tests.packs.test_coverage import depths; print(' '.join(depths(sys.argv[1]).values()))" AE
uv run python -c "import sys; from app.packs.registry import get_pack; from app.services.country_pack_service import tier_of; [print(r.row.value, r.depth.value) for r in tier_of(get_pack(sys.argv[1])).rows]" AE
```

### A pack can't express the law with today's core types: stop, then write a core ticket (2026-12-04, #166 → #444)
- **Symptom:** South Africa charges import VAT on (customs value + 10 %) + duties. `ImportLevy.base` can only sum the customs value and earlier levies.
- **Fix:** the builder stopped. The orchestrator wrote core ticket #444 (`base_uplift`, exempt origins, a pure `levy_base` helper) and noted on #93 and #166 how to use it.
- **Rule:** never fake the law with a pseudo-levy (it lands in landed cost) or an invented rate. Stop, comment, and add a small core ticket.

### Official sources that block automated reads (2026-12-04, #143 #148 #183 #190)
- **Symptom:** the sites below don't answer automated reads:
  - `sat.gob.mx` returns 504 and `diputados.gob.mx` times out.
  - `ecfr.gov` redirects to a block page.
  - EUR-Lex returns empty pages.
- **Fix:**
  - **Mexico:** cite the official URL **and** the Internet Archive copy that was actually read.
  - **US:** use `govinfo.gov` / `federalregister.gov` for the CFR.
  - **EU:** use `op.europa.eu` / `publications.europa.eu` for the Official Journal.
- **Rule:** `law.cornell.edu` and other mirrors are not official sources (review rejects them). If no official copy is reachable, leave the fact out with a TODO-verify note and a register entry.

---

### Re-verifying a stale regulatory row: read the regulator's own list (2026-12-05, s5, #126)
- **Symptom:** a verified fact (UAE e-invoicing) went stale; web summaries disagreed on which 2026 decision did what (66 vs 173 vs 168/2026).
- **Cause:** secondary sites mix up ministerial decisions (scope, timeline, accreditation) with the Cabinet penalties decision.
- **Fix:** list every PDF on the regulator's legislation page (for the UAE, `mof.gov.ae/en/about-us/initiatives/einvoicing/`), download each with `curl`, read it with `pdftotext -layout`, and check the official guidelines' date and version for anything newer. Quote the article and paragraph in the row.
- **Rule:** never update a verified row from secondary sources. Cite the primary PDFs in `provenance`, and once the owner decides, remove the register entry that flagged the gap together with its TODO-verify note.

## Build tickets (core modules)

### Path parameters are named after their resource (2026-12-10, s15a, #329)
- **Symptom:** `tests/api/test_ai_switch_endpoints.py::test_path_parameters_follow_resource_names` failed in CI on `/integrations/accounting/{provider}/sync-log/{item_id}/retry`.
- **Cause:** generic names (`{item_id}`, `{record_id}`, `{run_id}`, `{rule_id}`…) are banned; the ticket's local gate didn't include that test.
- **Fix:** `{accounting_sync_item_id}` (like Tally's `{tally_sync_item_id}`).
- **Rule:** name every path parameter `{<resource>_id}`; any ticket that adds a route runs `tests/api/test_ai_switch_endpoints.py` in its hermetic checks.

### A hard-coded date read outside the frozen clock went red on the day after (2026-12-10, s15a, #765)
- **Symptom:** `test_masters_ext_by_hand_with_ai_off` failed on every full run from 10 Dec: `kyc_status` was `expired`, not `expiring`.
- **Cause:** the KYC file (expires 2026-12-09) was created under `clock.frozen_at(NOW)`, but the status was read afterwards on the real clock.
- **Fix:** read it inside the same `clock.frozen_at(NOW)` (#765).
- **Rule:** in tests with fixed dates, every call whose result depends on "today" runs inside the frozen clock; review flags any literal date near `clock.now()`.

### Older tickets assume core mechanisms that don't exist: dispatch with "check premises first, stop fast" (2026-12-10, s15a, #291 #264)
- **Symptom:** #291 needed "the existing hook" that marks a record sent when the outbox delivers (none exists); #264 wanted `send_document` to flip a record when approved (appliers run only for internal actions).
- **Cause:** both specs were written before the code they lean on was checked.
- **Fix:** the builders stopped before writing code; the owner chose a core ticket first (#746, outbox post-send hooks) and a new internal action type (`approve_report_schedule`) for #264.
- **Rule:** put "verify each named mechanism exists first; stop fast and report if not" in the dispatch prompt of any ticket older than a few days.

### New document types: canonical field keys and the right tests in the gate (2026-12-10, s15a, #646 #678)
- **Symptom:** a new compose/document type failed in CI but not in the ticket's own tests.
- **Cause:** `expected_fields` used non-canonical keys (`invoice.total` instead of `invoice.amount`), and snapshot/name tables elsewhere list every type.
- **Rule:** for a new document type use canonical keys, add the `ENGLISH_SNAPSHOT` rows in `test_rtl_view.py` and the `copy.DOCUMENT_TYPES` name, and include `tests/integration/documents/test_documents_db.py` in the gate.

### A pre-flight grep for "who confirms an order" misses shared helpers that confirm by default (2026-12-05, s7, #497)
- **Symptom:** #497 (US pack declares EAR) stopped: `test_realised_fx_api.py::test_same_currency_as_the_base_has_no_fx` failed 409 `export_control_unresolved`. The spec's pre-flight said no US-workspace test confirms a sales order.
- **Cause:** `tests/integration/payments/support.py::sales_order()` confirms by default (`status="confirmed"`); the grep looked for `transitions`/`confirmed` in test files, not in shared support helpers.
- **Fix:** amendment E7: an opt-in keyword on the helper that classifies + records the catch-all decision; only that test passes it.
- **Rule:** when a pack ticket switches on a guard for a home country, grep `tests/**/support.py` and `conftest.py` helpers for default statuses that pass through the guarded transition, not only the test files.

### "Ask the owner" can come back as "research it first" (2026-12-05, s7, #497)
- **Symptom:** the owner answered the $2,500 EEI question with "research what other software does".
- **Fix:** a 3-minute research agent (regulation on govinfo, Census FTR FAQ, Federal Register, vendor docs) → the owner picked C in one more question.
- **Rule:** put a primary-source research summary and vendor practice in the owner question up front; it saves a round trip.

### A new required field on a read schema breaks schema tests that build it from a namespace (2026-12-05, s7, #500)
- **Symptom:** #500's PR CI: `tests/schemas/test_export_controls_schemas.py::test_drawdown_read_serialises_amounts_as_strings` → `ValidationError: 1 validation error for DrawdownRead` (missing `source`). The ticket's own paths passed; the test lives in tests/schemas.
- **Fix:** orchestrator test-only commit adding `source="clearance"` to the SimpleNamespace row; merged forward through the train.
- **Rule:** when a ticket adds a required field to a `*Read` schema, `grep -rn "<Read>.model_validate\|<Read>(" tests` and list the fixtures as premise fixes before dispatch.

### App seeds hit a new guard too, not only tests (2026-12-05, s6, #60)
- **Symptom:** #60's PR CI failed 17 `tests/integration/demo` tests at setup: `DemoSeedError: POST invoices: 422 invoice_tax_requirements_unmet [registration_missing LUT]`.
- **Cause:** the demo seed (`app/seed/demo.py`, ADR 0064) is product code that issues IN export invoices through the API, and it had no LUT.
- **Fix:** the seed files a synthetic LUT once, valid to the end of the current Indian financial year (computed from the seed's `today`, so it never expires under the tests), before its invoices.
- **Rule:** when a ticket adds a guard on a write path, grep `app/seed/` for that write too (`grep -rn '"invoices"' app/seed`). Seeds are app code: fix them on the ticket's branch with an orchestrator commit and say so in the PR.

### A guard ticket also breaks the tests of tickets merged just before it (2026-12-05, s6, #60 after #66/#69)
- **Symptom:** after the first LUT premise fix, #60's re-check still failed: #66's new `test_tax_legends.py` and the `reports/support.py` helper issued IN invoices with no LUT. #66's test also expected `source: "pack"` for an issued invoice, which became `"snapshot"` once #60 writes snapshots.
- **Cause:** the premise fix was computed against dev before train T1 merged. Train T1 added new tests with the old premise.
- **Fix:** made the premise helper (`live_lut`) idempotent (it skips when a LUT is on file), called it from every helper that issues invoices, and fixed the snapshot premise in an orchestrator commit on #60's branch. Then let the PR's full CI find the rest.
- **Rule:** recompute a guard ticket's premise failures after every merge that lands before it. Make premise helpers idempotent so they can be called from any issuing helper without clashing with tests that file their own.

### A new refusal on the default path breaks hundreds of tests (2026-12-05, s6, #60)
- **Symptom:** #60 stopped. 205 tests in 26 files failed with `registration_missing LUT`: integration workspaces default to IN, buyers default to DE, `POST /invoices` defaults to issued, so the default treatment is EXPORT_LUT, and no fixture had a LUT.
- **Fix:** one test-only premise branch that gives integration IN workspaces a live LUT (with an opt-out), proved on dev alone and merged with the ticket's branch. The ticket's branch merges it.
- **Rule:** when a ticket adds a refusal on the default happy path (default country, default treatment), grep the shared fixtures for that default and plan the premise PR before dispatch. Expect it to be large.

### A guard can't require an id that the guarded action itself creates (2026-12-05, s6, #60)
- **Symptom:** #60's AC4 refused finalise when an in-scope entity had no e-invoice reference. Research found every scheme (IRN, CFDI UUID, SdI id, KSeF number, PINT AE UUID) builds its id from the invoice number or issues it together with that number, and `finalize` is what assigns the number (`next_ref`).
- **Fix:** amended AC4 before the review: finalise records `e_invoice.required` in the snapshot, and refusing to send or share without the reference becomes a follow-up ticket.
- **Rule:** before dispatching a guard ticket, check where each required input comes from. If the guarded action produces it, move the guard to the next step (send, share, file).

### Exact-set inventory tests stop core tickets too (2026-12-05, de: #295 #308 #316 #324)
- **Symptom:** builders stopped, or the train tail failed, on tests that pin a whole registry: the report catalogue (`test_seven_p0_reports_and_their_screens`), every report having rows in a P0-only fixture, the timer kinds (`test_default_registry_handles_cutoff_reminders`), the `ViewPage` enum (`test_view_pages_widened.py`), import kinds per role (`test_kinds_per_role`), and the per-type English snapshot (`test_rtl_view.py`).
- **Fix:**
  - If the test can be a lower bound on dev today, open a test-only PR (#456, #464, #478).
  - If the new member doesn't exist on dev yet (`ImportKind.LEADS`, the `LABELS` snapshot hash), make an orchestrator commit on the ticket's branch and pass it as `approved`.
  - A test that states a real invariant stays exact; the ticket meets it. Example: every report has a saved-view page.
- **Rule:** the local tail run doesn't cover these (they live in other packages); only the tail's CI does. Budget one premise round per train.

### A new report needs a migration (2026-12-05, #295)
- **Symptom:** `POST /exports {"report": "lc"}` returned 409: `ck_exports_report_valid` lists the allowed report keys. The `saved_views.page` / `view_preferences.page` CHECKs list `report:<key>` pages too.
- **Fix:** one small migration per report (owner reserved 0537 for lc, 0538 for sales), following 0300: the live values plus the new one, and a downgrade that deletes only those rows. Also append `ViewPage.REPORT_<KEY>`.
- **Rule:** report tickets reserve a migration id up front.

### Lists must respect the member's entity scope (2026-12-04, #74 #308 reviews)
- **Symptom:** a new service listed every legal entity / case. A member limited to entity A saw B's ids and countries.
- **Rule:** any new read that lists workspace records filters by `ctx.entity_scope` (ADR 0130), like `EntityService.list`, and has a test with a scoped member. A lookup that must see across scopes (e.g. "does this thread already have a case?") uses `execution_options(entity_scope=False)` deliberately.

### A fix agent may edit the ticket's OWN new test files (2026-12-05, #284)
- **Symptom:** a fix agent refused (and was blocked) to update an assertion in the ticket's own new test file, quoting "existing tests may not be edited".
- **Rule:** that rule protects tests that exist on `origin/dev`. Files the branch added are the ticket's own. Say so in the fix prompt when the review touches them.

### Tests that read events must not rely on row order (2026-12-04, #235 → #443)
- **Symptom:** `test_supplier_rfqs_api` failed on dev about one run in three: `events[-1]` was not the event the test expected.
- **Cause:** the events query has no `ORDER BY`, so two events written in the same transaction come back in any order.
- **Fix:** #443 (test-only): select events by `type` and assert membership or count, not position.
- **Rule:** reviewers reject `events[-1]` / `events[0]` on an unordered query. Filter by type, or order by a column that really orders.

### A "must agree" guard over N records has to be transitive (2026-12-04, #199 review)
- **Symptom:** review blocker: merge compared each source only with the target and skipped currency when either side had none. Target with no valued lines + source USD + source EUR passed, and the merged shipment held two currencies (which `_check_currency` forbids on every line add).
- **Cause:** a pairwise "target vs each" check with a "None agrees with anything" escape isn't transitive: None matches A and B, but A ≠ B.
- **Fix:** collect the non-null values across target **and** all sources, report the field when there is more than one. Read the value from the source of truth (line `value_currency`), not from a derived header column (`value_currency` on the shipment only counts lines with an amount).
- **Rule:** whenever a field may be "unset = compatible", test target-unset with two sources that differ from each other. Also compare free-text fallbacks (e.g. `consignee_text` when `consignee_id` is None), or two different typed values compare as `None == None`.

### Moving rows between parents: find every table that points at them (2026-12-04, #199 review)
- **Symptom:** split/merge guarded containers and the packing list, but `lot_allocations` (`shipment_id` + `shipment_line_id`) and `export_licence_drawdowns` also point at shipment lines. A part split left a 100 KGM allocation on a 60 KGM line; a merge left records on the cancelled shipment.
- **Fix:** 409 `line_reserved {shipment_id, line_id, line_no, kinds}` for lines with an active allocation or unreversed drawdown; shipment-level drawdowns on a merge source are a `merge_has_children` kind. Recorded in the ADR. Used existing repositories (`LotAllocationRepository.active_for_target`, `ExportLicenceDrawdownRepository.for_shipment`); no repository edits.
- **Rule:** before moving, splitting or re-parenting rows, run `grep -rn "ForeignKey(\"<table>.id\"" app/models` and decide for each hit: carry over, refuse, or document. Refusing with a clear 409 is the safe default when the related record holds a quantity. For `shipment_lines` today the hits are container contents, packing-list packages, lot allocations, licence drawdowns and quality inspections.

### A route's x-screens must equal its API_PLAN row, even when the ticket names fewer (2026-12-04, #199)
- **Symptom:** `tests/scripts/test_api_coverage.py::test_every_mapped_route_carries_the_plans_screens` failed: `POST /shipments/merge: x-screens ['SHP-17'] but the plan maps ['SHP-17', 'SHP-22']`. The ticket said `openapi_extra=screens("SHP-17")`, but split, merge and duplicate share one plan row that maps both screens.
- **Cause:** the check compares each route's `x-screens` with its whole plan row, not with the ticket.
- **Fix:** `screens("SHP-17", "SHP-22")`, as the sibling duplicate route already had. Recorded under "Decisions I made". Paths, operationIds and shapes stayed exactly as in the contract.
- **Rule:** before writing `openapi_extra=screens(...)`, run `grep -n '<path>' docs/product/API_PLAN.md` and use the row's full screen list. Run `tests/scripts` early: it catches this in seconds.

### Prove a lock-order test can fail (2026-12-04, #199)
- **Symptom:** a "never deadlocks" test (two merges crossing the same shipments, `asyncio.gather`) passed on the first run, so it wasn't clear it tested anything.
- **Fix:** made `lock_order` return request order for one run: the test failed with `DeadlockDetectedError`. Restored the file from a copy and checked `git diff` was empty.
- **Rule:** for a concurrency guarantee, cross the requests (A into B and B into A), not just overlap them, and break the guard once locally to see the test fail. Never commit the broken version.

### A new precondition on an existing flow breaks a test outside the ticket's paths (2026-12-04, #220)
- **Symptom:** #220 makes `POST /documents/generate {type: DGD}` need a complete DG declaration (409 `dg_declaration_incomplete`). `tests/integration/e2e/test_core_v1_acceptance.py` step 07 generates a DGD straight from product data and expects 201. The e2e file is not in the ticket's verification paths, so the ticket's own commands stay green.
- **Cause:** the ticket deliberately changes the flow's premise. Scoped runs only cover the ticket's own tests.
- **Fix:** the builder left the test alone, finished the ticket, and listed the test with the exact setup it now needs under "Premise fixes needed" in the PR.
- **Rule:** when a ticket adds a guard to an existing flow (a new 409/422 before an action that used to succeed), run `grep -rn '<the flow's key, e.g. "DGD">' tests` and read every hit, e2e included. Report each conflict as a premise fix; don't edit it.
- **Follow-up (review round):** the reviewer still rated it a blocker, because a note at the bottom of the PR reads as "done". Put a `> **Blocker: needs approval**` line right under `Closes #<n>`, name the failing test id and its error code, and add the e2e reproduction (`ACCEPTANCE_CASES=IN scripts/agents/docker-gate.sh uv run pytest -x tests/integration/e2e/test_core_v1_acceptance.py`). The fix round can't clear it either: the orchestrator approves a test-only premise commit.

### Pair rows from two loaders by key, never by position (2026-12-04, #220 review)
- **Symptom:** review flagged `zip(rows, master.lines, strict=True)` in a compose loader step: shipment-line rows paired with `LineSnap`s by index.
- **Cause:** it assumes no earlier loader step (and no later ticket appending to the chain) reorders, merges or filters `master.lines`. If one does, `strict=True` raises a 500, or values land on the wrong line.
- **Fix:** a dict keyed by the natural key (`{row.line_no: row.id}`, unique per shipment), then look up each snap line.
- **Rule:** when you join two lists that came from different queries or steps, join on a unique key, not on order. Also avoid `row_`/`row` style shadowing next to it.

### Audit "from" values come from the row, not from an assumption (2026-12-04, #220 review)
- **Symptom:** a finalise hook audited `status: draft -> final` even when the row was already `final` (a re-print after product data changed).
- **Rule:** capture `before = row.status` before you change it, and audit `{from: before, to: row.status}`. Add a test for the path where the "from" isn't the obvious one.

### Extending a built-in compose template without changing other documents' bytes (2026-12-04, #220, #233)
- **Symptom:** `tests/services/compose/test_rtl_view.py` pins the sha256 of every English built-in rendered on the sample data. A new block in a template changes that hash.
- **Cause:** the Jinja environment uses `trim_blocks` and `lstrip_blocks`.
- **Fix:** put new sections on their own lines between `{% if x %}` … `{% endif %}`. With the value absent, those lines vanish completely. Inline additions go in the middle of an existing line, never at its end: a block tag at the end of a line also removes that line's newline. Give the view the key always (`None` when absent), because `StrictUndefined` fails on a missing key.
- **Rule:** after changing a built-in template, run `tests/services/compose` and keep a copy of the old template as a constant in your test, to prove that output without your data is byte for byte unchanged (see `tests/services/test_si_draft_service.py`, `tests/services/test_dg_declaration_service.py`).

---

## Merge trains and stacking

### Two PRs in CI at once: the second one to merge conflicts on API_PLAN.md (2026-12-10, s15a)
- **Symptom:** after one PR merged, the other green PR became CONFLICTING (`API_PLAN.md` totals, `copy.py`) and the merge failed.
- **Fix:** take dev's `API_PLAN.md` (`git show origin/dev:docs/product/API_PLAN.md > …`), re-insert the ticket's own row by line prefix, `make openapi api-coverage verify-report`, keep both on append-only files, push, rerun CI. Taking "ours" on a merge (as opposed to a rebase) drops the *other* ticket's row instead.
- **Rule:** after any dev merge into a ticket branch, run `tests/scripts` before pushing; it catches a missing row in seconds.

### Rebasing with "take dev's API_PLAN.md" drops the ticket's own row (2026-12-10, s15a, #702)
- **Symptom:** after a rebase, `tests/scripts/test_api_coverage.py` failed: the new route had no API_PLAN row.
- **Cause:** the keep-dev resolution of the generated file threw away the ticket's hand-written row.
- **Fix:** restore the row from `git show <pre-rebase-sha>:docs/product/API_PLAN.md`, then `make api-coverage`.
- **Rule:** after every rebase, grep API_PLAN.md for the ticket's routes before pushing. `python3 scripts/agents/reinsert_api_rows.py <pre-rebase-sha>` (run in the ticket worktree) re-applies the ticket's rows from its own diff and skips rows already there; then `make api-coverage`.

### Stacked builds work; rebase --onto after the base squashes (2026-12-10, s15a, #678 on #646, #29 on #675)
- **Rule:** build a dependent ticket on its base's branch; once the base squash-merges, `git rebase --onto origin/dev <base tip the stack was built on> <branch>`, so the base's commits (now in the squash) are not replayed.

### CI runs one PR at a time: cancel every non-tail run as soon as a branch joins a train (2026-12-05, s7)
- **Symptom:** nine PR runs queued behind one dev run; nothing merged for ~40 min.
- **Cause:** a PR run is 17 jobs and the account runs ~20 jobs at once, so effectively one run executes at a time. Each push to a train branch (premise commit, dev merge) re-queued a run that the tail would cover anyway.
- **Fix:** cancelled the non-tail runs and replaced per-PR watchers with one script per train: wait for the tail green → merge the head PR → `train_go.sh` for the rest.
- **Rule:** when a branch is stacked under another, cancel its run immediately (after every push). Keep singles few; prefer making a new ticket the tail of an existing train over a new single PR.

### Keep-both resolution re-adds register entries that a sibling ticket deleted (2026-12-05, s7, #525-#527)
- **Symptom:** after stacking three siblings that each removed some of #498's register entries, `test_vn_einvoice.py::test_ac4_register_clean` (and 7 more) failed: the removed entries were back.
- **Cause:** `stack_fix.py` keeps both sides of a register conflict. Side A removed VN's entry and kept IN's; side B removed IN's and kept VN's, so the union kept both.
- **Fix:** delete the entries each sibling meant to remove, `make verify-report`, then run tests/packs. Resolve the shared test file by hand, keeping only what still holds after all siblings.
- **Rule:** when siblings *remove* register entries (restating verified rows), keep-both is wrong. Stack them in a chain from the start (each on the previous), or run tests/packs right after every stack_fix and drop the re-added ids.

### Prove a premise fix on an old-base branch with a cherry-pick, not a merge (2026-12-05, s6)
- **Symptom:** merging the premise branch (built on the new dev) into the MX case branch (built on an old base) conflicted in ten files, and the run died on conflict markers.
- **Fix:** `git merge --abort`, then `git cherry-pick -n <premise sha>` (two test files), run, then `git checkout HEAD -- <files>` to restore. The branch gets the fix later through dev.
- **Rule:** to try a small fix on a branch with a different base, cherry-pick it without committing. Don't merge branches whose bases differ by a squash.

### A test-only branch built on a squashed train tail: take dev's side (2026-12-05, s6, #275 #276 #289)
- **Symptom:** the acceptance case branches were built on #60's pre-merge branch state. After #60 and its train squash-merged, `git merge origin/dev` conflicted in ten app files the branches never touched.
- **Fix:** the branches' only own changes were new case files, so `git merge -X theirs origin/dev` (dev's side for every conflicting hunk), then `git diff --stat origin/dev HEAD` to check that only the case files differ.
- **Rule:** use `-X theirs` only when the branch's own changes are files dev doesn't have, and always check the diff against dev afterwards.

### train_go.sh assumes the worktree is eximflow-wt/t-<n> (2026-12-05, s6)
- **Symptom:** #166 was rebuilt in `t-166b` (the old `t-166` held a stale train), and `train_go.sh 166 …` would cd into the stale worktree.
- **Rule:** put a re-built ticket at the head of its train (merged by hand), or name the new worktree `t-<n>` after moving the old one aside. Never reuse a stale worktree that holds only another train's merges.

### Keep-both can leave dead code; diff dev against the CI-tested tail (2026-12-05, de)
- **Symptom:** after the train merges, dev's `compose/loader.py` had an unreachable second `return await self.dg_declaration(...)` under the real return. Keep-both resolved a hunk whose two sides were different versions of the same chain. mypy, ruff and the tests all passed.
- **Fix:** removed it on the next train branch.
- **Rule:**
  - `scripts/agents/keep_both_merge.py` keeps one side when it contains the other.
  - After merging train steps, run `git diff origin/<tail-branch> origin/dev -- <shared files>`. The only differences should be the later tickets' blocks.

### Restoring API_PLAN rows: match on the route cell, never the whole line (2026-12-05, de)
- **Symptom:** after a merge, API_PLAN.md had the totals table twice and one route row twice. Rows from the other side were re-inserted when only their generated status cell differed. Totals rows also start with `` | ` ``.
- **Rule:** the identity of a row is its first cell, and only when that cell holds a route (contains `/`). `keep_both_merge.py` restores missing rows from `MERGE_HEAD` this way. `train_finish.sh` refuses to push with duplicated route rows or a new duplicated `# --- #N` block.

### Merge helpers for core-ticket trains (2026-12-05, de)
- `scripts/agents/train_go.sh <n> <branch> <prev-branch> <pr#>`: merges the previous train branch's final state, then dev, resolves append conflicts keep-both, regenerates docs, runs lint/mypy/imports/one head/tests/scripts, pushes, cancels the CI the push starts, and squash-merges the PR. It stops at the first problem.
- `train_finish.sh <branch>` is the check-and-push half; `keep_both_merge.py` is the resolver.
- For a stack built on another train's unmerged tail: merge that tail into the branch (no rebase), re-chain the migration, and then use the same scripts.

### `train_resolve.py` can drop hand-written API_PLAN rows (2026-12-04, s4)
- **Symptom:** after a train merge, `tests/scripts/test_api_coverage` failed: #45's `GET /exceptions` row had gone from `docs/product/API_PLAN.md`.
- **Cause:** the resolver keeps one side of API_PLAN.md, and that file has rows written by hand, not just generated statuses.
- **Fix:** took the other side, re-added the ticket's own rows, then `make api-coverage verify-report`.
- **Rule:** after any merge that touches API_PLAN.md, run `tests/scripts` before pushing. A failing coverage test means a lost row, not a stale status.

### A PR that conflicts with dev gets no CI run (2026-12-04, s4, train 7)
- **Symptom:** a train's PRs waited for checks for hours. `statusCheckRollup` was empty.
- **Cause:** GitHub builds the `pull_request` merge ref only when the branch merges cleanly into the base. A conflicting PR gets no run at all.
- **Fix:** merged origin/dev into the branch (resolve, mypy, tests/scripts), pushed, and waited for the run on the new head SHA.
- **Rule:** a watcher waits for checks *on the current head SHA* with a time limit (20 × 30 s). If none appear, check `gh pr view --json mergeable` before waiting longer.

### Each squash to dev starts a full dev run; older ones are cancelled (2026-12-04, s4)
- **Symptom:** dev runs showed as "cancelled" in a long merge train.
- **Cause:** the workflow's `concurrency` cancels an in-flight dev run when a newer push arrives.
- **Rule:** only the newest dev run counts. Don't rerun cancelled ones. Don't cancel dev runs by hand either; the auto-mode classifier blocks it, and that's fine.

### "Keep both" in the register duplicates a ticket that reaches a branch twice (2026-12-05, #176)
- **Symptom:** `tests/scripts/test_verify_report.py::test_entries_are_complete` failed with `US-…: duplicate id` (10 ids). #176's branch started from #183's pre-review commit; stacking then merged #183's final branch and dev (#183 squashed), and the keep-both resolution kept #183's block twice.
- **Fix:** keep one copy per id, the one identical to dev's (the reviewed, merged version); drop the rest. Check with `grep "^  - id: " docs/reference/verify_register.yaml | sort | uniq -d`.
- **Rule:** after any keep-both register resolution, check for duplicate ids (stack_fix.py now does it). Branches built on a predecessor's pre-merge commit are where it happens.

### Parallel sibling tickets on one pack: the text merge can repeat a keyword argument (2026-12-05, #197 + #218)
- **Symptom:** after stacking #197 and #218 (both built in parallel from dev), `app/packs/eu/pack.py` had `registrations=` twice in `CountryPack(...)`: `SyntaxError: keyword argument repeated`. Git merged them cleanly because the two lines were far apart. The same stack also conflicted on the `tax_treatments`/`e_invoice`/`retention`/`customs_value` block and on two ADR 0330 sections appended at the same place.
- **Fix:** one argument combining both values (`registrations=(CBAM_DECLARANT, *REGISTRATIONS)`); for the conflicting block, take one side and re-apply the other ticket's line; keep both ADR sections; then `make verify-report`, because a pack edit after regeneration leaves VERIFY.md stale.
- **Rule:** after stacking sibling tickets for the same pack, always run `make lint` (it catches the syntax error) and `make verify-report` before tests, and grep the pack call for repeated keywords: `grep -c "^    registrations=" app/packs/<cc>/pack.py`.

### The checker fails on orchestrator-approved test edits (2026-12-04, s5)
- **Symptom:** verify agents set pass=false and list orchestrator premise fixes and coverage-row commits as scope violations. That triggers an unneeded fix round, and the fix agent has to argue it away.
- **Cause:** `verifyPrompt` in batch-wave.workflow.js never saw the ticket's `risks` text, which is where the approval was written.
- **Fix:** a per-ticket `approved` arg (e.g. "commits 702c7e80 and b5091e57: tests/packs/test_coverage.py, pack_baseline.py, test_ae.py") that the checker prompt includes.
- **Rule:** whenever a branch carries orchestrator commits, pass `approved`.

### Stacking branches of different tickets: the expected conflicts (2026-12-04, s5)
- `docs/reference/VERIFY.md`: generated. Take either side, then run `make verify-report`.
- `tests/packs/test_coverage.py` EXPECTED: adjacent rows conflict. Keep "ours", then set each conflicting country's row to the value **computed on that branch** (snippet above). Never hard-code a row for a country whose ticket isn't on that branch yet: that made two intermediate dev commits fail `test_coverage[EU]`.
- `docs/reference/verify_register.yaml`: two tickets appended blocks at the same spot. Keep both (`ours + theirs`), then check that the file still loads with `yaml.safe_load` and that each country's entry count matches its tickets.
- `scripts/agents/train_resolve.py` can't do any of these: it stops on non-prefix hunks. Use `uv run python scripts/agents/stack_fix.py <CC …>` instead: it handles all three and falls back to train_resolve for the rest.

### Build the next wave on the unmerged train tail (2026-12-04, s5)
- **Problem:** waiting for a train's CI and its sequential merges (~35 min) before building the next ticket for the same country wastes time.
- **Fix:** create the next wave's worktrees from the train tail branch (`git worktree add -b t/<n>-… <wt> origin/<tail-branch>`). Pass `base: "origin/<tail-branch>"` (or a sha) in the workflow's ticket args, so the checker and reviewer diff against the base and see only the ticket. After the train merges, the next train step merges the tail's final branch, then dev (`train_next.sh` does it).

### Re-running review on a ticket that stopped after building (2026-12-04, s5)
- **Problem:** the builder stopped on a test premise but the code is done. Re-running the workflow would rebuild it.
- **Fix:** `batch-wave.workflow.js` takes `prebuilt: "<sha>"` per ticket. It then skips the build and runs check → review → fix.
- **Rule:** in that ticket's `risks`, tell the checker and reviewer which commits are orchestrator-approved (premise fixes, coverage rows). Otherwise the checker reports them as scope violations, sets `pass=false`, and triggers a useless fix round.

---

## Tooling gotchas

### Session restarts wipe the scratchpad (2026-12-10, s15a)
- **Symptom:** after a restart the orchestrator's helper scripts and state notes were gone.
- **Rule:** keep orchestrator helpers and state outside the scratchpad (for example a `<session>-handoff/` folder under `eximflow-wt/`).

### Subagents re-send the same hand-back while their background gate runs (2026-12-10, s15a)
- **Symptom:** a builder reported "done, gate pending" several times with identical text.
- **Rule:** don't wait on the builder's word: check the gate run yourself (`gh run view <id> --json conclusion`).

### gh prints "hint:" lines that break naive check parsing (2026-12-05, s7)
- **Symptom:** a merge watcher parsing `gh pr checks` reported a green PR as failed.
- **Rule:** parse `gh pr view <n> --json statusCheckRollup` (status/conclusion per check) and require ≥17 checks, all COMPLETED.

### `/usr/bin/timeout` strips `DYLD_*` (2026-12-05, de: train tails, #317)
- **Symptom:** WeasyPrint tests skipped (or `test_labels_document` failed) inside the Docker gate even with `env DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib` in the command.
- **Cause:** `/usr/bin/timeout` is SIP-protected, so macOS drops `DYLD_*` for it and everything it starts.
- **Rule:** put no `timeout` between `env DYLD…` and `uv`: `docker-gate.sh env EXIMFLOW_REQUIRE_DOCKER=1 DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib uv run pytest …`. Check the skip count.

### A PR watcher must not treat "no checks yet" as done (2026-12-05, de)
- **Symptom:** a watcher reported the tail finished seconds after the push: the rollup was empty, so "0 pending" was true.
- **Rule:** require at least one check, or watch the run itself (`gh run view <id> --json status`).

### Never edit a bash script while a background job is running it (2026-12-04, s4)
- **Symptom:** a background `ship.sh` died with a syntax error at a line that had nothing wrong with it, right after the script was edited.
- **Cause:** bash reads a script while it runs it, so the running copy picked up bytes from the new version at a shifted offset.
- **Fix:** stopped the broken jobs, put the change in a new file (`ship2.sh`), and restarted.
- **Rule:** to change a script that jobs are using, copy it to a new name. Edit the original only when nothing is running it.

### CI image-pull flake: `ImageNotFound redis:…` (2026-12-04, s4, #249)
- **Symptom:** the tests shard failed before any test ran, with Docker `ImageNotFound` for a service image.
- **Fix:** `gh run rerun <run-id> --failed`, then merge on green.
- **Rule:** an infra failure with no test output is a rerun, not a code fix.

### Resuming a workflow needs its `args` again (2026-12-04, s4)
- **Symptom:** `Workflow(resumeFromRunId=…)` failed with `args.tickets` undefined.
- **Cause:** the resume doesn't carry the original `args` forward.
- **Fix:** recovered the args from the session transcript and passed them again with the resume.
- **Rule:** save every wave's args to a scratch JSON file before launching. A resume passes the same file's contents.

### Never `git commit -a` right after a merge that may have conflicted (2026-12-05, s5)
- **Symptom:** `git merge origin/dev && …; git commit -qam …` committed `<<<<<<<` markers into LESSONS.md and stack_fix.py. The merge had failed (a squash of the branch's own earlier PR), and `-a` staged the conflicted files as resolved.
- **Fix:** restore the files from the pre-merge commit (a superset of dev's version here) and commit on top; the bad commit was never pushed.
- **Rule:** after any merge, check `git diff --name-only --diff-filter=U` is empty before committing, and run `grep -rln '^<<<<<<<' .` before every push. For a branch whose earlier commits were squash-merged, take your side for the files that PR owned.

### zsh doesn't word-split $var (2026-12-04, s5)
- **Symptom:** `for r in $refs` passed "a b" as one argument, so git merge failed on a bad ref.
- **Rule:** in zsh, pass lists as function arguments (`run wt ref1 ref2` with `"$@"`) or use `${=refs}`.

### A scratch file named after a stdlib module breaks Python (2026-12-04, s5)
- **Symptom:** `ImportError: cannot import name 'copy' from 'copy' (/…/scratchpad/copy.py)` when running a helper from the scratchpad.
- **Rule:** never save scratch files as `copy.py`, `json.py`, `types.py` or any other stdlib name next to a script you run. Keep helper scripts in their own folder.

### macOS bash is 3.2 (2026-12-04, s5)
- **Symptom:** `declare: -A: invalid option`.
- **Rule:** no associative arrays or other bash-4 features in scripts. Use Python for anything non-trivial.

### The register check scans docs too (2026-12-04, s5)
- **Symptom:** `tests/scripts/test_verify_report.py::test_every_todo_verify_in_the_repository_has_an_entry` failed on a docs-only PR.
- **Cause:** the literal marker (TODO followed by `(verify)`) anywhere in the repo, Markdown included, must have a `verify_register.yaml` entry.
- **Rule:** in docs, write "TODO-verify note" rather than the literal marker. Always run `tests/scripts` before pushing a docs PR.

### `uv run` warns about VIRTUAL_ENV in worktrees (known, harmless)
- `warning: VIRTUAL_ENV=… does not match the project environment path .venv` appears in every worktree. Filter it with `grep -v VIRTUAL_ENV` when you parse output.

### The migration head is not the highest file number (2026-12-06, s8)
Dev had `0586` *under* `0585` (0585's down_revision is 0586). Re-chaining onto "the newest id" made two heads. Always take `uv run alembic heads` after merging dev, and re-chain the ticket's migration onto the *other* head.

### Check for conflicts after `git add`, not before (2026-12-06, s8)
`keep_both_merge.py` resolves the files but leaves them unstaged, so `git diff --diff-filter=U` still lists them. Stage first, then test for leftover conflicts and `<<<<<<<` markers. Run `ruff format` after keep-both: two appended tuple entries can leave blank lines that fail `format --check`.

### Every OpenAPI operation has exactly one tag (2026-12-06, s8)
`tests/api/test_openapi.py::test_every_operation_has_a_summary_and_one_tag` failed a train tail: #56 declared `tags=["ai", "letters-of-credit"]`. Builders and reviewers: one tag per router.

### Docs tickets: use measured numbers instead of stopping (2026-12-06, s8)
#188 stopped because its baseline figures were days old. Tell docs builders in `extra` to use the measured value and note it in PR.md; #227/#228/#225 then finished first time.

### A new CI comparison job needs its first baseline from CI (2026-12-06, s8)
FE #13's smoke started with an empty baseline, so the first run failed on 66 known gaps. Download the run's artifact (`gh run download <id> -n http-smoke`), `--init` the baseline from it, check the write entries for real bugs (#575), commit.

### `agent_usage.py` buckets days in UTC (2026-12-06, s8)
Before 05:30 IST, today's agents are under yesterday's date. Filter by the workflow's transcript ids instead of `--since <today>`.

### Poll CI with `gh run view`, never `gh pr view -q` in a loop (2026-12-06, s9)
The s9 train script polled `gh pr view <n> --json statusCheckRollup -q ...` and got empty output every time: gh now prints `gh event listen` hint lines and the query result went missing, so the script spun ~1 h without seeing the green tail. Poll `gh run list -b <branch> --json databaseId` then `gh run view <id> --json status,conclusion,attempt,jobs` (§3c). Also: GitHub API calls can stall for minutes on this network; give gh calls `timeout` and run merge steps in the background.

### A merge-train step whose `git fetch` fails still merges (2026-12-06, s9)
`train_go.sh` printed `Connection reset by peer` on its fetch, skipped merging the squashed predecessor, pushed and squash-merged #578 anyway. It was safe only because the tail already contained #575. After every train step, check `git diff origin/<tail-branch> origin/dev` is empty.

### Spec the smoke's failures from the error code first (2026-12-06, s9)
#575 looked like an If-Match/version bug. The code was 409 `margin_not_below_floor`, not 412: the demo seed had no margin floor. A stale version returns 412 here; a 409 means a business rule refused.

### A rate-limited agent resumes with SendMessage and keeps its work (2026-12-07, s10)
Five Opus agents (three builds, one review, one spec) stopped mid-run on the weekly limit (HTTP 429). After the limit cleared, `SendMessage` to each agent id with "continue from where you stopped; check git status" finished every one of them, and no edits were lost. Don't start fresh agents: they redo the reading and can collide with the half-done worktree.

### Downgrades must delete child rows before RESTRICT parents (2026-12-07, s10)
#64's 0588 downgrade deleted `autonomy_policies` rows before `approvals`. `approvals.autonomy_policy_id` is `ON DELETE RESTRICT`, so any desk approval made the downgrade fail. The spec itself gave the wrong order. Reviewers: for every downgrade `DELETE`, grep the models for foreign keys that point at that table. The round-trip test must create linked rows. (`outbound_messages.approval_id` has the same hazard in 0053/0120.)

### Stacked siblings can break each other's test premises (2026-12-07, s10)
#590 (a daily cap of 20 automatic items) and #589 (a digest test that makes 51 automatic items) each passed alone. Stacked, #589's test was held at item 21. Run the stacked tail's integration directories (`tests/integration/autonomy`, `approvals`) before pushing a train, and give the fix to the later branch's builder as a test premise.

### Spec agents find already-built tickets (2026-12-07, s10)
Two of six V1 picks were mostly built: #345's import-side facts were already on dev, and FE #8's original scope had merged in FE PR #170 on 3 Dec. Issues stay open because PRs merge into `dev`. Both tickets were re-scoped to the real remaining gap. Always let the spec agent check "is any of this already on dev?" before the builder starts.

### Run the whole hermetic suite on a train tail before pushing (2026-12-07, s10)
Train 3's tail failed CI on `tests/services/test_ai_run_query_service.py`: #588 added eight `tasks.yaml` entries without `copy.AI_RUN_TASK_SUMMARIES` labels. Neither the builder nor the reviewer ran `tests/services`, and the orchestrator's tail check ran only `tests/core`. That cost one CI round (~70 min of queueing). `uv run pytest -q tests --ignore=tests/integration` takes ~9 min locally. Run it on every tail before pushing. Adding to `tasks.yaml` means adding a summary label too.

### Merge a frontend re-sync against the train tail's contract (2026-12-07, s10)
FE #8 was built against `openapi.json` generated in the train 3 tail worktree (all of this session's routes), not `dev-contract`. Then it merged after the backend trains landed, so no second re-sync was needed.

### `ORDER BY created_at` ties inside one transaction (2026-12-07, s10)
`tests/integration/tracking/test_exceptions_api.py` read three approvals `ORDER BY created_at` and asserted their order. All three are inserted in one transaction, so `created_at` (the transaction's `now()`) ties, and the order is arbitrary. It passed locally and on train 2, then failed twice on train 3's tail. Assert such lists without order, or order by a real key. A failed-only rerun (`gh run rerun --failed`) didn't help, because the failure was stable for that tree.

### A CI shard can hang once; a later stacked run covers the train (2026-12-08, s11)
Train s11's tail run (#609) had shard 2 hit the 45-minute job timeout and show "cancelled". The other 11 shards passed in 13–25 minutes, and the next stacked branch (#94 on top of #99) passed every shard, shard 2 in 15 minutes. The cancelled job's log was gone (BlobNotFound). When a later stacked branch contains the whole train and is green on the same head, treat that run as the train's CI and merge in order. If the same shard hangs twice, find the test: `PYTEST_SHARD_TOTAL=12 PYTEST_SHARD_INDEX=k` locally with the Docker gate.

### Resolvers must read the person's value before the model's (2026-12-08, s11)
#94's draft service resolved prices, tax ids and catalogue matches from `value()`, which looked at model offers before the person's filled fields. Offers on filled paths were dropped only after the resolvers ran, so a filled EUR currency got a USD list price. Rule: drop offers on filled paths before any resolver runs, and test each resolver with a filled field that disagrees with the source.

### Don't label unsaved input as saved (2026-12-08, s11)
FE #29's lanes step said "Lanes saved" but no route stores lanes. Reviewers: for every "saved" toast, find the request that persists it. If there is none, change the wording, add a note, and record the missing storage.

### Frontend tickets: translations ride in the same PR (2026-12-08, s11)
Four of six frontend builders hit `check:catalogues` and the ar/es/fr parity tests after appending English keys. Tickets that said "other locales are translation tickets only" contradicted the whole-suite gate. Specs should allow ar/es/fr key additions (separate commit, real translations) for every new English key.

### The smoke baseline is a contract too (2026-12-08, s11)
FE #21 made `/reports/[key]` load on the real API, so the page now reached saved views, which answer 422 (backend #603). The `smoke` job failed on this "new" failure. Record known failures in `docs/build/smoke-baseline.json` with a `_` note naming the ticket, and shrink entries the PR fixes.

### `git -C <repo> worktree add <relative path>` resolves against the repo (2026-12-08, s12)
`git -C eximflow-frontend worktree add eximflow-frontend-wt/t-189 …` created the worktree *inside* the frontend checkout. The builder worked there; the orchestrator's later `cd` to the intended path failed. Always pass an absolute worktree path. `git worktree move` fixes it after the fact. Related zsh gotcha: `set -- $var` does not word-split in zsh; use `${p%%:*}`/`${p#*:}` to split pairs.

### "Don't run Playwright" is not "don't write the e2e" (2026-12-08, s12)
FE #54's builder skipped the ticket's e2e spec because the dispatch said not to run Playwright. Say both: write the spec, don't run it. Untested specs failed 4/4 on first run (a dialog filter matched the drawer too; the button lives in an overflow menu on phone). When no other Playwright run is active, letting the builder run exactly its own spec (`--workers=1`, fixed port) saves a round trip.

### Read Playwright's summary, not the exit code (2026-12-08, s12)
`playwright test … | tail` exits 0 even when tests fail (the pipe's status wins). Grep the summary for `failed`. Before blaming a PR, run the failing test on a plain `origin/dev` checkout: FE #47's "Approvals J/K" failure was already on dev (FE #205).

### Sibling frontend PRs append to the same lists (2026-12-08, s12)
FE #54 and #55 each added an AI feature row to `lib/api/me/mock.ts`; the second to merge conflicted. Resolve keep-both, then run the full vitest suite (count assertions). Before merging each queued PR, test-merge `origin/dev` locally (`check:catalogues`, typecheck, the ticket's vitest); if clean, merge the PR as is, without pushing the merge (saves a CI run).

### `pgrep -f "playwright test"` waiters deadlock each other (2026-12-09, s14)
Several builders and the orchestrator each ran `until ! pgrep -f "playwright test"; do sleep …; done` before their own run. Every waiter's command line contains `playwright test`, so each saw the others as a running test and none ever started. Match the real process: `pgrep -f "node.*playwright test"` (the Playwright MCP servers are `playwright-mcp` and don't match). Kill stray waiters before re-queuing.

### A cap on gated runs, not on builders (2026-12-09, s14)
The "2 backend gates" rule limits Docker test runs, not builders. A 2-slot wrapper (`mkdir` lock slots, stale-PID cleanup, then `scripts/agents/docker-gate.sh`) let 4–5 backend builders work at once while s14 never held more than 2 gated runs. Now `scripts/agents/session-gate.sh` (`SESSION_GATE=<session> SESSION_SLOTS=2`); put the command in every dispatch.

### Specs written from the frontend contract can be wrong about permissions (2026-12-09, s14)
FE #165's spec said API-key reads need `tenant:read`; the backend's route dependency requires `integrations:manage` for every key route. CI's viewer smoke caught a new 403. Before building a settings screen, grep the backend router's `dependencies=` for each operation and put the real permission in the spec; mock `requirePermission` must match.

### "Never 'agent' in UI text" tests read machine keys too (2026-12-09, s14)
Adding a feature whose key is `external_agents` (#138) broke three tests that asserted `"agent" not in r.text` or `str(f)`. The rule is about labels people read: check every string field except `key`. The full-CI tail found the third one (shadow switches) after local runs found two — grep `'"agent" not in'` for raw-text checks before dispatching a feature with such a key.

### Merge a fix forward through a pushed train (2026-12-09, s14)
#350's route used `{lc_id}`; a repo-wide naming test (`test_path_parameters_follow_resource_names`) only failed on the train tail's full CI. Fix on the introducing branch, then `git merge` it into each later branch in order (#350 → #618 → #138), push all, and cancel every run but the tail's. No rebase of pushed branches.

### Check a new e2e test fails on the old code (2026-12-09, s14)
FE #221's builder never saw its test fail. Run it once on a detached `origin/dev` worktree with only the spec file copied in (`git worktree add --detach …; cp tests/e2e/x.spec.ts …`): "the toast clears the action bar — 1 failed" there, passed on the branch. Record it in the PR.

### Backend CI: xdist shards, selective PR tests, one full run per merge (2026-12-09, #719)
- **Before:** every PR and every push to dev ran 12 serial shards: ~225 runner-minutes per full run (run 48309629967), 72 min wall-clock with queueing, 17 jobs, and the suite ran twice per merged ticket.
- **After step 1 (6 shards × 4 pytest-xdist workers, per-worker containers):** 86 runner-minutes, 18 min wall, shards 12.5–15.7 min (run 48334021114); same 25,4xx tests, same 13 skips.
- **What xdist exposed (fixed, none deleted):** (1) random UUIDs in parametrised ids differed per worker → collection aborted; `pytest_make_parametrize_id` shows `<uuid>`, KMS specs use fixed bytes. (2) audit rows read without ORDER BY (test_auth_jit). (3) a fixed-window rate-limit burst straddling two windows under load (lead intake AC2) → clock frozen at a window start. (4) three tests downgraded the shared DB → `private_stack`.
- **Rule:** PRs run `affected-tests` chosen by `scripts/ci/select_tests.py` (full when foundations change or >40% of files); add `ci:full` for train tails; dev pushes run the full suite once. Keep tests xdist-safe (TICKET_STANDARD §6).

### A merged PR's squash breaks a stacked branch's register merge (2026-12-09, s14)
#347 was built on #346's branch; after #346 squash-merged, `git merge origin/dev` conflicted only in `docs/reference/verify_register.yaml` (and generated `VERIFY.md`) where #347 had edited #346's lines. Take the stacked branch's side for the register, regenerate `VERIFY.md` with `make verify-report`, then run `verify-report-check` and the pack tests.

### Migrations that refuse to downgrade strand tests that round-trip the shared DB (2026-12-09, s14)
0610/0612/0614 (and older 0460/0491/0498) refuse to downgrade while rows use the values they added. Integration tests that downgrade the *shared* test DB (`test_intake_rls`, `test_access_migration`, `test_integrations_rls`) then failed midway whenever an earlier test in the same CI shard had left such a row, leaving the DB mid-chain: every later test errored with "column tenants.is_platform does not exist". It depends only on shard order, so it showed on one PR (#642) and not on dev. Fix: `tests/integration/downgrade_helpers.py::clear_downgrade_blockers` (conditions read from the migrations themselves) before the downgrade, and the upgrade to head + `load_reference` in a `finally` that covers the downgrade. A new migration with a refusing downgrade must add its condition there. To find such bugs: compute the shard's files (`PYTEST_SHARD_TOTAL=12 PYTEST_SHARD_INDEX=k pytest --collect-only`), run them with `-x` through the gate, read the first error.

### Ticket gates run on GitHub, not the Mac (2026-12-09, #664)
The Mac capped throughput at 3 Docker runs and 1 Playwright run. `scripts/agents/cloud-gate.sh` (both repos) pushes the committed HEAD plus one empty commit whose message carries the test arguments to a throwaway `gate/*` branch; `agent-gate.yml` (push trigger) runs the standard checks and those tests on one runner (~4 min for a small backend ticket) and the script deletes the branch. Three traps found while building it: (1) `workflow_dispatch` and `gh run list --workflow <file>` only see workflows on the default branch (`main`), so the gate uses a push trigger and finds its run with `--branch` + `workflowName`; (2) one pytest call with the ticket's `-k` deselected the always-run tests (RLS, migrations, tests/scripts: 2,206 deselected) — they run in their own step; (3) repos are public, so runners are free, but the account runs ~20 jobs at once and a backend PR's CI uses 17: many gates plus PR CI will queue.

### Migrations that refuse to downgrade strand tests that round-trip the shared DB (2026-12-09, s14)
0610/0612/0614 (and older 0460/0491/0498) refuse to downgrade while rows use the values they added. Integration tests that downgrade the *shared* test DB (`test_intake_rls`, `test_access_migration`, `test_integrations_rls`) then failed midway whenever an earlier test in the same CI shard had left such a row, leaving the DB mid-chain: every later test errored with "column tenants.is_platform does not exist". It depends only on shard order, so it showed on one PR (#642) and not on dev. Fix: `tests/integration/downgrade_helpers.py::clear_downgrade_blockers` (conditions read from the migrations themselves) before the downgrade, and the upgrade to head + `load_reference` in a `finally` that covers the downgrade. A new migration with a refusing downgrade must add its condition there. To find such bugs: compute the shard's files (`PYTEST_SHARD_TOTAL=12 PYTEST_SHARD_INDEX=k pytest --collect-only`), run them with `-x` through the gate, read the first error.

### Cloud builders: what works and the traps (2026-12-09, cloud-builder pilot)
FE #224 (S) and BE #653 (M, migration, Docker tests) were built in Claude Code cloud sessions by Sonnet, blind-reviewed on the Mac, fixed in one follow-up round to the same session, gated with `cloud-gate.sh` from inside the VM and merged/opened as usual; BE #47 stopped in 95 s on a real ticket gap (custom codes fail `UnitCode`/`PackageCode`). Timings: FE build 11 min (lint ~90 s per run is the slowest step), gate 6–7 min; BE build 18 min, of which 12.5 min were 415 in-VM integration tests (testcontainers works after `dockerd` is started by hand), gate 11–15 min plus 3–10 min queue. Traps, in the order hit: (1) `claude --cloud` refuses without a TTY: wrap it in `script -q <log> …`; (2) a never-opened repo/worktree shows a trust prompt the orchestrator must not answer: the owner opens `claude` once in each repo; (3) without the Claude GitHub App on the repo the VM is seeded from a bundle with no `origin` and every push is 403 — `add_repo` grants API access but not pushes; (4) in the VM `gh issue view`/`gh pr` (GraphQL) are 403, `gh api` and `gh run` (REST) work, so builders read tickets with `gh api` and the orchestrator opens PRs; (5) the Playwright browser download is blocked, use `/usr/bin/google-chrome` via a temporary config; (6) branch deletion is rejected by the proxy, so `gate/*` branches pile up: `scripts/agents/gate-cleanup.sh`; (7) a stopped builder pushes nothing, so a watcher that only waits for a push or a gate branch misses it (lost an hour on #47): read the session's last `result:` line every 15 min; (8) `get_run_log` returns the newest 200 events (20–40K tokens): never use it as a poll; (9) a background watcher loop written for bash breaks under zsh (no word splitting on `set -- $s`): wrap loops in `bash -c`.

### A compose AI-assist test failed once and passed on rerun (2026-12-10, s15a, PR #800)
- **Symptom:** `tests/integration/compose/test_ai_assist.py::test_a_verbatim_quote_and_an_offered_variant_are_used` failed on `'source="lc_45a"' in sent` in one shard of #252's CI; #252 touches no AI code, and the rerun of the failed jobs was green.
- **Cause:** not found (the prompt builder always emits that block when the shipment has an LC); probably test order or shared state in the shard.
- **Rule:** if a red test lies outside the PR's diff and dev's last push run is green, rerun the failed jobs once (`gh run rerun <id> --failed`) before investigating; if it fails twice, it is real.


## CI throughput (session s15d, 2026-12-10)

### Committed generated text made every green PR go CONFLICTING (2026-12-10, s15d, #797)
- **Symptom:** 107 of 164 backend CI runs on 2026-12-10 were cancelled. PR #801 itself went CONFLICTING twice while waiting, and one push got **no CI run at all**: GitHub runs no `pull_request` workflow on a conflicting PR, and nothing says so.
- **Cause:** every ticket regenerated and committed the totals block of `docs/product/API_PLAN.md` and the whole of `docs/reference/VERIFY.md`, so any merge conflicted with every open PR.
- **Fix:** #797. The totals are printed (`scripts/api_coverage.py --totals`, plus the dev job summary), not committed. VERIFY.md is git-ignored and uploaded as the `verify-report` artifact on dev pushes, and `verify-report-check` checks only the register.
- **Rule:** never commit text that every PR regenerates. If a push shows no run after 2 min, check `gh pr view <n> --json mergeable` first.

### Removing a generated file: grep all tests for its path constant, not only the obvious ones (2026-12-10, s15d, #797)
- **Symptom:** #801's full run failed in 9 pack tests (FileNotFoundError on VERIFY.md). The ticket had approved premise changes only in `tests/scripts`.
- **Cause:** pack tests asserted `(vr.ROOT / vr.REPORT).read_text() == rendered`, reaching the file through a module constant, so `grep VERIFY.md tests` missed them.
- **Fix:** orchestrator premise commit that removes that one assertion from each test.
- **Rule:** before deleting generated content, grep `tests/` for the file name **and** for the constants that point at it (`REPORT`, markers such as `api-coverage:totals`). List every hit as an approved premise in the ticket.

### A safe "affected tests" rule for append-only registries gains little (2026-12-10, s15d, #797)
- **Symptom:** the first version selected only the users of the names a `copy.py` append defines. A blind review showed that indented appends (enum members, role-set entries, lines inside an existing function), top-level mutations (`OPS[k] = v`, `X.update(...)`), the tests that import the registry itself, and `app/core/copy_catalogs/*.yaml` all fell through to "ALWAYS only".
- **Fix:** fail closed. Any added line inside an existing definition runs the full suite; mutations count as touching the name; the registry's direct test importers are always selected; non-`.py` files under `app/core/` are full triggers.
- **Result:** a replay of the last 40 dev merges went from 27 full runs to 25. Widely used names (`SUBJECT_LABELS`, `EVENT_LINES`, `DOCUMENT_TYPES`) and the 544 tests that import `constants.py` push most selections past the 40% rule.
- **Rule:** the gain on PR runs needs the registries split (#799), not a smarter diff reader. Always replay a selector change over real merges before you trust it.

### The full suite's time is the tests, not the setup (2026-12-10, s15d, #798)
- **Symptom:** the ticket assumed ~8 min ideal and ~12 min of setup overhead.
- **Cause:** `shard_durations.json` was stale (187 test-minutes; the real suite is ~340). Per-worker setup (4 containers plus migrate) is only 13–41 s.
- **Result:** 6 shards 20.8 min, 8 shards 16.4, 10 shards 14.4. The template database saves ~3–4 runner-minutes per run (no migration per `private_stack`). `fsync=off` and the other tests-only settings on tmpfs showed no measurable gain.
- **Rule:** measure first (#798's timing line `stack ready in …`), and refresh `tests/shard_durations.json` before reasoning about shard counts.

### testcontainers 4.15: `with_kwargs(tmpfs=...)` crashes every integration test (2026-12-10, #798)
- **Symptom:** every integration test errored at setup within ~3 min: `TypeError: DockerClient.create() got multiple values for keyword argument 'tmpfs'`.
- **Cause:** `DockerContainer.start()` always passes `tmpfs=self.tmpfs`, then `**self._kwargs`.
- **Fix:** `.with_tmpfs_mount("/var/lib/postgresql/data")`.
- **Rule:** read the library's `start()`/`create()` before adding a container kwarg. A one-runner cloud gate is cheaper than a full run that fails in setup.

### Shard time depends on the runner's CPU (2026-12-10, #798)
- With fresh durations, the packing predicts equal shards, yet real shard times still spread by 0.73x–1.36x: that is the hosted runner's speed.
- **Rule:** compare configurations by run wall time and by the total test time across all shards, never by one shard. Expect about ±30% noise.

### Pushing a `gate/*` branch also starts `agent-gate.yml` (2026-12-10, #798)
- A `gate/*` push meant for a `workflow_dispatch` measurement of `ci.yml` also starts `agent-gate` (push trigger on `gate/**`). Cancel it, or it takes runners from the measurement.

### `gh run watch --interval 20` drains the shared REST quota (2026-12-10, s15a/s15d)
- **Symptom:** with ~10 gates watching at once, the 5,000 requests/h quota ran out and stalled every session's scripts.
- **Fix:** `scripts/agents/cloud-gate.sh` polls one `gh run view` every 90 s (backend in this PR; the frontend already did).
- **Rule:** one REST call per 90 s per watcher. Never `gh run watch` in agent scripts.

### `yaml.safe_load` reads a workflow's `on:` key as `True` (2026-12-10, #797)
- Workflow contract tests: `data.get("on", data.get(True))`.

### The frontend's required check is `ci`, not `check` (2026-12-10, s15d)
- In the frontend, `check` is a job that is *skipped* on docs-only PRs, and `ci` is the aggregate. A ruleset or merge queue must require `ci` there, and `check` in the backend.

### A session refused `gh run cancel` (2026-12-10, s15b)
- A session's permission classifier refused `gh run cancel`. Another session must not cancel those runs for it: that would bypass the first session's permissions. Give the run ids to the owner.

### Changing the shard packing surfaces latent cross-file test collisions (2026-12-10, s15d, #798)
- **Symptom:** the first 8-shard run on #811 failed 1 test of ~26,800: `cases/test_cases_api.py::test_ac3_update_fields_owner_and_if_match`, `MultipleResultsFound`.
- **Cause:** `member_id()` looked up `User.full_name` across all tenants, and users are global. The new packing put the file on the same worker database as `claims/test_claims_api.py` and `platform_holds/test_ops_workspaces_api.py`, which create members with the same names.
- **Fix:** scope the lookup to the workspace (`join(Membership) … Membership.tenant_id == ws.tenant_id`). Proved by a gate running the three files in one worker (`cloud-gate.sh -n 0 <a> <b> <cases>`).
- **Rule:** test lookups by a human-readable name must be scoped to the test's own workspace (or use a unique name). After any change to sharding, expect a failure like this and treat it as a test bug, not a flake.

## Credits, ops console, desks and seeds (session s15c, 2026-12-10)


### Two orchestrators chaining migrations onto the same head (2026-12-10, s15c)
s15a (0780–0789) and s15c (0790–0799) both chained new migrations onto dev's live head, so dev ended up with two heads after train 1 (#646's 0715). A PR's green CI had run on an older base. Rules that held for the rest of the session:
- whoever goes green first merges;
- the other re-chains `down_revision` onto the new head right before merging (0707 onto 0720, 0706 onto 0731);
- each session messages the other after every migration merge;
- either side may ask the other to hold migration PRs while a train is in its final CI.

Check `alembic heads` on `origin/dev` immediately before every migration merge.

### Dev moving under a pushed train makes its tail CI never start (2026-12-10, s15c)
GitHub runs no `pull_request` CI on a PR that conflicts with its base. While trains 3 and 4 (16 branches) were being merged up to date, dev gained five non-migration merges that touched `deps.py` and `API_PLAN.md`. Each one made the tails CONFLICTING again, and it took five walk rounds (~90 min) to catch up. What worked: ask the other session for a short pause on all dev merges (about 15 min), do one final fetch, merge and push, then release the pause once both tails' CI runs have started. Train 4 had no migrations, but it was still blocked: conflicts block CI, not only migrations do.

### A rule-pack requirement breaks acceptance journeys in unrelated countries (2026-12-10, s15c)
#132 added the US ISF transaction number, a buyer-provided reference that applies to sea shipments to the US. Every acceptance case exporting to the US failed at step 7/8: DE, IT, MX and PL on train 3's tail, then ES, FR and NL on train 4's tail, because #656 added more cases. Each failure was found only by the tail's full CI. The rule was right, so the journeys gained `PackCase.received_references`. When a pack adds a mandatory requirement for a destination, grep `tests/integration/e2e/acceptance/cases/` for cases shipping there, and give the ticket's gate the core V1 acceptance test.

### Desks on by default change counts in unrelated integration tests (2026-12-10, s15c)
With ADR 0456 (desks on by default), desk timers and tasks appear in workspaces whose tests count timers, tasks or events (legalisations, M9). Only the tail's full CI found them. Fix with an autouse "desks off" fixture in count-based test modules, not by loosening counts.

### Append-only ledgers vs workspace purge (2026-12-10, s15c)
`ai_credit_entries` is append-only (REVOKE DELETE), which broke the purge of a declined workspace. Allow DELETE only under `app.tenant_purge` through a trigger, following the 0031 pattern. Any new append-only tenant table needs the same exception.

### Keep-both when both sides end with the same closing lines (2026-12-10, s15c)
When two appended blocks share their last lines (`)`, blank lines, `# --- end`), a naive marker strip nests one function inside the other. Rebuild the hunk as ours + common + theirs. After every resolution, check that each `# --- #n` marker appears exactly once. A related trap: a merge that keeps one side's new assertion but drops the other side's import (`desks` in test_registry_and_runner.py, #81) only shows up in ruff F821. Run `ruff check` before pushing a resolved merge.

### API_PLAN.md is not purely generated (2026-12-10, s15c)
The train builder took dev's API_PLAN.md and regenerated it, which dropped #710's hand-written `/billing/credits` rows (`tests/scripts/test_api_coverage` caught it). Merge plan rows from both sides, then run `make api-coverage`. (Since #797 the totals block is no longer committed, but the hand-written rows still are.)

### Per-ticket gates miss repo-wide contract tests (2026-12-10, s15c)
#711's ops routes declared explicit 4xx `responses` without problem+json content, which fails `tests/api/test_openapi.py::test_every_error_is_problem_json`. The ticket's gate didn't include `tests/api`, so only the stacker's hermetic run found it. Run the full hermetic suite on every train tail before pushing; it takes about 5 min and catches these.

### Live eval runs: measure cost, cap per part, expect setup bugs (2026-12-10, s15c, #63)
A static estimate (no calls) predicted about $10 for the 6 built suites. The actual cost was $6.65: Anthropic $4.90, of which the Opus planner in injection was $3; OpenAI $1.75, almost all astra second opinions. What went wrong:
- latest.json records no cost, so a throwaway shim outside the repo logged per-call `cost_usd` (#750);
- form_drafts deferred every call because the default redis budget store had no Redis behind it, so set `AI_BUDGET_STORE=memory` (#767);
- intake failed in its own seed (a duplicate SKU, #766);
- gate passes on thin data are weak evidence: extraction calibrated only 4 field keys (#751).

Run suites one at a time with `--suite`, give each part a hard cap, and run Docker suites locally only with the owner's OK.

### Reviews keep paying (2026-12-10, s15c)
Blind Opus reviews requested changes on all 4 tickets reviewed after the restart (#242, #272, #730, #707). Real defects found:
- a resume window that duplicates shipments (#242);
- seed screenings that never complete because the marker was written anyway (#272);
- a 14-day duplicate window measured from now instead of the lead's arrival (#730);
- a time zone change that expires a fresh grant (#707);
- real company names in seed data (#242).

Earlier in the session, reviews had caught real bugs in about 80% of tickets.

### Two parallel tickets created the same table (2026-12-10, s15c, #741/#713)
#713's ticket comment said `platform_settings` had moved to #741. #741 wasn't on dev yet, so #713's builder couldn't see it and created the table again in its own migration (0709). The orchestrator caught it only after both had passed their gates. What worked: compare the two definitions (they were column-compatible), restack the later ticket on the earlier one's local branch, and delete its copy. The later ticket then had no migration at all. Rule: when a ticket depends on a table another in-flight ticket owns, dispatch it **stacked on that ticket's branch** (`base` option), not on dev, and name the owning branch in the dispatch prompt.

### Ask "can it be retried?" before accepting a non-atomic flow (2026-12-10, s15c, #713)
We accepted that #713's approve and decline run as several transactions, because a lost audit row or email was a small cost (follow-up #796). The blind review then found a worse case: if scheduling the deletion fails after the `declined` hold is committed, a retry gets 409 `signup_not_pending` and nothing ever deletes the workspace. Fix: a second call finishes the remaining steps when the first step is already done (and treats "already scheduled" as done). When you accept a multi-step flow, list each partial state and check that a retry gets out of it.

### A PR's `check` can come from a cancelled run (2026-12-10, s15c)
Opening a PR starts one run, and adding `ci:full` starts another and cancels the first. The cancelled run's `check` reports FAILURE, and `gh pr view --json statusCheckRollup` lists both. A poll that takes the first `check` saw "COMPLETED FAILURE" a minute after the push. Watch the newest run's id (`gh run view <id>`), or take the `check` whose run id is the highest.

### Tests that count rows in the platform workspace break under the full suite (2026-12-10, s15c, #713)
The platform workspace is shared by every test on a worker. A decline test asserted exactly one `operator.email` in its outbox. It passed in the ticket's gate, and failed in the stacker's full hermetic run, because other tests' decline mails land there too. Filter shared-workspace rows by data unique to the test (here the sign-up's email).

### Migration downgrade tests: downgrade to whatever the migration revises (2026-12-10, s15c, #741)
`test_migration_0791::test_downgrade` downgraded to a hard-coded id, so every re-chain onto a moving head (0792 → 0745 → 0435) needed a test edit too. Read `down_revision` from the script instead (`ScriptDirectory.get_revision("0791").down_revision`).

### "Hermetic suite" runs integration tests whenever Docker is up (2026-12-10, s15c)
The train-7 stacker ran `uv run pytest -n 4` as "the full hermetic suite". Docker Desktop was running, so testcontainers started Postgres and the integration tests ran on the Mac (27 min, against the Mac-load rule). It did find 5 real failures in #717 that its fix round had claimed were covered: decimal formats, and a re-arm helper that was defined but never called. The lesson has two halves. For a Mac-only hermetic run, use `--ignore=tests/integration` (the #709 builder's form). And a fix round's claims are worth nothing until a gate has run them: during a CI freeze, say "untested" plainly.

### Keep-both on a migration file duplicates its header (2026-12-10, s15c, train 8)
- **Symptom:** after `keep_both_merge.py` on t/82, `0794_workspace_usage_limits.py` had two `Revises:` lines and two `down_revision =` assignments (0748 and 0494). `make heads-check` still said "one head", because the last assignment wins.
- **Cause:** the merge tool treats every conflict as an append-only block. A migration's header is not one.
- **Fix:** `git checkout origin/dev -- alembic/versions/0794_*.py`, commit, merge down the stack.
- **Rule:** never keep-both an `alembic/versions` file. For a migration the ticket does not own, take dev's file; for the ticket's own, take ours and run `make heads-fix`. After any keep-both merge, `git diff origin/dev -- alembic/` must show only the train's own migrations.

### Run `ruff format` after every keep-both merge (2026-12-10, s15c, train 9)
- **Symptom:** `ruff format --check` failed on `app/core/copy.py` and `app/models/__init__.py` after a clean keep-both merge.
- **Cause:** two appended blocks joined with the wrong number of blank lines.
- **Fix:** `uv run ruff format <files>` and commit.
- **Rule:** after resolving, run `ruff check` and `ruff format` on the resolved files before pushing.

### A session-wide test assertion breaks when the shard packing moves (2026-12-10, s15c/s15d, #798 → #839)
- **Symptom:** train 7's tail failed only `test_stack_settings.py::test_migrations_run_once_per_container`: `assert ['private_79f97f13e8'] == []`.
- **Cause:** the test asserted that no `private_*` database in the worker's whole session had ever been upgraded. Migration round-trip tests (0704, 0791, access, and our new 0794) upgrade their own clone back after a downgrade. The new packing put one of them on the same shard, earlier in the order.
- **Fix:** our 0794 test no longer upgrades back (the module's database is dropped after the module), and s15d's #839 limits the assertion to the template and the module's own database.
- **Rule:** an assertion about "everything this worker did" depends on which files share the shard. Scope it to what the test itself owns. If one shard fails only on this test, it is the packing, not your code.

### The alembic-heads bot pushes to your train branches (2026-12-10, s15c)
- **Symptom:** after a local `make heads-fix`, `git push` was rejected (non-fast-forward) on the train's migration branch and its tail.
- **Cause:** `.github/workflows/alembic-heads.yml` re-chains open PRs after every dev push that adds a migration, so it had already pushed "Re-chain migration 0794 onto 0494" (twice, as dev moved twice).
- **Fix:** `git merge origin/<branch>` (same result, no conflict), then push.
- **Rule:** before pushing a train after a dev migration merge, `git fetch` and merge `origin/<branch>` into each branch first. Or let the bot do the re-chain and only pull.

### Two peer sessions with the same name (2026-12-10, s15c)
- **Symptom:** a note meant for s15d reached a different session also called `eximflow-73`, which then wrote a duplicate fix PR (#838, closed).
- **Rule:** when `ListAgents` shows two rows with one name, address by `name [ref]`, and record the ref of each peer in STATE.md the first time it answers.

### Racing migration trains with another session (2026-12-10, s15c/s15a)
- Trains 7, 8 and 9 each raced one of s15a's migration trains. The rule "first green merges, the other re-chains" held all day. It costs one extra full CI run for the loser, so cancel your own stale tail run as soon as the other side says it is merging.

### Runs on merged train branches keep holding runners (2026-12-10, s15c, train 8)
- **Symptom:** an hour after train 8 merged, two runs on t/712 and t/277 were still in progress while the runners were saturated (s15a noticed).
- **Cause:** `train_go.sh` cancels the runs that exist 8 s after its push, but a run that is queued later escapes, and merging the PR doesn't cancel it.
- **Rule:** after the last merge of a train, cancel every run still going on any of the train's branches (`gh run list -b <branch>`, status not completed).

## Merge scripts and trains (session s15a, 2026-12-10 evening)

### cloud-gate.sh cancelled its own runs when the API rate-limited it (2026-12-10, s15a, #825)
- **Symptom:** gates for #703, #223, #668 and #647 printed `FAILED` and their runs showed as cancelled, with no failing test.
- **Cause:** during a REST 403 (rate limit) the status poll returned nothing; the script treated that as a failure and deleted the `gate/*` branch, and deleting the branch cancels the run.
- **Rule:** fixed in #825: an unknown status after the last poll exits 4 (`UNKNOWN`) and keeps the branch. A `FAILED` printed during a 403 burst is not a result: check `gh run view <id> --json conclusion`.

### A merge chain must stop on the first failed merge (2026-12-10, s15a, train S2)
- **Symptom:** #830's merge failed on a conflict; the chain script went on and merged #831, which carried #830's (#107's) commits, so #107 landed under #831's title and #830 had to be closed.
- **Rule:** after every `gh pr merge`, read the PR state and exit non-zero unless it is `MERGED` (`watch_merge.sh` does this). Never fire the next train step on an exit code alone.

### A run is not listed for up to a minute after the push (2026-12-10, s15a, onboarding train)
- **Symptom:** `s4.sh` looked up the tail's run 30 s after pushing, found none, and waited on an empty id.
- **Rule:** look the run up by branch + head sha + workflow name in a retry loop (5 s for the first minute, then 30 s) and fail loudly if still empty; never take `[0]` of a list read once.

### Trains find cross-ticket failures no single gate sees (2026-12-10, s15a, S3 and onboarding)
- **Symptom:** every ticket's gate was green, yet both tails failed: #685's REX guard refused the demo seed and #686's self-certified form; #686's criterion check refused #685's `W 6109`; #682's dispatch tests assumed stubs that #689 replaced; #690's accept tests met #689's real validator.
- **Rule:** budget one fix round per train tail. Fix on the introducing branch, merge it forward through the later branches, rerun only the tail. Sibling tickets that touch the same validator or seed should be stacked, not built in parallel from dev.

### Leftover `gate/*` branches fail every PR's secrets scan (2026-12-10, s15a, #680)
- **Symptom:** #859's `secrets` job failed on a file #859 never touched: gitleaks `generic-api-key` on a snapshot hash next to the word `AUTH` in `test_rtl_view.py` (from #680's CB_AUTH rows).
- **Cause:** the job scans every remote branch, and #680's gate branch was still on origin.
- **Rule:** delete the gate branch (`scripts/agents/gate-cleanup.sh`), then rerun the failed job. The ticket that adds such a hash adds it to `.gitleaks.toml`'s allowlist in its own PR.

### reinsert_api_rows.py only re-adds rows it can anchor (2026-12-10, s15a)
It reapplies table rows (`| \``) only. When dev removed or rewrote the hunk's context row, it appends after the last context row it still finds, which can be the wrong section, and it never touches totals. After it runs: `grep` the ticket's routes in API_PLAN.md, check each sits under its resource heading, then `make openapi api-coverage`.

### A new foreign key can make the FK sort cyclic and break the workspace purge (2026-12-10, s15a, #632)
- **Symptom:** #632's PR CI failed in `tests/integration/data_rights/test_workspace_delete.py`: `legal_entities` could not be deleted, still referenced from `sales_orders`. #632 never touches either table; its own gate was green.
- **Cause:** #632 added `quotations.source_approval_id → approvals`, which closed a cycle (approvals, quotations, sales_orders, shipments, …). `Base.metadata.sorted_tables` then only warns ("Cannot correctly sort tables") and returns a broken order, and the purge deletes in reverse of that order (`app/repositories/data_rights.py::tenant_tables`).
- **Rule:** an FK that points "back up" the graph (to approvals, documents, shipments) gets `use_alter=True` plus an explicit `name=` equal to the migration's constraint name (see `supplier_rfqs.awarded_quote_id`). Check (raises on a cycle): `uv run python -c 'import warnings, sqlalchemy.exc as e; warnings.simplefilter("error", e.SAWarning); import app.models; from app.repositories.data_rights import tenant_tables; tenant_tables()'`.
- Similarly #681: a hermetic service test's fake repository lacked `.db` because the service called a module function with `self._r.sets.db`. Put queries behind repository methods so fakes can stub them, and gate on the module's existing hermetic tests.

### Already recorded, confirmed again by s15a
- zsh doesn't word-split `$var` (§ "zsh doesn't word-split $var", 2026-12-04): a zsh `for spec in …; set -- $spec` loop ran train commands in the wrong worktree (t-35). Put loops in bash scripts.
- `ruff format` after every keep-both merge (s15c, train 9): keep-both on the onboarding train revived a stale stub assert in `test_onboarding_contract` (#851) and duplicate imports (#852); both stopped the chain on ruff.
- A bot re-chain commit makes a local push fail (s15c, train 8): `train_finish` printed "pushed" after a rejected push. Before pushing a branch the alembic bot touched, `git merge origin/<branch>`; check `git push`'s exit code.
- A CONFLICTING PR never starts CI (§ CI throughput): #859 sat with no run for 30 min. When a PR has no run, check `mergeable` first.

### A migration test that downgrades its own revision must step down to it first (2026-12-12, s18, trains M and Q)
- **Symptom:** train M's tail went red in `test_migration_0890`: the downgrade ran 0890's refusal from the wrong revision, because later re-chained migrations (0887…) sat on top.
- **Rule:** read `down_revision` from the script (never a literal), then `command.downgrade(cfg, REVISION)` before `command.downgrade(cfg, below)`, and `upgrade head` in `finally`. #998's 0904 test had the same bug; review caught it.

### A stacked ticket that rewrites its parent's line gives a duplicate YAML key after the parent squashes (2026-12-12, s18, train O)
- **Symptom:** `train_go` stopped on #944: `verify_register.yaml` duplicate key `assumed` in two entries.
- **Cause:** #944 extended an `assumed:` line #943 added. After #943 was squash-merged, merging dev into #944 conflicted and `keep_both_merge.py` kept both lines.
- **Rule:** keep the child's line (it extends the parent's); `yaml_dupkeys.py` catches it before merge. The same applies to markdown tables (keep-both splices duplicate rows and blank lines) and to `evals/gates.yaml`, where a keep-both can move a threshold line under the wrong job (train P, #683).

### Eval recorders: `Settings.llm_provider_mode` defaults to "live" (2026-12-12, s18, #696)
- **Symptom:** #696's recorder checked `settings.llm_provider_mode != "live"`, which the default passes; with keys in `.env` it would make paid calls without being asked.
- **Rule:** a recorder needs an explicit opt-in that is not the default (a required `--live` flag, or `LLM_PROVIDER_MODE` read from `os.environ`), plus a key-present check that builds no SDK client, plus a hermetic test that it refuses without the opt-in.

### Graders: count items, credit each truth once (2026-12-12, s18, #683, #691)
- **Symptom:** #683's grader counted distinct keys per sample, and #691's credited a repeated proposal again, so a wrong duplicate never lowered precision.
- **Rule:** precision = correct items / all items mapped (repeats and invented keys included); each expected pair is credited once (`label@block` when a label repeats). Match labels on whole tokens, not substrings ("Date" ≠ "Due Date"). A gate test must make the real "misread" run fail, never a hand-made metric.

### Money-at-risk line keys must be stable per currency (2026-12-12, s18, #1058)
- **Symptom (review):** the first currency kept the alert's key and others added `:<currency>`; when the first was paid off the next took the plain key, the upsert moved the row between currencies (stale `first_amount`, `first_seen_on`) and the remaining line was resolved CLEARED.
- **Rule:** a line key never depends on which other lines exist: `money_key(...) + ":<currency>"` for every line.

### A model-written extra is trusted only when the evidence quote writes it (2026-12-12, s18, #694, #695, #697, #878)
- An offset, sign, unit, hazard class or currency that the model adds is dropped unless the quoted span writes it ("class" needs the word nearby; `$`, `US$`, `Rs`, `₹`, `¥` are marker sets that refuse a mismatch). Amounts and record ids come from the record, never the model.

### Drafting a kind needs the permission that saving it needs (2026-12-12, s18, #879)
- Check the save route's `require` for each kind's `create_schema` (cost sheet and counter-offer: `trade:write`; `lc_application`: `finance:write`). A required `KindSpec.permission` makes a new kind without one fail mypy, which is how train P caught #878 × #879. A deliberate change to route dependencies may edit exactly the affected entries in `tests/scripts/route_order.json`, with orchestrator approval on the issue; never regenerate the file.

### Module-level structlog loggers break `capture_logs` (2026-12-12, s18)
- A logger bound at import time keeps its processors, so `structlog.testing.capture_logs()` sees nothing. Look the logger up per call (`structlog.get_logger()` inside the function) where tests assert log events.

### Stack dependent tickets on the approved branch, not on dev (2026-12-12, s18)
- 942→943→944, 694→695→697→(878, 879), 281→1027, 971→1043, 998→1058 were built on the parent's approved branch and reviewed with `git diff <parent>...HEAD`; the train merges the parent first. This kept them moving while the parent waited for a train.

### A locked read must refresh the row, but never over unflushed changes (2026-12-12, s20, #1081)
- `select(...).with_for_update()` (and `session.get(..., with_for_update=True)`) returns the object the session already holds with its OLD fields after waiting for the lock: a second concurrent decision still saw `pending` and decided again. Add `.execution_options(populate_existing=True)` to locks on decision/money paths. Our sessions run `autoflush=False`, so `populate_existing` silently discards unflushed changes to that row: flush before re-locking a row you changed. Prove it with two sessions (read, other session commits, then the locked read).

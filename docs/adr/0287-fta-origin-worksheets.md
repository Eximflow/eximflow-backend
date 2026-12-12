# 0287 · FTA origin worksheets: rules of origin as data and a deterministic per-product check

- Status: accepted
- Date: 2026-12-04
- Extends: ADR 0032 (rule engines are pure, data-driven), 0003 (global from day one), 0130 (legal
  entities), 0074 (archive, never delete)
- Screens: ORG-01 · Build Map: BM-118 · Ticket: #146

## Context

Before a company claims a preferential certificate of origin under a trade agreement, someone has
to show that the product qualifies: the bill of materials (each input's HS code, origin and value),
the ex-works or FOB price, and the agreement's product-specific rule for the product's HS code
(change of tariff heading or subheading, change of chapter, regional value content, wholly
obtained, with de minimis). Today this lives in spreadsheets. The result must be reproducible
(hard rule 6), explained, and kept as evidence with a validity period; certificates of origin
(E08) will link to a passing worksheet.

## Decision

1. **Agreements are data, not country packs.** An agreement spans its parties, so it is one YAML
   file per agreement in `app/rules/origin/agreements/<code>.yaml`, validated by
   `app.rules.origin.model.Agreement`: `code`, `name`, `parties` and `cumulation` (ISO 3166-1
   alpha-2 codes or a region from `app/rules/regions.py`, e.g. `EU`), `effective_from`,
   `de_minimis_pct`, `rvc_method` (`build_down`, `build_up`, `both`), `psr` (a list of
   `{hs_prefix, rule, rvc_pct?}`; `rvc_pct` required exactly for `RVC` and `CTH_OR_RVC`; prefixes
   unique), and `status` / `source_citation` / `verify` like other regulatory data (a `verified`
   agreement cites an https source). Files whose name starts with `_` are test data: the loader
   skips them unless asked (`load_agreements(include_test=True)`), and production uses
   `production_agreements()`. This ticket ships only the synthetic `_test_synthetic.yaml`; real
   agreements come next, so production lists none yet.
2. **The engine is pure** (`app/rules/origin/engine.py`, no DB, no web layer; import-linter keeps
   it so):
   - The rule is the product-specific rule with the **longest** `hs_prefix` that matches the
     product's HS code (digits). No matching rule is 422 `origin_rule_not_found`.
   - An input is **originating** when its origin is a party or a cumulation country (regions
     expanded); an unknown origin counts as non-originating.
   - **CC / CTH / CTSH** compare each non-originating input's first 2 / 4 / 6 digits with the
     product's. An input whose HS code is too short to compare fails the shift. **De minimis**: if
     the failing inputs together are worth at most `de_minimis_pct` % of the price, they pass
     (equal passes) and the result says `de_minimis_used`.
   - **RVC**: build-down = (price − non-originating value) / price × 100; build-up = originating
     value / price × 100; `both` takes the better (build-down on a tie). At least the threshold
     passes. The comparison is exact; the percentage shown is rounded **down** to 2 decimals (a
     share of failing inputs is rounded **up**) so the display never shows a pass that isn't one.
   - **WO**: every input originating; de minimis does not apply.
   - **CTH_OR_RVC** passes on either.
   - The result: `status`, `rule`, the matched `hs_prefix`, `rvc_pct`, `rvc_method`,
     `threshold_pct`, `tariff_shift_ok`, `de_minimis_used`, the originating and non-originating
     totals, a finding per input (`index`, `originating`, `shift_ok`, `de_minimis`, `note` such as
     "heading 2711 → 2905") and a plain-language `explanation`. Display strings live in
     `app/core/copy.py`.
3. **Storage** (migration 0358): `origin_worksheets`, tenant data under forced RLS, versioned and
   archivable: `product_id`, `agreement_code`, `hs_code` (digits, at least 6; defaults to the
   product's, cut to HS6 unless the product's `hs_country` is a party of the agreement, since
   national digits belong to that country's tariff schedule), `price_basis` (`EXW`/`FOB`), `price_amount` NUMERIC(18,4) + `price_currency`,
   `inputs` JSONB (`description`, `hs_code`, `origin`, `value` as an exact decimal string,
   `currency`, `supplier_party_id?`, `evidence_document_id?`), `result` JSONB + `result_status`,
   `valid_from` (default: today in the workspace's zone) / `valid_to`, `confirmed_at` +
   `decided_by`, `supersedes_id` + `revision_no`. CHECKs keep a confirmed worksheet passing and
   decided by someone. Products are master data and not entity-scoped (ADR 0130), so worksheets
   aren't either.
4. **Every create and update recomputes** the result and stores it. Inputs must be in the price
   currency (v1 does no FX: the person converts; 422 `origin_input_currency_mismatch` with the
   input's 0-based `index` in `details`; the message counts from 1). An unknown agreement is 422 `origin_agreement_unknown`. Other refusals: a
   validity starting before the agreement's `effective_from` (`origin_agreement_not_in_force`),
   `valid_to` before `valid_from`, amounts finer than the currency's minor unit, an invalid
   currency, a supplier or evidence document that isn't a live record of the workspace, a product
   with no usable HS code and none given.
5. **Confirm locks.** `POST /origin-worksheets/{id}/confirm` (`trade:write`, `If-Match`) recomputes
   against the agreement as it is now and confirms only a pass (409
   `origin_worksheet_not_passing`; 409 `origin_worksheet_confirmed` when already confirmed; both
   answered before the version is compared). If the recomputed result differs from the stored
   one, the audit entry records both. Editing a confirmed worksheet doesn't change it: an edit
   that changes nothing returns it as it is; any other edit **archives** it and **creates the next revision** (`supersedes_id`, `revision_no + 1`,
   unconfirmed), answered with the new worksheet. An archived worksheet can't be edited or
   confirmed (409 `subject_archived`) but stays readable by id; lists hide archived revisions
   unless an admin asks (`include_archived`).
6. **API** (`trade:read` reads, `trade:write` writes; all routes carry `x-screens: ORG-01`):
   `GET /origin/agreements`, `GET/POST /products/{product_id}/origin-worksheets` (create accepts
   `Idempotency-Key`), `GET/PATCH /origin-worksheets/{id}` (`If-Match`),
   `POST /origin-worksheets/{id}/confirm`. Every write records an audit entry and a domain event
   (`origin_worksheet.created|updated|confirmed|superseded`); events carry codes and ids, never
   amounts.

## Consequences

- Adding an agreement is a data change reviewed like other regulatory data; the engine doesn't
  change.
- A confirmed worksheet is fixed evidence; corrections leave a trail of revisions.
- v1 limits: no FX conversion of inputs, no check that the product is made in a party country, no
  cost visibility rule on input values (anyone with `trade:read` sees them), no `DELETE` route,
  no certificates of origin (E08).

## Amendment (#739, 2026-12)

- **Price bases.** An agreement lists the price bases it measures value on
  (`price_bases`, default `[EXW, FOB]`). A worksheet on another basis is refused (422
  `origin_price_basis_not_accepted`); the engine raises `PriceBasisNotAcceptedError` too, as
  defence in depth (`evaluate(..., price_basis=EXW)` by default). EU-KR-FTA and EU-VN-FTA accept
  `[EXW]` only.
- **FOB uplift.** `fob_rvc_uplift_pct` (default 0, only with FOB accepted) is added to every RVC
  threshold (`RVC`, `CTH_OR_RVC`) on an FOB worksheet, capped at 100; the result shows the raised
  threshold and says why. De minimis is not adjusted. IN-EFTA-TEPA uses 5 (Appendix 2.A.1 note 9).
- **Per-party entry into force.** `party_entry_into_force` maps alpha-2 party countries (never a
  region code) to the date the agreement applies for them (not before `effective_from`); `null`
  means not in force for that party. Unlisted parties use `effective_from`. CPTPP and RCEP carry
  dates from official sources, or `null` where none could be confirmed.
- **Trading pair.** A worksheet stores `exporting_country` and `importing_country` (nullable,
  migration 0820). On create the exporter defaults to the workspace's country when it is a party.
  A given country must be a party (`origin_country_not_party`); when the agreement has per-party
  dates both are required (`origin_trading_parties_required`), a `null` party is refused
  (`origin_party_not_in_force`), and the validity start must be on or after the latest of
  `effective_from` and both parties' dates (`origin_agreement_not_in_force`). Existing worksheets
  are not backfilled; one the new rules refuse gets the 422 on its next update or confirm.

## Amendment (#943, 2026-12)

Each agreement's product-specific rules are keyed to the HS edition it was written in; products and
inputs carry HS 2022 codes. Part 1 refuses where an amended code could give a false pass; part 2
(mapping a changed code to the old edition's rule through the correlation tables) is a follow-up.

- **Edition.** `Agreement.hs_edition` (`HS2007`, `HS2012`, `HS2017`, `HS2022`; default `HS2022`).
  EU-KR-FTA is HS 2007, CPTPP and USMCA HS 2012, EU-JP-EPA and GB-JP-CEPA HS 2017, EU-VN-FTA,
  IN-EFTA-TEPA and RCEP HS 2022. `GET /origin/agreements` returns it.
- **Data.** `app/rules/origin/hs_editions.yaml` lists, per newer edition, the subheadings Table I of
  the WCO correlation tables gives as new or changed in scope (2007-2012, 2012-2017, 2017-2022;
  `to_verify`, register entry ORIGIN-HS-EDITIONS). A code changed since edition E when any later
  edition lists it.
- **Check.** `app/rules/origin/hs_editions.check_edition` (pure; the engine is unchanged) runs in
  the service after the link checks and before `evaluate`: the product's code first, then, only on
  a tariff-shift rule (`CC`, `CTH`, `CTSH`, `CTH_OR_RVC`), each non-originating input in order (a
  4-digit input is changed when any changed code starts with it). The first hit is 422
  `origin_hs_edition_changed` (`details.agreement_code`, `details.index` for an input). `RVC` and
  `WO` rules don't read input codes, so their inputs aren't checked. A stored worksheet the check
  refuses gets the 422 on its next update or confirm. HS 2028 is out of scope.

## Amendment (#944, 2026-12)

Several agreements don't apply their general value tolerance to textile and apparel products (HS
chapters 50-63); they give them weight tolerances on the basic textile materials instead. Part 1
fails safe: an excluded chapter gets no value tolerance. Part 2 (the weight tolerances, which need
each input's weight and a migration) is a follow-up.

- **Data.** `Agreement.de_minimis_excluded_chapters` (sorted 2-digit strings; YAML may write a
  `"50-63"` range, expanded on load; a bad or reversed range, a repeat or a value outside 01-97 is
  refused). Excluding all of 50-63 sets `de_minimis_excluded_chapters_checked`; a partial list
  doesn't, so an unlisted textile line still needs an explicit `checked: true`.
  `GET /origin/agreements` returns the list.
- **Engine.** `Agreement.de_minimis_for(hs_code)` is 0 in an excluded chapter, else
  `de_minimis_pct`; the tariff-shift branch and `OriginResult.de_minimis_pct` use it, so the result
  never shows a tolerance it didn't apply. An excluded product never passes on de minimis, not even
  with inputs worth 0. When one has an input that fails the shift, the explanation says why no
  tolerance applied (`ORIGIN_RESULT["de_minimis_excluded"]`) instead of naming a 0 % limit.
- **Guard.** An agreement with a PSR line in chapters 50-63 loads only if that chapter is excluded
  or `de_minimis_excluded_chapters_checked` is true ("textile lines need
  de_minimis_excluded_chapters"), so no textile line is loaded under an unread tolerance article.
- **Shipped.** EU-KR-FTA (Protocol Art. 5(3)), EU-VN-FTA (Protocol 1 Art. 5(3)(b)) and EU-JP-EPA
  (Art. 3.6(1)(b)) exclude 50-63. IN-EFTA-TEPA excludes none (Annex 2.A Art. 4(2) has no chapter
  exception; checked, `to_verify` against India's CBIC notification). RCEP, CPTPP, USMCA and
  GB-JP-CEPA are unchanged (not checked; none loads a textile line) until a follow-up adds their
  exclusions.

## Amendment (#941, 2026-12)

An agreement can enter into force between two particular parties on a date of its own (the UK's
CPTPP accession took effect with JP, MY, CL, NZ, PE, SG and VN before BN, AU, MX and CA).

- **Data.** `Agreement.pair_entry_into_force`, keyed `"AA-BB"`: two distinct alpha-2 party
  countries (a member of a region party counts; the region code doesn't), normalised on load
  (upper-case, alphabetical: `jp-gb` -> `GB-JP`). Pairs are symmetric; the same pair written twice
  ("pair repeated"), a key that isn't two party countries ("is not a pair of party countries") or a
  date before `effective_from` is refused. `null` = not in force between the two.
  `GET /origin/agreements` returns the map. No shipped agreement lists a pair yet; CPTPP keeps
  `GB: 2026-09-01` (fails safe) until the pair data follow-up.
- **Resolution.** Any pair date makes the trading pair required, like per-party dates (422
  `origin_trading_parties_required`). When both countries are known and their pair is listed, the
  pair decides: `null` is 422 `origin_pair_not_in_force` (`details.pair`, normalised;
  `details.agreement_code`), otherwise the start is `max(effective_from, pair date)` and the two
  parties' own dates are not consulted. An unlisted pair uses the #739 per-party rule unchanged.
  Refusal order: price basis, countries are parties, trading parties required, pair not in force,
  party not in force, not in force (date).

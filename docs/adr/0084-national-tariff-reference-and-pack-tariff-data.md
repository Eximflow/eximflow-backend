# 0084 · National tariff lines as reference data; export policy and incentive rates as pack data

- Status: accepted
- Date: 2026-12-01
- Extends: ADR 0012 (pack framework), 0017 (global reference data), 0018 (licensing), 0045
  (incentives via packs)

## Context

PRD-05 searches the national tariff (ITC-HS 8 digits for India first) and PRD-03b shows, for a
product's national code, its export policy and incentive rates "as pack data". Two kinds of data:
the list of national tariff lines (the same for every tenant, large, changes yearly), and
jurisdiction rules attached to codes (export policy, incentive rates) that change on notified
dates and must be read as of a date.

## Decision

1. **`tariff_lines`** is a global reference table (no tenant, no RLS, app role `SELECT` only):
   `(country, code)` key, schedule name, HS-6 root, description, Rec 20 statistical unit, and the
   edition the line was confirmed against. Loaded by `python -m app.seed reference` from
   `app/seed/reference/tariff_lines.csv`; each row is validated by its country's pack (digit
   count and chapter) before anything is written. `GET /reference/tariff/{country}?q=` searches a
   code prefix (dots and spaces ignored) or words of the description, paged by code; public and
   cacheable like the other reference routes (ADR 0017 §5).
2. **What we ship** (ADR 0018): codes are published identifiers and kept as published;
   descriptions are our own short paraphrases, never the tariff text (the HS text is © WCO; the
   Indian tariff's descriptions follow it). The seed carries a **verified sample** of 35 Indian
   lines (each code confirmed in DGFT Appendix 4R w.e.f. 10.10.2024), not the full ITC-HS
   schedule. TODO(verify): a licence or source that allows redistributing the full ITC-HS 8-digit
   list (DGFT/CBIC publish it; data.gov.in's ITC-HS dataset is under the NDSAP, dated 2016);
   until then a cell can load a full file it is entitled to with the same loader.
3. **Pack tariff data** (`app/packs/tariff.py`, registered per pack in
   `app/packs/tariff_registry.py`, data in `app/packs/<iso2>/tariff.py`): pure, effective-dated
   rules keyed by code prefix.
   - Export policy: the longest prefix in force on the date (ties: latest start), else the pack's
     default with `basis = default`, and `rules_complete` saying whether the pack holds every
     regulated entry. India: default **free** (FTP 2023 para 2.01(a), verified on DGFT's FTP
     chapter 2); ITC(HS) Schedule 2's regulated entries are not loaded, so the screen asks the
     person to confirm (TODO(verify): load Schedule 2).
   - Incentive rates: per programme, the longest prefix in force; scheme-wide adjustments
     (factor, dates, excluded chapters) multiply rate and cap; the result carries both the
     notified and the adjusted figures, validity, sources and `verified`. India: RoDTEP rates of
     the sample lines from Appendix 4R w.e.f. 10.10.2024 (verified on the DGFT PDF), with the three
     rice lines renumbered from 01.05.2025 (Notification 10/2025-26), and the 50 % limit outside
     chapters 1-24 from 23.02.2026 to 22.03.2026 (Notification 60/2025-26 and its corrigendum S.O.
     1124(E), ended by Notification 66/2025-26 as corrected, read 2026-12-09 (#347): still
     `verified: false`, TODO(verify) a customs broker signs off against the notification). From
     01.04.2026 the full rates are shown unverified: Notification 74/2025-26 is ambiguous about
     which rates continue. TODO(verify): the May 2025 and May 2026 re-alignments of Appendix 4R
     for the full schedule; drawback rates.
4. **Why the pack, not the table**: policy and rates are jurisdiction rules with legal dates and
   need code review when they change (hard rule 9); tariff lines are bulk identifiers that change
   by edition and are loaded like ports. A pack never reads the database; the product service
   joins the two at read time.

## Consequences

- Other countries get tariff search by adding rows to the CSV (or a full licensed file) and pack
  tariff data by adding a module and a registry line.
- Costing (sales) and incentive claims (money-india) can call `tariff_data(country)` for the
  same rates; claims stay with the incentive module (ADR 0045).

## Amendment 2026-12-22: tariff lines are dated

HS suggestions checked only the format and the 4-digit heading, so an invented ending under a real
heading passed, and withdrawn lines sat beside their replacements.

1. `tariff_lines` has `valid_from` (first day confirmed in force) and `valid_to` (last day,
   inclusive; null while in force). The key is `(country, code, valid_from)`.
2. The loader refuses the whole file when a line's heading is not in `hs_headings`, when one code
   has two rows in force on the same day, or when a period ends before it starts.
3. `GET /reference/tariff/{country}/lines?prefix=&on=` lists the full national codes in force on
   `on` under a prefix of 4 or more digits, never the prefix itself. It answers 404 while
   `AI_HS_CLASSIFICATION_ENABLED` is off. The undated search is unchanged and still lists every
   period.
4. Draft with AI drops a suggested code when we hold lines of its HS-6 subheading and the code is
   not one of them in force today.
5. **Known limit:** where we hold no line of the subheading, a suggestion still passes on format
   and heading alone. Amendment 2's suggestions don't have this limit: they are picked from
   retrieved lines and have their own switch. A person's own code is never refused by this data,
   because most subheadings are only partly loaded.

## Amendment 2 (2026-12-22): suggestions, questions and decisions

Everything here, and the dated lookup, is behind `AI_HS_CLASSIFICATION_ENABLED` (default off).
`AI_HS_SUGGEST_ENABLED` covers only the HS code in Draft with AI, so either can be on alone.

1. **Runs** (`hs_classification_runs`): each request for a suggestion stores the product facts
   used, their fingerprint (`app/rules/hs_facts.py`), the tariff lines offered (at most three, in
   force on the classification date) and any question still open. A run never changes the product.
2. **Decisions** (`hs_classification_decisions`): a person approves an offered code, corrects it
   to another, or rejects the suggestion. Rows are only ever added, with the tariff line as it
   stood, the code saved before and who decided. The app role has
   no UPDATE on either table; DELETE stays so a workspace can be erased.
3. **Check at save**: approving or correcting needs a full national export code that is a line in
   force on the classification date. Where we hold no line of the HS-6 subheading we cannot
   confirm the code, so the decision is refused. A person can still enter it by hand
   (`PUT /products/{id}/classifications/{country}`), which this check does not touch.
4. The save goes through the existing classification write in the same transaction: `If-Match`,
   audit and event are the same, and the import code and notes stay. A rejection changes nothing
   on the product. A run made before the product's facts changed is refused (409 `hs_run_stale`).
5. **What reopens review**: while the saved export code is still the one last approved or
   corrected, the overview reports `facts_changed` when the fingerprint differs from the
   decision's, and `line_not_in_force` when the code is not in force on the date asked. It only
   reports: the saved code stays until a person decides again.

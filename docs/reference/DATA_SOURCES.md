# Reference data: sources, licences and transformations

The global reference tables (ADR 0017) are loaded from `app/seed/reference/*.csv` by
`uv run python -m app.seed reference`. This file records where every file comes from, under what
terms, and what we changed. Licensing posture: ADR 0018. Retrieved 2026-12-01 unless noted.

Files marked **generated** are rebuilt by `scripts/reference/build_reference_data.py <source_dir>`
from the downloads listed; files marked **authored** are written and maintained by EximFlow.

| File | Rows | Kind | Source |
|---|---:|---|---|
| `currencies.csv` | 178 | generated | ISO 4217 list one (SIX), via `datasets/currency-codes` |
| `countries.csv` | 250 | generated | GeoNames `countryInfo.txt`; UN M49 regions via `datasets/country-codes` |
| `ports.csv` | 9,613 | generated | UN/LOCODE (UNECE), via `datasets/un-locode`; coordinates gap-filled from GeoNames |
| `package_types.csv` | 378 | generated | UN/ECE Recommendation 21 (rev. 9e), via OASIS UBL 2.1 genericode |
| `units.csv` | 67 | authored | UN/ECE Recommendation 20 codes and names; factors from SI/NIST definitions |
| `incoterms.csv` | 11 | authored | Incoterms® 2020 rule codes and names (ICC); summaries are our own |
| `container_types.csv` | 24 | authored | ISO 6346 size-type codes; descriptions are our own |
| `imdg_classes.csv` | 25 | authored | Class/division numbers and names from the UN Model Regulations / IMDG Code; descriptions are our own |
| `hs_sections.csv` | 21 | authored | HS 2022 structure (WCO); descriptions are our own |
| `hs_chapters.csv` | 96 | authored | HS 2022 structure via UN Comtrade; descriptions are our own |
| `hs_headings.csv` | 1,228 | authored | HS 2022 structure via UN Comtrade; descriptions are our own |
| `tariff_lines.csv` | 47 | authored | India ITC-HS 8-digit tariff items confirmed in DGFT Appendix 4R (10.10.2024); descriptions are our own |

Total size ≈ 0.75 MB.

## Currencies — ISO 4217

- **Source:** SIX Group, ISO 4217 maintenance agency, "list one"
  (<https://www.six-group.com/en/products-services/financial-information/market-reference-data/data-standards.html>),
  taken from <https://github.com/datasets/currency-codes> (`data/codes-all.csv`, commit `31cfa1380316`, 2026-10-15).
- **Licence:** unclear. SIX publishes the list free of charge with no licence; ISO says its currency
  codes are free to use but reproduction needs permission. The `datasets` maintainers' PDDL covers only
  their packaging. We keep only factual values (code, numeric code, name, minor units).
  `TODO(verify)`: written confirmation from ISO/SIX before general availability (ADR 0018).
- **Transformations:** active currencies only (rows with a withdrawal date dropped), one row per code,
  `N.A.` minor units → empty (NULL).

## Countries — ISO 3166-1

- **Source:** GeoNames `countryInfo.txt` (<https://download.geonames.org/export/dump/countryInfo.txt>):
  alpha-2, alpha-3, numeric, English short name, currency, calling code.
  Region and sub-region: UN Statistics Division M49 groupings, taken from
  <https://github.com/datasets/country-codes> (`Region Name`, `Sub-region Name`, commit `2d84034a0cae`).
- **Licence:** GeoNames is **CC BY 4.0** — credit "GeoNames (geonames.org)" must be shown (client
  apps: About → Data sources). M49 groupings: UN website terms, licence unclear; we use only the short
  factual region labels. ISO's own rights in the codes: see currencies.
- **Transformations:** dropped `AN` and `CS` (withdrawn from ISO 3166); kept `XK` (Kosovo, user-assigned
  but used by UN/LOCODE and trade documents) with numeric code NULL. Region fallbacks where M49 has no
  row: TW → Asia / Eastern Asia, XK → Europe / Southern Europe, AQ → Antarctica. `BG` currency set to
  `EUR` (Bulgaria joined the euro on 2026-01-01; GeoNames still lists BGN). `XK` calling code `+383`.
  `eu_member` is the 27 EU member states as of 2026-12-01 (maintained by EximFlow). Calling codes are
  normalised to `+<digits>` (first value when GeoNames lists several, e.g. `+1-809` for DO).

## Ports — UN/LOCODE

- **Source:** UNECE UN/LOCODE, "Pre-Release (Latest)"
  (<https://unlocode.unece.org/downloads/unlocode-latest.zip>), as normalised by
  <https://github.com/datasets/un-locode> (`data/code-list.csv`, commit `0fb7229b6447`, 2026-11-01).
- **Licence:** **unclear.** The UN/LOCODE site terms allow "personal, non-commercial use … without any
  right to resell or redistribute", while the same site's footer says "All UN/CEFACT standards are free
  to use under CC BY 4.0". Recommendation 16 says the directory is published free of charge. We credit
  UNECE as the source. `TODO(verify)`: written confirmation from UNECE that redistributing the
  code list through our API in a commercial product is allowed (ADR 0018).
- **Selection** (a curated subset, not the full 116k-entry list):
  - entries flagged for removal (`X`) are excluded;
  - seaports (function position 1) with an approved/verified status (`AA`, `AC`, `AF`, `AI`, `AS`, `AQ`);
  - multimodal / inland clearance depots (function position 6) with the same statuses;
  - airports (function position 4) with status `AI` (code adopted by IATA) and published coordinates;
  - forced in whatever their status: `AEJEA` (Jebel Ali, listed with status `QQ`).
  - Duplicate codes keep the first entry unless a later one brings coordinates.
- **Coordinates:** UN/LOCODE degrees-and-minutes converted to decimal degrees (≈1.8 km precision);
  `coordinates_source = unlocode` (≈5.7k rows). Where UN/LOCODE has none, the location name is matched
  to a GeoNames town (`cities1000`, CC BY 4.0) in the same country, **only when exactly one town has that
  name** (`coordinates_source = geonames`, ≈1.7k rows). Checked against ports that do have UN/LOCODE
  coordinates, ~97% of such matches fall within 50 km; treat them as approximate map positions.
  A few key ports have hand-set approximate coordinates (`coordinates_source = eximflow`): INNSA,
  INMUN, USSAV, AEJEA. ≈2.2k rows have no coordinates.
- **Other transformations:** subdivision values that are not 1–3 letters/digits dropped (`PFHIT` had
  `-`); `name_ascii` is UN/LOCODE's name without diacritics, further ASCII-folded at load time (for
  search); function flags (`is_seaport`, `is_rail`, `is_road`, `is_airport`, `is_icd`) are derived from
  the 8-position function code at load time.
- **Known source quirk:** UN/LOCODE assigns `CNSHA` to Shanghai Hongqiao airport and `CNSGH` to
  Shanghai (port), while many carriers still print `CNSHA` for the port. We follow UN/LOCODE; carrier
  aliases belong in a future alias table.

## Package types — UN/ECE Recommendation 21

- **Source:** UN/ECE Rec 21 (codes for types of cargo, packages and packaging materials), revision 9e,
  as published in the OASIS UBL 2.1 code list `PackagingTypeCode-2.1.gc`
  (<http://docs.oasis-open.org/ubl/os-UBL-2.1/cl/gc/default/PackagingTypeCode-2.1.gc>).
- **Licence:** UN/CEFACT recommendations are published free to use (UNECE states CC BY 4.0 for
  UN/CEFACT standards); OASIS distributes the code list openly. Codes and short names are factual.
  Newer Rec 21 revisions add a few codes; refresh when a pack needs them.
- **Transformations:** code, name and the Rec 21 numeric family code only.

## Units — UN/ECE Recommendation 20 (authored subset)

- **Source:** UN/ECE Rec 20 codes and names (UN/CEFACT; free to use). We picked the 67 units trade
  documents use: weight, volume, length, area, count, and packaging units (`X` + Rec 21 code, which
  Rec 20 allows).
- **Factors:** to the base unit of each kind (KGM, MTQ, MTR, MTK, C62), from the exact SI / international
  definitions (e.g. pound = 0.45359237 kg, US gallon = 3.785411784 L, foot = 0.3048 m). Units without a
  fixed conversion (`SET`, packaging) have no factor.

## Incoterms® 2020 (authored)

- Rule codes and names are trade identifiers of the International Chamber of Commerce (Incoterms® is an
  ICC trademark). The ICC rules text is copyrighted; `risk_transfer` and `cost_transfer` are our own
  one-line summaries for display, not the rules. `transport_scope` and `place_type` follow the 2020
  edition's grouping (any mode vs. sea and inland waterway; named place/port).

## Container types — ISO 6346 (authored)

- ISO 6346 is a paid ISO standard. We list 24 common size-type codes (the codes are factual identifiers
  printed on every container and in carrier documents) with our own descriptions, lengths, heights
  (8.5 ft standard, 9.5 ft high cube), TEU (45 ft counted as 2.25) and type flags.

## IMDG classes (authored)

- Class and division numbers and their short names follow the UN Recommendations on the Transport of
  Dangerous Goods (Model Regulations), which the IMDG Code adopts. Descriptions are our own one-liners.
  Not a substitute for the IMDG Code when preparing a DG declaration.

## HS 2022 — sections, chapters, headings (authored descriptions)

- **Structure:** HS 2022 sections (21), chapters (96 in use; 77 is reserved and absent) and headings
  (1,228), with each chapter's section, taken from UN Comtrade's HS 2022 classification as published in
  <https://github.com/datasets/harmonized-system> (commit `b1be3f2531a8`, PDDL for the packaging). The
  Comtrade artefact chapter/heading `99`/`9999` ("commodities not specified") is not HS and is excluded.
- **Descriptions:** the HS nomenclature text is © World Customs Organization. Every section, chapter and
  heading description here is a short paraphrase written for EximFlow (≤ 70 characters), checked not to
  reproduce the source wording; they are search and display labels only. Use the WCO / national tariff
  text for classification decisions. National tariff lines (8–10 digits) belong to country packs.

## National tariff lines — India ITC-HS (authored sample, ADR 0084)

- **What:** 47 Indian 8-digit tariff items (ITC-HS, the national schedule notified under the First
  Schedule to the Customs Tariff Act, 1975, per FTP 2023 para 2.02) that exporters commonly ship:
  spices, rice, tea, cashew, shrimp, solvents, polymers, tiles, footwear, parts. A sample, not the
  schedule.
- **Source of the codes:** DGFT, Appendix 4R "RoDTEP Schedule for DTA Exports w.e.f. 10.10.2024"
  (Notification No. 32 dated 30.09.2024),
  <https://content.dgft.gov.in/Website/Appendix+4R+wef+10th+October+2024.pdf>, retrieved
  2026-12-01. Each code was read from that PDF; the same file gives the RoDTEP rates kept as pack
  data in `app/packs/in_/tariff.py` (not in this table). The `unit` column is the Appendix's
  unit of quantity mapped to UN/ECE Rec 20 (Kg → KGM, m2 → MTK, u → C62, pa → PR).
- **Licence:** tariff item numbers are published legal identifiers (Gazette of India notifications;
  Indian Copyright Act s.52(1)(q) allows reproducing matter published in the Official Gazette).
  The schedule's descriptions follow the WCO HS text (© WCO), so **every description here is our own
  short paraphrase** (ADR 0018), for search and display only.
- **Why not the full schedule:** DGFT and CBIC publish ITC-HS as PDFs without an open-data licence
  for redistribution; data.gov.in's "ITC (HS) Code and Import Policy" dataset is under the NDSAP and
  dated 2016. TODO(verify): written permission or an openly licensed current source before shipping
  the full ~12,000 lines. A cell entitled to a full file loads it with the same loader (each row is
  validated by the IN pack: 8 digits, real chapter).
- **Dates:** `valid_from` is the first day the line is confirmed in force (the "w.e.f." date of the
  source, not the day the code was created) and `valid_to` its last day. A date before
  `valid_from` therefore answers "not confirmed".
- **Frozen shrimps and prawns (0306 17):** all seven items of the Appendix, read 2026-12-22; neither
  later list of changed items (01.05.2025, 01.05.2026) touches them. The Appendix prints 03061711
  and 03061719 without their group; "scampi" is from secondary sources, for a customs specialist
  to confirm. Other subheadings hold only some of their items.
- **Edition:** `edition` names where each line was confirmed. TODO(verify): DGFT re-aligned
  Appendix 4R with the Customs Tariff from 01.05.2025 and 01.05.2026; re-check these items against
  the current schedule.

## Sanctions and denied-party lists (ADR 0234)

Not shipped in the repository: the refresh job downloads each publisher's current file into the
`screening_list_*` tables (fixtures under `tests/clients/screening_lists/fixtures/` are synthetic).
Names and identifiers are kept as published (they are what a match must show); nothing is
paraphrased. Each result names the list and version; the publisher's file stays authoritative.

| List | Publisher and URL | Licence (as stated on the publisher's site, 2026-12-01/02) | Default |
|---|---|---|---|
| US Consolidated Screening List | ITA, `data.trade.gov/downloadable_consolidated_screening_list/v1/consolidated.json` | US public domain (ITA data catalogue `trade.gov/data.json`) | on |
| UK Sanctions List | FCDO, `sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.xml` | Open Government Licence v3.0 (gov.uk); TODO(verify) for the downloads themselves | on |
| EU Financial Sanctions Files | European Commission (DG FISMA), `webgate.ec.europa.eu/fsd/fsf/…xmlFullSanctionsList_1_1` (token) | Commission reuse notice, Decision 2011/833/EU (CC BY 4.0); credit the European Commission | on with a token |
| Canadian Autonomous Sanctions List | Global Affairs Canada, `international.gc.ca/…/sanctions/sema-lmes.xml` | Open Government Licence – Canada 2.0; attribution "Contains information licensed under the Open Government Licence – Canada." | on |
| Australian Sanctions Consolidated List | DFAT, `dfat.gov.au/sites/default/files/Australian_Sanctions_Consolidated_List.xlsx` | CC BY 4.0; attribution "Department of Foreign Affairs and Trade website – www.dfat.gov.au" | on |
| UN Security Council Consolidated List | UN, `scsanctions.un.org/resources/xml/en/consolidated.xml` | UN terms of use: personal, non-commercial; TODO(verify) written permission | off |
| Swiss sanctions list | SECO, `sesam.search.admin.ch/…/downloadXmlGesamtliste.xhtml` | admin.ch terms: reproduction needs written consent; TODO(verify) | off |

The client apps show these credits on the "About / data sources" screen (ADR 0018 §3).

## Refreshing

1. Download the sources listed above into one directory (names in the build script's docstring).
2. `uv run python scripts/reference/build_reference_data.py <dir>` (generated files only).
3. Review the diff, update row counts and commits here, run `make check`, then
   `uv run python -m app.seed reference` in each cell.

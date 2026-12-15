# 0283 · Import side: pre-alerts, advance filings, duty lines and landed cost

- Status: accepted
- Date: 2026-12-03
- Implements: GLOBAL_PLAN §5.2 (import-core); Build Map BM-90, BM-114, BM-119; epic #7 (E06),
  wave-0 ticket #78
- Is: the ADR that ADR 0230 calls "0236 (import-core)". The number 0236 was not used; this record
  takes its place, and references to "import-core (0236)" in ADR 0230 mean this one.
- Extends: ADR 0003 (`trade_direction`, global from day one), 0098 (customs declarations), 0230
  (pack facts `CustomsValueRule`, `ImportLevy`, `AdvanceFiling`, `FilingDeadline`, provenance),
  0074 (archive, not delete), 0006 (no enums, forced RLS)

## Context

Importers are day-one customers (owner decision, ADR 0250: global from day one). Shipments and
customs declarations already carry `trade_direction`, and the country packs already state, with
provenance, how the customs value is built, which levies apply in which order, and which filings
are due before a transport event (ADR 0230). What the core lacks is somewhere to record the import
work itself: the pre-alert that announces the goods, the advance filings a shipment needs and who
filed them, and the duties and taxes on an import declaration. Three wave-1 tickets (pre-alerts,
advance filings, duty computation and landed cost) build on these at once, so this decision fixes
the tables and schemas first.

## Decision

### 1. Import shipments are ordinary shipments

An import is a `shipments` row with `trade_direction = 'import'`; its declaration is a
`customs_declarations` row with the same direction (in India a bill of entry). No import-only
shipment or declaration table exists. Everything below hangs off those two.

### 2. Pre-alerts (`shipment_pre_alerts`)

The shipper's or forwarder's notice that goods are on their way: when it arrived, from whom
(`from_party_id`), transport document number, ETD and ETA, vessel or flight, and a list of the
documents it announced (`documents` JSONB array of `{document_type, document_id|null, received}`).
Tenant data under forced RLS, audited, archivable. A shipment can have several (amended
pre-alerts); the newest is the current one.

### 3. Advance filings are records made from pack facts (`advance_filings`)

A filing the destination pack requires before a transport event (ISF, ENS, ACI, a bill of entry
before arrival …) is a **record with a deadline**, created from the pack's `AdvanceFiling` fact and
the `FilingDeadline` row for the shipment's mode and variant. The record copies what it needs from
the fact (`pack`, `code`, `name`, `mode`, `variant`, `event`, `due_rule`) and the fact's
provenance (`fact_status`, `fact_verify`), so it reads correctly even after the pack changes.
`due_at` is computed from the event's date in its port's time zone (`time_zone`), null until that
date is known. The filer is named (`filer`: one of `FilingParty` — carrier, house filer, importer,
exporter, representative — and optionally `filer_party_id`). Status is `pending`, `filed`,
`not_required` or `late`; when filed, the record holds the filer's `reference` and `filed_at`; a
`reason` explains `not_required` or a late filing. Versioned (`If-Match`), archivable; one live
record per (shipment, code, variant). The model class is `AdvanceFilingRecord`, so it never clashes
with the pack fact `app.packs.facts.AdvanceFiling`.

### 4. EximFlow never files anything

Hard rule 9: government filings are drafted, never automatic. These records track what the named
filer (often the carrier or the broker, not the tenant) did and remind people of deadlines. No
code path submits a filing to a customs system, and no autonomy policy can enable one.

### 5. Duty lines per levy (`customs_duty_lines`)

The duties and taxes on an **import** declaration are rows under its lines: one row per
(declaration line, levy code), in the levy's order (`position`), with `base_amount`, `rate`,
`amount` and `currency`. The currency is the declaration's `base_currency` (the customs currency
of the country). `rate` is a **percentage** of the base with 4 decimals (NUMERIC(9,4); `7.5000`
means 7.5 %), the same convention as `ImportLevy.rate`; null when a levy is entered as an amount
only. `recoverable` is copied from the levy (creditable as input tax; null when the pack doesn't
say). `source` is `pack` (computed from the pack's levies) or `entered` (typed by a person: the
manual twin, and the only way when the pack has no rate). `fact_status` keeps the provenance of
the pack levy used. The rows go with their declaration line (`ON DELETE CASCADE`); amounts and
rates are never negative.

### 6. Landed cost is computed, not stored

What the goods cost landed (goods value, duty, non-recoverable tax, freight, insurance, broker,
port, bank and other charges, spread over the lines by value, weight or quantity) is computed on
read from records that already exist: duty lines, customs job charges, freight quotes, vendor bills
and outgoing payments. `LandedCostRead` lists the `sources` it used so a person can open each one.
Recoverable tax is shown apart because it is not a cost. No table holds landed cost, so it can
never disagree with its sources.

Freight uses the shipment’s direct freight allocations on approved, partially paid and paid
service bills (ADR 0371). Each bill contributes only the share allocated to this shipment,
converted at its bill date. When any such share exists it replaces the whole chosen freight
quote, even if only part of the freight has been billed. There is no charge-level match between
bills and quotes to establish an unbilled remainder. Missing rates appear in `unconverted`.
If all those allocations are removed or their bills cancelled, the chosen quote applies again.
Bank charges use direct bank charge allocations on the same counted service bills. Each
shipment receives its own share at the bill date. A bank charge never replaces a freight
quote. Paying the bill does not add the fee again.
The caller must have cost visibility for freight, customs jobs and vendor bills.

### 7. The contract (wave 0)

Migration 0354 creates the three tables (forced RLS via `tenant_rls_sql`, `AuditMixin`,
timestamps, CHECKs standing in for enums: `filer`, `status`, `fact_status`, `source`). Models in
`app/models/import_side.py`; repositories in `app/repositories/import_side.py` (`get`, lists per
shipment or declaration, keyset pages); schemas in `app/schemas/import_side.py` (`PreAlertCreate`,
`PreAlertRead`, `AdvanceFilingRead`, `AdvanceFilingUpdate`, `DutyLineRead`, `DutyComputeResult`,
`LandedCostRead`). Constants `AdvanceFilingStatus` and `DutySource` in `app/core/constants.py`.
**No route is added here**: each wave-1 ticket owns its endpoints, services, permissions, audit
and events. Table, column and schema field names are fixed for them.

Migration 0354 chains to `0122`, not to the `0075` the ticket reserved: `0075` already had a child
when this was built (`0075 → 0461 → 0122`), and the migrations must keep a single head
(`tests/integration/test_migrations.py`). The revision id itself is unchanged.

## Consequences

- Wave-1 tickets build on disjoint files: pre-alerts, advance filings, duty computation and landed
  cost.
- Pack authors make import support real by stating `customs_value` levies and `advance_filings`
  with provenance (docs/packs/AUTHORING.md, "Import side"); a pack that states none leaves the
  manual path (entered duty lines, filings added by hand) working.
- Pre-alerts and filings are not entity-scoped columns of their own; they belong to the shipment's
  legal entity.
- The pack facts' `AdvanceFilingRead` (country-pack API) and this module's `AdvanceFilingRead`
  share a class name; when the wave-1 route serves the new one, its OpenAPI component name must be
  checked (rename the response model's schema title, not its fields, if they collide).

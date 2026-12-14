# 0414 · Job work and subcontracting

- Status: accepted
- Date: 2026-12-05
- Implements: #301 (E11, Build Map BM-74); screens JW-01 (list), JW-02 (record)
- Builds on: ADR 0003 (packs), 0006 (CHECKs, RLS), 0025 (costs), 0130 (entities), 0139-0141
  (goods receipts, lots and the ledger, supplier bills), 0370 (service bills)

## Context

Many exporters send their own material to a job worker (dyeing, milling, coating, packing) and
get processed goods back. They need to know what material sits at which job worker, what came
back, what was lost in process and what the output cost. Several countries tax or document goods
sent for job work, and the records they ask for tie each return to the outward issue.

The ticket first asked for receipts through the goods-receipt service. Goods receipts are bound to
purchase orders (NOT NULL PO references, reversal asserts a PO, three-way matching reads PO
lines), PO lines must be products (no service line), and a PO-based receipt would cost lots at
the fee only. The owner approved the orchestrator's amendment (option C, ERPNext-style): job-work
receipts are their own document.

Research (2026-12-05):

- ERPs: no ERP receives subcontracted goods without an order. SAP, Odoo, Business Central and
  NetSuite receive against a subcontracting PO; SAP values the output at the service price plus
  the consumed components. ERPNext v14 moved stock out of the purchase receipt into a dedicated
  Subcontracting Order and Subcontracting Receipt, and bills the fee through a purchase invoice.
  Tally uses a Job Work Out order with Material Out and Material In vouchers.
- India: CGST Act s.2(68) (job work), s.143 (procedure), CGST Rules 45 and 55 (challans). ITC-04:
  half-yearly above INR 5 crore turnover, else annual (Notification 35/2021-CT); Table 5A asks for
  each return's original outward challan, the quantity and the losses/waste. Inputs must come back
  within 1 year and capital goods within 3 years, or they are deemed supplied as of the dispatch
  date.
- EU: Union Customs Code arts. 255-262 (inward and outward processing: records and the rate of
  yield).
- No law mandates a document type; all of them need returns tied to the outward issue.

## Decision

### 1. The records (migration 0530, all tenant tables under forced RLS)

- `job_work_orders` (entity-scoped; the `set_entity_id` trigger takes the linked sales order's
  entity, else the caller's or the default): job worker (a party with the `supplier` role, 422
  `party_role_mismatch` otherwise), process, optional sales order, expected output (product,
  quantity + unit, which must convert to the product's unit), allowed loss %, the charge (amount,
  `per_unit` or `lump_sum`, currency: all together, 422 `charge_incomplete`), due date, status.
  Numbers come from the `job_work` series, `JW-{yy}-{seq:4}`. `job_work_order` is a record subject.
- `job_work_issues`: material sent: product, optional lot, quantity + unit, `issued_on`,
  `dispatch_ref` (the outward challan number), `goods_class` (`input` | `capital_goods`),
  `due_back_on`. From a lot, the lot loses the quantity through a stock movement
  `issue_job_work` (in the lot's unit), never beyond its free stock (422 `lot_insufficient`), and
  the issue copies the lot's unit cost and currency, so later edits to the lot don't move the
  output's cost.
- `job_work_receipts` (received on, the job worker's return document number and date, location,
  notes) with `job_work_receipt_lines` (`output` | `scrap` | `returned_material`, product,
  quantity + unit, batch, the lot it created, unit cost, `cost_incomplete`) and
  `job_work_consumptions` (receipt line → issue: quantity + unit and process loss as entered, and
  both again in the issue's unit).
- `job_work_order_bills`: the job worker's service bills linked to the order.

### 2. Issues and their open balance

Each issue's open balance is issued − Σ(settled + loss) over its consumptions, in the issue's
unit. A receipt that would take an issue below zero (the receipt's own lines counted together) is
refused with 422 `issue_balance_exceeded`. Writes take the order's row lock, so two receipts run
one after the other. Every receipt line names at least one issue: the law's records tie each
return to the outward issue.

### 3. Receipts and stock

- `output` lines receive the order's output product (422 `output_product_mismatch`) and always
  become a lot; `returned_material` lines receive the issue's product (422
  `returned_product_mismatch`), settle exactly their quantity (422 `returned_quantity_mismatch`),
  and become a lot when the material was sent from a lot; `scrap` lines become a lot only when
  the product is kept in stock (it has had a lot before).
- Lots are created by a job-work entry point in the stock service (`JobWorkStock`, appended to
  `stock_service.py`): `LotSource.job_work` (no goods receipt), the product's own unit, a `receipt`
  movement, the job worker as supplier, in the location given or else the warehouse the material
  was sent from (422 `location_required` when neither is known), of the order's entity.
- Status: the first issue moves a draft to `issued`; a receipt moves the order to
  `partly_received`, and to `completed` once the output received (in the order's output unit)
  reaches the expected quantity and every issue is settled (nothing still at the job worker);
  while material is open the order stays `partly_received`, which still takes receipts, so late
  scrap, returns or a recorded loss can settle it (and then complete it). Scrap or returned
  material alone leaves the status as it was until the output is in.

### 4. Cost

The output lot's unit cost = (cost of the consumed issue material, loss included, at the costs
copied from the issue lots + the job-work charge for that quantity) ÷ output quantity in the lot's
unit, rounded half-up to 4 decimals, in the order's currency (else the material's). The charge
for a quantity is the per-unit charge × quantity, or the lump sum's share of the expected output,
capped so the shares never add up to more than the lump sum (output above the expected quantity
carries no further charge).
Amounts in another currency convert with the existing FX helper (newest rate within 30 days). A
missing lot cost or rate leaves the cost null and sets `cost_incomplete`; nothing is guessed.
Returned material is costed at its material cost only; scrap carries no cost. Unit costs and the
charge are hidden from people who can't see purchase-order costs (ADR 0025).

### 5. The material balance

Per material (a product counted in one unit): sent, consumed into output, scrap, returned, loss,
open and loss % of what was sent; above `allowed_loss_pct` it is `warn` ("Loss 3.8% is above the
allowed 3%"). Totals are given only when every material shares one unit; materials in different
units are never added (the ticket's §11 stop is resolved by reporting each separately). Open
material is at the job worker, not lost.

### 6. Charges and bills

The job worker bills through the existing PO-less service vendor bill (ADR 0370) with the new
cost category `processing`. The order links bills (`POST/DELETE …/bills`): service bills from the
order's job worker, not cancelled. No purchase order is created. `BillAllocationSubject` gains
`job_work_order` and the allocation CHECK accepts it, but allocating a bill line to a job work
order needs a `job_work_order_id` on `vendor_bill_allocations` and vendor-bill service changes;
that is a follow-up, so until then the order keeps its own links.

### 7. Transitions

`draft → issued → in_process`, `partly_received → completed`, and `cancelled` from draft, issued
or in process (with a reason) only when no material is still at the job worker (409
`transition_not_allowed` names what is open). Completing by hand also needs every issue settled
(same 409), so a completed order never holds material it can no longer receive. `issued` by hand
needs an issue. Completed and cancelled are terminal. Lots issued must belong to the order's
entity (422 `lot_entity_mismatch`), and a bill of another entity is not found (404) when linking;
bills can't be linked to or unlinked from a cancelled order (409 `not_editable`). Only a draft's terms can change (409 `not_editable`).

### 8. Packs

`CountryPack.job_work_return_period(goods_class) -> int | None` (days) and
`CountryPack.job_work_documents() -> list[str]`; `_global` returns None and an empty list. With a
period, each issue gets `due_back_on = issued_on + period` and a `job_work.return_due` timer 30
days before and on the day: a notification (kind `expiry_reminder`) to members with
`trade:write` and an event while material is still open. India's values (365 days for inputs,
1095 for capital goods) and its challan belong to a pack ticket.

## Out of scope (follow-ups)

The ITC-04 export and the challan document (India pack, E07); supply straight from the job
worker's premises; moves from one job worker to another; costing roll-up into product cost (E09);
charging service-bill lines to a job work order through allocations.

## Amendment 1 (2026-12-11, #485)

- **A third goods class, `tools`** ("Moulds, dies, jigs, fixtures and tools"). The class
  `capital_goods` used to cover moulds, dies and jigs, so a pack giving capital goods a period
  would also put that deadline on a mould. India's CGST Act s.143(1)(a) and (4) exclude moulds and
  dies, jigs and fixtures, and tools from the one- and three-year limits, so they need their own
  class. The class is jurisdiction-neutral: each pack decides its period, and a pack without an
  entry for it returns None through the existing lookup. No service, timer or hook code changed.
- **India's values** (`app/packs/in_/job_work.py`): 365 days for `input`, 1095 for
  `capital_goods`, none for `tools`; `job_work_documents()` is `["JOB_WORK_CHALLAN"]`. The facts
  behind them (s.143 periods, the exclusion and the Commissioner's extension power, the r.55
  challan particulars, the r.45(3) ITC-04 period and due day, the r.138 inter-State e-way bill
  rule, s.143(5) waste and scrap) are pack parameters with official CBIC sources, each still to
  verify (verify register `IN-JOB-WORK-*`, `IN-ITC04`, `IN-EWB-JOB-WORK`). Extensions are
  published only; no per-issue extension is kept.
- **The challan type row**: migration 0913 seeds `JOB_WORK_CHALLAN` ("Job work challan",
  category `transport`, pack `IN`, `we_generate = false`), upload/attach only until the compose
  follow-up generates it. The generated-document CHECK lists are not extended.
- **Downgrade**: 0913 maps `tools` issues to `capital_goods` (rows stay, the class is coarser),
  restores the two-value CHECK, retypes stored challans to `OTHER` and removes the row.
- Still out of scope: the ITC-04 file (period register + pack file hook) and the generated r.55
  challan, both follow-up tickets.

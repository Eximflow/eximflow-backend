# EximFlow API plan: what the backend must add to serve every screen

*1 Dec 2026, kept current by `make api-coverage`. Maps the 322 screens in [SCREEN_INVENTORY.md](SCREEN_INVENTORY.md) to API endpoints and marks what exists.*

**Kept current by a script.** `make api-coverage` (`scripts/api_coverage.py`, ADR 0081) expands each Endpoint cell, compares it with the live OpenAPI built in-process, and rewrites the Status column and the totals (§17). CI fails when a row says `main` or `change` for a route that doesn't exist. Every route a row maps carries that row's screen ids in its OpenAPI `x-screens` extension.

**Status values in the tables:**

| Status | Meaning |
|---|---|
| `main` | Every endpoint of the row exists on main |
| `change` | Exists on main but needs new fields or behaviour (a person's call), or only some of the row's endpoints exist (the script lists the missing ones) |
| `new` | None of the row's endpoints exists |

Text in brackets after a status is a person's note; the script keeps it. Edit the Endpoint cell, never the generated `— missing:` list.

**Endpoint shorthand** (what the script understands): `GET/POST /x` is two endpoints; ` · ` separates items; `…/y` continues the cell's last full path; a lone `/y` after another item is its sibling; a bare `POST` reuses the previous path; `fields…` covers everything under it; `CRUD` is list, create, get, update, archive; `list/get/approve` names those operations (other words are `POST …/{id}/<verb>`); `+ /z` is an action or sub-resource of one record. Request bodies (` {to, reason}`), query strings and remarks in brackets are ignored.

Paths are under `/api/v1`. Phases match the screen inventory (C0–C7 core, P1, P2, AI).

---

## 0. Conventions every new endpoint follows

These already exist on main; new endpoints reuse them:
- cursor pagination (`?cursor=`)
- `group_by` + `show_empty` on lists that have a board view
- `ETag` / `If-Match` on mutable records (412 on conflict, 428 without a precondition)
- `Idempotency-Key` on creates
- RFC 9457 errors
- tenant RLS
- an audit row and a domain event on every write
- role permissions checked in the service

Rules added by this plan:
1. **Records are archived, not deleted.** `DELETE` sets `archived_at` and returns 409 if downstream records depend on it. Transactions are cancelled with `POST …/transitions {to: cancelled, reason}`.
2. **Document-type records** (quotation, proforma, invoice, PO, packing list, SI…) render through one document engine (§10). There is no per-resource PDF endpoint.
3. **Generic sub-resources** (history, files, comments, tasks, messages, exports) take `subject_type` + `subject_id`, so every record page gets them for free (§1).
4. **Path consistency** (ADR 0081 has the full rename list):
   - Sales-side routes live under `/orders/…` (`/orders/requirements`, `/orders/quotations`, `/orders/sales-orders`, `/orders/purchase-orders`, and `POST /orders/sales-orders/{id}/shipments`).
   - `/payments` means payments *received*; money paid out will be `/outgoing-payments`.
   - Collections are plural nouns in kebab-case (`/realisations`, `/check-runs`, `/freight-quotes`).
   - A path parameter is `{<resource>_id}` in the code (`{letter_of_credit_id}`, `{freight_quote_id}`); this plan writes `{id}`.
   - Actions are `POST …/{id}/<verb>` (`/issue-proforma`, `/draft-reply`, `/request-correction`, `/request-booking`); collection-wide actions are `POST /<collection>/<verb>` (`/freight-quotes/compare`).
5. **Every AI action has a manual twin** (ADR 0080). AI endpoints answer 409 `ai_feature_disabled` while their feature is off; the manual endpoints in the same section keep working.

---

## 1. Cross-cutting (shared patterns W, shell A, tasks C)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET /audit?subject_type=&subject_id=` | Record history with field-level old→new diffs; open to whoever may read the record (the workspace-wide log needs `audit:read`) | W-06, every History tab | C0 | main |
| `GET /activity` | Activity feed | HOM-01, HOM-03 | C0 | main |
| `GET /stream` | Live updates (SSE) | shell, approvals, notifications | C0 | main |
| `GET/PUT/DELETE /me/view-preferences/{page}` · `GET/PUT /view-preferences/{page}/team` | Remembered layout, grouping and filters per list (mine and the team default) | SHP-01, PTY-01, DOC-01 | C0 | main |
| `GET /search?q=&types=` | Search across records, including BL, container, SB and invoice numbers | SH-03, SH-04 | C0 (lookup) / P1 (page) | main |
| `GET /lookup?ref=` | Open a record by its number (EXP-0418, QT-26-114) | SH-03 | C0 | main |
| `GET/POST /files?subject_type=&subject_id=` · `POST /file-links` · `PATCH/DELETE /file-links/{id}` | Files on any record: list, upload, attach an existing document, relabel, remove (the document stays) | W-07 | C0 | main |
| `POST /exports` | Export a list (resource, filters, columns, CSV/XLSX) as a job | IMX-03, every list | C0 | main |
| `GET /exports/{id}` | Export status and signed download URL | IMX-01, IMX-03 | C0 | main |
| `GET /exports` | Export history | IMX-01 | C7 | main |
| `GET /notifications` | Notifications for me (cursor, unread filter) | SH-05 | C2 | main |
| `POST /notifications/{id}/read` · `POST /notifications/read-all` | Mark read | SH-05 | C2 | main |
| `GET/PUT /me/notification-preferences` | Channels per event type, daily digest | SH-07 | C2 | main |
| `GET /me/push-config` | Whether web push is on and the public VAPID key a browser subscribes with | SH-07 | C2 | main |
| `POST/DELETE /me/push-subscriptions` | Register or remove this browser for push notifications (own devices only; same endpoint again keeps its id) | SH-07 | C2 | main |
| `GET /me/channels` · `POST/DELETE /me/channels/whatsapp` · `POST /me/channels/whatsapp/verify` · `PUT /me/channels/whatsapp/preferences` | Owner channel on WhatsApp: link my own number with a one-time code (5 per hour, 10-minute code, 5 attempts), unlink, and choose which alerts arrive there and quiet hours (#124, ADR 0210 §7) | AI-15 | AG3 | main |
| `PATCH /me` | Profile: name, phone, time zone, language | SH-07 | C0 | main |
| `PUT /me/signature` | Upload signature image used on documents | SH-07 | C0 | main |
| `POST /support/requests` | Contact support: a message to the EximFlow team with the error reference (10 per member per hour) | ST-02, SH-05 | C0 | main |
| `POST /access-requests` | Ask for access: tell the workspace owners and admins the member could not open a page (notification only; one per page per 24 h) | ST-03 | C0 | main |
| `GET /tasks?assignee=&status=&due_before=&subject_type=&subject_id=` | My tasks, team tasks and a record's tasks | TSK-01, SHP-03k | C2 | main |
| `POST /tasks` · `GET/PATCH/DELETE /tasks/{id}` · `POST /tasks/{id}/restore` · `POST /tasks/{id}/checklist-items` · `PATCH/DELETE /tasks/{id}/checklist-items/{id}` | Tasks on any record: create, open, edit, archive, restore, checklist (shipment tasks go through the coordinator) | TSK-02, SHP-03k | C2 | main |
| `GET/POST /comments?subject_type=&subject_id=` · `PATCH/DELETE /comments/{id}` · `GET /comments/{id}/revisions` | Notes with @mentions; edit history | W-08 | P1 | main |
| `POST /interactions` · `GET /interactions?subject_type=&subject_id=&created_by=&kind=&from=&to=&contact_id=` · `GET/PATCH/DELETE /interactions/{id}` | Log a call, meeting or follow-up (optionally with a follow-up task); my calls across records; edit by the author within 7 days; archive | ENQ-05, INB-05 | C1 | main |
| `POST /{resource}/bulk` | Bulk archive, assign or set a field on selected ids | W-14 | P1 | new |
| `GET /calendar?from=&to=` | Deadlines across modules (cut-offs, LC, realisation, expiries) | CAL-01 | P1 | main (`/shipments/calendar` covers shipments only) |
| `GET/POST /calendar/holidays` · `DELETE /calendar/holidays/{id}` · `GET /calendar/business-days?country=&from=&days=` | Workspace holiday overrides (add a moon-sighted or local holiday, make a library holiday a working day) and N business days after a date | CAL-01, SET-01 | P1 | main |
| `GET/POST /playbooks` · `GET/PATCH/DELETE /playbooks/{id}` · `POST /shipments/{id}/playbooks/{pid}/apply` | Task templates | TSK-03, TSK-04 | P1 | change |

## 2. Access, workspace and settings (A, B, Q)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `POST /webhooks/clerk` | Sign-up provisions the workspace, users and memberships | ACC-01–04 | C0 | main |
| `POST /webhooks/owner-whatsapp` | Messages from members' own WhatsApp numbers: provider-signed, de-duplicated by message id, media copied to storage (#124) | — | AG3 | main |
| `GET /me` · `GET /workspace` · `PATCH /workspace` | Current user and company | SET-02, ONB-01 | C0 | main (company profile: legal and trade name, registered address, signatories, fiscal year, brand images) |
| `GET /workspace/brand` · `PUT /workspace/logo` · `PUT /workspace/letterhead` | Show and upload brand images | SET-02, TPL-02 | C0 | main |
| `GET /me/workspaces` | Workspace switcher | ACC-05 | P1 | main |
| `POST /workspaces` | Create a workspace for the signed-in person: screened, provisioned with its country pack, created in the sign-in provider (ADR 0457) | ACC-02, ACC-05 | C0 | main |
| `GET /me/nav-counts` | Sidebar and phone-bar counts of waiting work (pending approvals, unread inbox, my open tasks) | SH-01, SH-02 | C0 | main |
| `GET /workspace/members` · `PATCH /workspace/members/{id}` | Users, role, approval limit | SET-06 | C0 | main |
| `DELETE /workspace/members/{id}` | Remove a user | SET-06 | C0 | main |
| `GET/POST /workspace/invitations` · `DELETE /workspace/invitations/{id}` | Invite and revoke (through the AuthProvider port to Clerk) | SET-06, ONB-03, ACC-03 | C0 | main |
| `GET /invitations/{id}/preview` | Public accept-invitation page: workspace name, initial and country, role, inviter's first name, masked address, status and expiry (no auth; 30 per minute per IP) | ACC-03 | C0 | main |
| `GET /registration-types` · `GET /registrations` · `POST` · `GET/PATCH/DELETE /registrations/{id}` | IEC, GSTIN, AD codes, LUT, RCMC, AEO with expiry; validated by country pack (types per pack) | SET-03, ONB-01, CUS (LUT) | C0 | main |
| `GET /bank-accounts` · `POST` · `GET/PATCH/DELETE /bank-accounts/{id}` | Company bank accounts (current, EEFC, AD code); default for PI and invoices | SET-04, ONB-02 | C0 | main |
| `PATCH /bank-accounts/{id}` `bank_party_id` | The bank party behind a company account, for bank chases (#883) | SET-04 | C6 | main |
| `GET/POST /bank-accounts/{id}/charge-tariffs` · `DELETE …/{tariff_id}` | Agreed bank charges per company bank account, compared with charges on receipts (money at risk) | SET-04 | C7 | main |
| `PUT /bank-accounts/{bank_account_id}/refund-status` · `GET /refund-account-rules` | Refund account status per company bank account (IN: ICEGATE/PFMS); a not-validated account blocks the open IGST refund claims (#880) | SET-04 | C6 | main |
| `PUT /bank-accounts/{bank_account_id}/statement-rule` · `DELETE /bank-accounts/{bank_account_id}/statement-rule` · `POST /bank-accounts/{bank_account_id}/statement-rule/preview` | Statement column rule per company bank account: a bank's CSV export imports by its rule, preview before saving (#266) | RCP-02, SET-04 | C6 | main |
| `GET/POST /payments/{id}/charge-disputes` · `DELETE …/{dispute_id}` | The bank's answer to a bank-charge dispute (refunded/declined); resolves bank overcharges recovered or lost (money at risk) | RCP-01 | C7 | main |
| `GET/POST /locations` · `GET/PATCH/DELETE /locations/{id}` | Branches, plants, warehouses with address, time zone and their own registrations (`GET /registrations?location_id=`); orders reference ship-from, bill-from and ship-to locations (ADR 0130) | SET-05 | P1 | main |
| `GET/POST /entities` · `GET/PATCH/DELETE /entities/{id}` · `GET /entities/{id}/numbering-series` · `PUT /entities/{id}/numbering-series/{key}` · `GET /entities/group-summary` · `GET /entities/intercompany-links` | Legal entities in one workspace across countries: profile, country pack, base currency, own numbering; the default one mirrors the company profile; group summary without inter-company double counting (ADR 0130) | SET-18 | P1 | main |
| `GET/PUT /workspace/members/{id}/entities` | Limit a member to some entities (`X-Entity-Id` chooses the entity new records go to) | SET-06, SET-18 | P1 | main |
| `GET /roles` | Default roles and their permissions | SET-07 | C0 | main |
| `POST /roles` · `GET/PATCH/DELETE /roles/{id}` · `GET /permissions` | Custom roles: a named set of permissions plus fields to hide (cost, margin, supplier, bank) everywhere or per resource; assigned with `PATCH /workspace/members/{id} {custom_role_id}` (ADR 0145) | SET-07 | P1 | main |
| `GET /api-scopes` · `GET/POST /api-keys` · `GET/PATCH /api-keys/{id}` · `POST /api-keys/{id}/rotate` · `POST /api-keys/{id}/revoke` · `GET /api-keys/{id}/requests` | Workspace API keys: shown once, hashed, scoped per resource and read/write, expiry, rotation with overlap, IP allow-list, rate limit, audit of use; the public API is the `x-public` subset (`make openapi-public`, ADR 0146) | SET-19 | P1 | main |
| `GET /webhook-events` · `GET/POST /webhook-subscriptions` · `GET/PATCH/DELETE /webhook-subscriptions/{id}` · `POST /webhook-subscriptions/{id}/rotate-secret` · `POST /webhook-subscriptions/{id}/enable` · `POST /webhook-subscriptions/{id}/disable` · `POST /webhook-subscriptions/{id}/test` · `GET /webhook-subscriptions/{id}/deliveries` · `GET /webhook-deliveries/{id}` · `POST /webhook-deliveries/{id}/redeliver` | Outbound webhooks: signed deliveries through the outbox, delivery log, retries, redelivery, automatic disabling after repeated failures (ADR 0147) | SET-20 | P1 | main |
| `GET/PUT /settings/approval-limits` | Limits by role, margin floor, payment thresholds | SET-08, QUO-07 | C0 | main |
| `GET /numbering-series` · `PUT /numbering-series/{key}` · `GET …/preview` | Numbering | SET-09 | C0 | main |
| `GET/POST /payment-terms` · `GET/PATCH/DELETE /payment-terms/{id}` | Reusable structured payment terms (advance %, LC, days) | SET-10, QUO-02, SO-02a | C1 | main |
| `GET/PUT /settings/purchasing` | Matching tolerances, over-receipt allowance, default match type, lot expiry alerts (ADR 0141) | SET-01 | P1 | main |
| `GET/POST /master-lists/{kind}` · `PATCH/DELETE /master-lists/{kind}/{entry_id}` · `POST /master-lists/{kind}/{entry_id}/restore` | Custom units, package types, ports | SET-10 | P1 | main |
| `GET /places` | Place picker: UN/LOCODE locations and the workspace's own places in one list | SHP-02, SET-10 | P1 | main |
| `GET /country-packs` · `GET /country-packs/{code}` | Enabled packs and their effective-dated parameters (realisation period, rates) | SET-11 | C6 | main |
| `PUT /workspace/country-packs` | Enable destination packs | SET-11 | C6 | main |
| `GET /workspace/residency` · `GET /country-packs/{code}/residency` | Data-residency notes: each entity's country rules and suggested hosting cells next to the workspace cell; a country's notes before sign-up (read-only, ADR 0230) | ONB-02, SET-01 | C6 | main |
| `GET /billing` · `GET /billing/invoices` | Plan, seats, invoices | SET-16 | C0 | new (billing provider not chosen) |
| `GET /billing/credits` · `GET /billing/credits/status` · `GET /billing/credits/ledger` | AI credits (ADR 0702): balance and state, usage this month by feature and meter, the rate card, the ledger; status for every member | SET-16 | V1 | main |
| `POST /billing/credits/requests` · `GET /billing/credits/requests/{id}` | Ask the EximFlow team for more AI credits (one open request at a time; email to the support inbox) | SET-16 | V1 | main |
| `POST/GET/DELETE /workspace/deletion-request` | Delete the workspace, keeping statutory records (request, read, cancel during the grace period) | SET-17 | P1 | main |
| `GET/PUT /workspace/security` | Require two-factor sign-in for every member (owners/admins), enforced on every request from the session's claims (403 `two_factor_required`); 2FA enrolment, sessions and SSO (Clerk enterprise connections) stay in the sign-in provider (ADR 0119) | SET-15 | C0 | main |
| `GET /onboarding` | Onboarding progress: each step done when its data exists (company, registrations, bank, team, data import, channels, trade lanes), skipped, or pending; where the wizard resumes (ADR 0119) | ONB-01–07 | C0 | main |
| `POST /onboarding/steps/{step}/complete` · `POST /onboarding/steps/{step}/skip` | Confirm a step (its data must exist) or skip an optional one | ONB-01–06 | C0 | main |
| `POST /onboarding/checklist/dismiss` · `POST /onboarding/checklist/restore` | Hide or show the getting-started checklist for the signed-in person only (the checklist itself is on `GET /onboarding`, computed from real data) | ONB-08 | C0 | main |
| `POST /dev/workspaces` | Development and test only (404 elsewhere): a fresh workspace with a member and fake tokens for every role, optional demo seed, so parallel end-to-end suites never collide (ADR 0120) | — | C0 | main |
| `GET /workspace/access` | Whether EximFlow has put the workspace on hold (sign-up under review, paused, not approved), what happens next and whom to contact; works while every other route answers 403 `workspace_<hold>` (ADR 0704) | ST-04 | V1 | main |

## 3. Parties (D)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET/POST /parties` · `GET/PATCH/DELETE /parties/{id}` · `POST /parties/{id}/restore` | Party CRUD; `DELETE` archives (409 lists open work), admins restore | PTY-01–03 | C0 | main (`tax_ids` validated by the country pack, each with a status, invalid ones 422 with field errors, `?tax_id_status=` lists flagged ids (ADR 0119); default Incoterm, place and payment term; `group_by` board) |
| `…/addresses` · `…/contacts` (CRUD) | Addresses and contacts | PTY-03b/c, PTY-04/05 | C0 | main |
| `POST /parties/{id}/contacts/{id}/restore` | Restore an archived contact (admins, ADR 0074) | PTY-03b | C0 | main |
| `GET/POST /parties/{id}/bank-accounts` · `GET/PATCH/DELETE …/{bank_account_id}` | Party bank accounts | PTY-03d, PTY-06 | C0 | main |
| `POST /parties/{id}/bank-accounts/{bank_account_id}/verify` | Second-person verification (verifier ≠ editor; any change resets it) | PTY-07 | C0 | main |
| `GET /parties/{id}/summary` | Counts and totals: open orders, shipments in transit, receivables, last contact | PTY-03a, PTY-03g/h | C1 | main |
| `GET/POST /parties/{id}/document-requirements` · `PATCH/DELETE …/{rule_id}` | Per-buyer document rules feeding the shipment checklist | PTY-03f, PTY-08 | C2 | main |
| `POST /parties/{id}/merge {into_party_id}` | Merge duplicates and re-point records | PTY-09 | P1 | main |
| `GET/POST /parties/{id}/screenings` | A party's screening log; screen it now against the current lists (ADR 0235) | PTY-10, SCR-01 | P1 | main |
| `GET/POST /parties/{id}/credit-limits` · `PATCH …/{id}` · `GET /parties/{id}/exposure` | Credit limits and exposure check | PTY-11, SO-08 | P1 | main |
| `GET /parties/{id}/merge-preview?into_party_id=` · `POST /parties/{id}/merge {into_party_id}` | Preview, then merge duplicates: every reference re-pointed, redirect kept, verified bank accounts re-verified (ADR 0131) | PTY-09 | P1 | main |
| `GET/POST /parties/{id}/credit-limits` · `GET/PATCH/DELETE /parties/{id}/credit-limits/{id}` · `GET /parties/{id}/exposure` | Internal and credit-insurer limits; exposure (open orders + shipped-not-invoiced + unpaid invoices) in base currency (ADR 0132) | PTY-03e, PTY-11, SO-08 | P1 | main |
| `POST /orders/sales-orders/{id}/credit-approval {decision, note}` | Approve (and confirm) or refuse an order held over the credit limit; confirming over the limit answers 202 with the hold (ADR 0132) | SO-08 | P1 | main |
| `/commission-agreements` CRUD | Commission agreements with sales representatives (party role `agent`): scope, basis, rate or fixed amount, when earned; terms hidden without cost visibility (ADR 0411) | PTY-03l | P1 | main |
| `PUT /orders/sales-orders/{id}/agent {agent_id, commission_agreement_id?}` | Set the order's sales representative; the matching agreement is picked, or chosen when several match (ADR 0411) | SO-02a | P1 | main |
| `GET /commissions` · `GET /commissions/summary` · `POST /commissions/settle {accrual_ids}` | Commissions payable: what sales representatives earned on invoices or receipts, what is owed per representative, settled through one drafted payment out; amounts hidden without cost visibility (ADR 0411) | COM-01 | P1 | main |
| `GET/POST /parties/{id}/kyc-documents` · `GET/PATCH/DELETE /parties/{id}/kyc-documents/{id}` · `GET /kyc-documents?status=` | KYC files with expiry, status and reminders; the party's KYC status (ADR 0131) | PTY-03i, PTY-13 | P1 | main |
| `GET /parties/{id}/memory` · `POST /memory/{id}/confirm, /reject` | AI-learned facts | PTY-12 | AI | main |

## 4. Products and pricing (E)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET/POST /products` · `GET/PATCH/DELETE /products/{id}` · `POST /products/{id}/restore` | Product CRUD; `DELETE` archives (409 lists open work), admins restore | PRD-01–03a | C1 | main (customs description, technical name, CAS no. with check digit, grade, images as files on the product, variant lineage; `group_by` board by category, HS chapter, DG, origin) |
| `GET/PUT /products/{id}/dangerous-goods` | DG data | PRD-03d | C1 | main |
| `POST /products/{id}/duplicate` | Duplicate as a variant | PRD-03 | C1 | main |
| `GET /products/{id}/classifications` · `GET/PUT …/{country}` | National tariff codes (export and import), export policy and incentive rates per pack, effective-dated (`?date=`) | PRD-03b | C1 | main |
| `GET /products/{id}/hs-classification?country=` | Saved code, latest HS suggestion and decision history (off with `AI_HS_CLASSIFICATION_ENABLED`) | PRD-03b | C1 | main |
| `POST /products/{id}/hs-classification/runs` | Up to three tariff lines in force, or one question | PRD-03b | C1 | main |
| `POST /products/{id}/hs-classification/decisions` | Approve, correct or reject the suggested code | PRD-03b | C1 | main |
| `GET/PUT /products/{id}/units` | Unit conversions | PRD-03c | C1 | main |
| `GET/PUT/DELETE /products/{id}/bom` · `GET /products/{id}/bom/revisions` | Bill of materials (revisions, cycle check) | PRD-03 | C1 | main |
| `GET/POST /products/{id}/packings` · `GET/PATCH/DELETE …/{packing_id}` | Packing configurations (package type, inner packs, net/tare/gross, dimensions and CBM, per pallet, per container type); `DELETE` archives (409 while live price lists use it) | PRD-03c, PRD-04 | C1 | main |
| `GET /products/{id}/price-history` | Past quotation and order prices by buyer | PRD-03h | C1 | main |
| `GET /reference/hs` | WCO HS search | PRD-05 | C1 | main |
| `GET /reference/tariff/{country}?q=` | National tariff lines (ITC-HS 8, HTS 10, CN 8…) | PRD-05 | C1 | main |
| `GET /reference/tariff/{country}/lines?prefix=&on=` | National tariff lines in force on a date, under a code prefix (off with `AI_HS_CLASSIFICATION_ENABLED`) | PRD-05 | C1 | main |
| `GET/POST /products/{id}/specs` · `GET/PATCH/DELETE …/{spec_id}` | Specifications for CoA: per grade, versioned with effective dates (draft → in force → superseded); parameters with method, unit, limits, rounding rule, accepted answers | PRD-03e, PRD-06 | P1 | main |
| `GET/POST /products/{id}/suppliers` · `GET/PATCH/DELETE …/{product_supplier_id}` | Approved suppliers: their code, last price (hidden without cost visibility; newest purchase order wins), lead time, MOQ, approval, preferred | PRD-03g | P1 | main |
| `GET/POST /products/{id}/certificates` · `GET/PATCH/DELETE …/{certificate_id}` | Product certificates and SDS with expiry, status per type, reminders; valid ones count on shipment checklists that ask for them | PRD-03f | P1 | main |
| `GET/POST /products/{id}/export-controls` · `PATCH/DELETE …/{classification_id}` | Export-control classification per regime of the workspace's packs (ADR 0284): the code on the list or not listed (shown as the regime's not-listed code, e.g. EAR99), list version, method, evidence document, review date (`?review_due=true`: due within 30 days); one live classification per regime; `DELETE` archives | PRD-14 | P1 | main |
| `GET/POST /price-lists` · `GET/PATCH/DELETE /price-lists/{id}` · `POST /price-lists/{id}/restore` | Price lists: currency, Incoterm basis, validity, buyers and countries, status; `DELETE` archives, admins restore | PRL-01/02 | C1 | main |
| `PUT /price-lists/{id}/lines` | Replace lines (grid save) | PRL-02 | C1 | main |
| `POST /price-lists/{id}/bulk-update` · `POST /price-lists/{id}/clone` | Bulk price change, clone | PRL-03/04 | C1 | main |
| `GET /price-lists/lookup?product=&buyer=&date=&qty=` | Price to pre-fill a quotation line | QUO-02 | C1 | main |
| `GET /origin/agreements` · `GET/POST /products/{id}/origin-worksheets` · `GET/PATCH /origin-worksheets/{id}` · `POST /origin-worksheets/{id}/confirm` | FTA origin worksheets: bill of materials, EXW/FOB price and HS code checked against the agreement's product-specific rule (CTH, CTSH, CC, RVC, WO, CTH or RVC; de minimis, cumulation); pass/fail with reasons recomputed on every edit; a person confirms a pass, which locks it (edits create a new revision) (ADR 0287) | ORG-01 | P1 | main |

## 5. Sales (F)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET /orders/pipeline` | Enquiries, quotations and orders by stage with counts and value | SAL-01 | C1 | main |
| `/orders/requirements` CRUD + `/transitions` `/restore` | Enquiries | ENQ-01–04 | C1 | main |
| `POST /orders/requirements/{id}/draft-quotation` | Pre-filled quotation from history | ENQ-06 | C1/AI | main |
| `/lead-sources` CRUD · `POST /lead-sources/{id}/rotate-secret` | Lead sources: a signed intake URL per website form or marketplace, field map, default owner; leads become enquiries (the public `POST /lead-intake/{token}` serves no screen) | LEAD-01 | P2 | main |
| `/orders/quotations` CRUD + `/revise` `/accept` `/reject` `/transitions` `/restore` | Quotations | QUO-01/02/05/09 | C1 | main |
| `GET/PUT /orders/quotations/{id}/cost-sheet` | Cost elements, FX, incentives, margin | QUO-03 | C1 | main |
| `POST /costing/calculate` | Stateless Incoterm ladder (EXW → DDP) and reverse calculation | QUO-03 | C1 | main |
| `GET /orders/quotations/{id}/versions` | Revision chain | QUO-05 | C1 | main |
| `GET /orders/quotations/{id}/diff?against=` | Version diff | QUO-06 | P1 | new |
| `POST /orders/quotations/{id}/margin-approval {decision, note}` | Approve a margin below the floor (role-checked) | QUO-07 | C1 | main |
| `POST /orders/quotations/{id}/responses` | Buyer's counter-offer per line | QUO-08 | C1 | main |
| `/orders/sales-orders` CRUD + `/transitions` `/restore` | Sales orders | SO-01/02 | C1 | main |
| `POST /orders/sales-orders/{id}/amend {changes, reason}` · `GET …/versions` | Versioned amendments | SO-04, SO-02g | C1 | main |
| `POST /orders/sales-orders/{id}/lines/{line_id}/cancel {qty, reason}` | Cancel a line, or short-close | SO-05 | C1 | main |
| `GET /orders/sales-orders/{id}/fulfilment` | Ordered, shipped and balance per line | SO-02b, RPT-03 | C1 | main |
| `POST /orders/sales-orders/{id}/purchase-orders` | Split into supplier POs | SO-07 | C1 | main |
| `GET /orders/sales-orders/{id}/procurement` | Component demand and procurement coverage of one order | SO-07 | C1 | main |
| `POST /orders/sales-orders/{id}/shipments` | Create a shipment from selected lines and quantities | SO-06 | C2 | main |
| `GET /orders/sales-orders/{id}/requirements` | Documents required for the order | SO-02c | C2 | main |
| `POST /orders/sales-orders/{id}/issue-proforma` | Allocate the PI number | PI-01 | C1 | main |
| `GET /orders/quotations/{id}/incentive-rates` | Refund and incentive rates per line from the country pack's dated data (source, dates, verified flag); cost sheets take them with `source: pack`, unverified ones only when a person confirms (ADR 0138) | QUO-03 | P1 | main |
| `POST /orders/sales-orders/{id}/buyer-po` | Attach the buyer’s PO file and record its number and date on the sales order | SO-03 | P1 | main |
| `POST /orders/sales-orders/{id}/buyer-pos` | Capture the buyer's PO by hand; compared with the accepted quotation (ADR 0136) | SO-03, SO-02h | P1 | main |
| `GET /orders/sales-orders/{id}/buyer-pos` · `GET/PATCH /orders/sales-orders/{id}/buyer-pos/{id}` · `POST /orders/sales-orders/{id}/buyer-pos/{id}/decisions` | Buyer PO revisions with evidence and differences by severity; corrections; accept a difference or send it back (confirming the order waits for every decision) | SO-02h | P1 | main |
| `POST /orders/sales-orders/{id}/buyer-pos/extract {document_id}` | Read the buyer's PO document with AI, evidence on every value (Document reading) | SO-03, SO-02h | AI | main |
| `GET /samples` | Samples by status, buyer, enquiry; tracking number search (ADR 0137) | SMP-01 | P1 | main |
| `POST /samples` | Request a sample from an enquiry or a party | SMP-03 | P1 | main |
| `GET/PATCH/DELETE /samples/{id}` · `POST /samples/{id}/transitions` | Sample record: edit, cost (cost roles), archive while requested, prepare, cancel | SMP-02 | P1 | main |
| `POST /samples/{id}/dispatch` | Dispatch: courier, tracking number, date; feedback reminder | SMP-04 | P1 | main |
| `POST /samples/{id}/feedback` | The buyer's feedback: approved or rejected | SMP-05 | P1 | main |
| `POST /samples/{id}/convert-to-quotation` | Draft a quotation from an approved sample | SMP-02, QUO-02 | P1 | main |
| `POST /orders/sales-orders/{id}/intercompany-purchase-order` | The buying entity's purchase order for a sale to another of our entities, linked to it (ADR 0130) | SO-02, SO-02d, PO-02 | P1 | main |
| `GET /orders/sales-orders/{id}/export-control` | Each line's export-control status per regime of the seller's pack, with the decision on file (ADR 0284) | SO-02i | P1 | main |
| `PUT /orders/sales-orders/{id}/lines/{line_id}/export-control/{regime}` | Record a line's export-control decision: no licence needed with the reason, the covering licence, catch-all answers; overriding a "yes" needs `approvals:decide` (ADR 0284) | SO-02i | P1 | main |

## 6. Purchasing and stock (G)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `/orders/purchase-orders` CRUD + `/transitions` `/restore` | Supplier POs, acknowledgement and cargo-ready (PATCH) | PO-01/02/04 | C1 | main |
| `GET /purchasing/demand` · `POST /purchasing/demand/purchase-orders` · `POST /purchasing/demand/{id}/review` | Component demand from BOMs, suggestions net of stock and open POs, POs with per-order shares | PO-01 | C1 | main |
| `GET/POST /outgoing-payments` · `GET/PATCH …/{id}` · `POST …/{id}/transitions` | Advances and payments to suppliers: drafted → recorded → cancelled; recorded, never made (ADR 0122) | PO-02, PO-05 | C5 | main |
| `GET /orders/purchase-orders/{id}/requirements` | Import purchase orders: documents, licences and permits the destination's rule packs require, and its import declarations (ADR 0139) | PO-02 | P1 | main |
| `GET/POST /goods-receipts` · `GET/PATCH …/{id}` · `POST …/{id}/reverse` | Goods receipt: received, accepted and rejected per PO line, into a location or a container; reversal with a reason (ADR 0139) | GRN-01, PO-02 | P1 | main |
| `GET /stock` · `GET/POST /lots` · `GET/PATCH /lots/{id}` | Stock and lots | STK-01/02 | P1 | main |
| `POST /lots/{id}/allocations` · `DELETE …/{alloc_id}` | Allocate lots to orders or shipments | STK-03 | P1 | main |
| `GET /stock/fefo-suggestion` | Lots to allocate, first expired first out (ADR 0140) | STK-03 | P1 | main |
| `POST /lots/{id}/movements` | Issue, adjust or write off stock by hand (ADR 0140) | STK-02 | P1 | main |
| `/vendor-bills` CRUD + `/match` `/transitions` | Supplier bills against purchase orders, matched 2-way or 3-way within tolerances; payables (ADR 0141) | CST-01/02, PO-02 | P1 | main |
| `GET/POST /inspections` · `GET/PATCH …/{id}` | QC and inspection records against a spec version; results per parameter judged deterministically; complete, cancel, disposition | QC-01 | P1 | main |
| `GET/PATCH /inspections/{id}` | Certificate of analysis screen: spec vs results; the CoA itself is generated with `POST /documents/generate {type: COA, inspection_id}` (§10) | QC-02 | P1 | main |
| `GET/POST /purchasing/rfqs` · `GET/PATCH /purchasing/rfqs/{id}` · `POST /purchasing/rfqs/{id}/send` · `POST /purchasing/rfqs/{id}/quotes` · `POST /purchasing/rfqs/{id}/award` · `POST /purchasing/rfqs/{id}/transitions` | Supplier RFQs: send to suppliers (one approval each), record and replace quotes, award with an optional draft PO, cancel or close (#235; a request is cancelled, not deleted) | RFQ-01 | P2 | main |
| `GET /job-work-orders` | Job work orders by status and job worker (#301, ADR 0414) | JW-01 | P1 | main |
| `POST /job-work-orders` · `GET/PATCH /job-work-orders/{id}` · `POST /job-work-orders/{id}/issues` · `POST /job-work-orders/{id}/receipts` · `POST /job-work-orders/{id}/transitions` · `POST /job-work-orders/{id}/bills` · `DELETE /job-work-orders/{id}/bills/{bill_id}` | A job work order: material sent from lots (stock movement `issue_job_work`), receipts of processed goods, scrap and returned material settling the issues, lots with the job-work cost, the material balance with loss %, the job worker's service bills (#301, ADR 0414) | JW-02 | P1 | main |

## 7. Shipments (H)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET/POST /shipments` · `GET/PATCH /shipments/{id}` | Shipments, list views, file | SHP-01–03 | C2 | main (parties block: forwarder, CHA, freight terms, insurance responsibility, defaults from the Incoterm, ADR 0090; status tracks: `tracks`, `phase`, `?phase=&ops=&documents=&money=&regulatory=`, `group_by` per track, ADR 0071) |
| `POST /shipments/{id}/transitions` · `GET /shipments/{id}/track-changes` | Status changes with guards; status history | SHP-16, SHP-03m | C2 | main (`{track, to, reason}`, ADR 0071) |
| `GET /shipments/timeline` · `/calendar` · `/map` · `GET /shipments/{id}/timeline` | Views | SHP-01, SHP-03 | C2 | main |
| `/shipments/{id}/lines` CRUD | Cargo lines | SHP-03c, SHP-05 | C2 | main |
| `/shipments/{id}/bookings` list/create/patch + `/confirm` + `PUT …/cutoffs/{kind}` | Booking and cut-offs | SHP-03d, SHP-06/07 | C2 | main |
| `POST /shipments/{id}/bookings/{bid}/rollover {vessel, voyage, etd, reason}` | Roll-over, keeping history | SHP-08 | C2 | main |
| `POST /shipments/{id}/bookings/{bid}/cancel` | Cancel a booking | SHP-06 | C2 | main |
| `/shipments/{id}/containers` list/create/patch + `POST …/contents` | Containers and contents | SHP-03e, SHP-09/10 | C2 | main |
| `DELETE /shipments/{id}/containers/{cid}` · `PATCH/DELETE …/contents/{content_id}` | Remove a container, re-allocate cargo | SHP-09/10 | C2 | main |
| `GET /shipments/{id}/load-plan` | Container load plan: packages, weights and volumes per container against typical capacity, with warnings; `POST /documents/generate {type: CLP}` drafts the document (ADR 0356) | SHP-03e | C2 | main |
| `POST /shipments/{id}/containers/{cid}/vgm {method, weights, signatory}` | VGM calculation; creates the VGM declaration document | SHP-12 | C2 | main |
| `GET/PUT /shipments/{id}/packing-list` · `POST …/packing-list/finalize` | Package ranges, weights, CBM, marks, batches; totals; consistency with lines and containers; finalize drafts the PL document (ADR 0092) | SHP-11 | C2 | main |
| `GET/POST /shipments/{id}/transport-documents` · `GET/PATCH …/{tid}` | BL/AWB record | SHP-14 | C2 | main |
| `POST …/transport-documents/{tid}/approve-draft` · `/issue` · `/release` | BL draft → issued → released | SHP-14 | C2 | main |
| `/shipments/{id}/milestones` list/create/patch/delete | Milestones; each change of a time kept in `revisions` (ETA revisions, ADR 0090) | SHP-03h, SHP-15 | C2 | main |
| `GET /shipments/{id}/requirements` · `POST …/refresh` · `POST/DELETE …/{code}/waive` · `POST …/{code}/reference` | Required documents checklist (destination references, ADR 0285) | SHP-03f | C2 | main |
| `POST /shipments/{id}/requirements` · `PATCH …/{code}` | Add a manual requirement; set owner and due date | DOC-12 | C2 | main |
| `GET/POST /shipments/{id}/legalisations` · `PATCH/DELETE …/{job_id}` · `PATCH …/{job_id}/steps/{step_id}` | Legalisation jobs for shipment documents: ordered steps (chamber, ministry, embassy, apostille), dates, fees, needed-by reminder; default steps from the buyer's rules (ADR 0361) | DOC-15 | P1 | main |
| `GET /shipments/{id}/summary` | Header data across tracks: documents %, money, regulatory | SHP-03, SHP-03a | C2 | main |
| `GET/PUT /shipments/{id}/shipping-instructions` | Editable shipping instructions: master data plus a person's corrections (consignee, notify, B/L form, originals, freight payable at, LC clauses...), reset to master data, drafted and sent state; the SI document prints it (ADR 0353) | SHP-13 | C2 | main |
| `GET/PUT /shipments/{id}/dg-declaration` | Dangerous goods declaration: the products' current DG data per DG line with the person's additions (24-hour emergency contact, signatory, place, n.o.s. technical names, limited and net quantity, packing certificate), what is still missing, draft/final with a revision reason; the DGD prints it (ADR 0352) | SHP-20 | P1 | main |
| `POST /shipments/{id}/send-shipping-instructions` | Send the SI to the shipment's forwarder: its contact from master data, the current SI document attached, through `POST /messages` (the person's send is the approval, ADR 0096) | SHP-13 | C2 | main |
| `GET /tasks?subject_type=shipment&subject_id=` · `POST /tasks` · `PATCH /tasks/{id}` | Tasks on a shipment: the generic tasks (§1); `/shipments/{id}/tasks` was folded in (ADR 0081), writes still go through the coordinator | SHP-03k | C2 | main |
| `GET/POST /rule-packs` · `GET/PUT/DELETE /rule-packs/{id}` · `POST …/{id}/publish` · `GET …/{id}/versions` · `GET …/{id}/versions/{version_no}` · `POST /rule-packs/install-starter` · `POST /rule-packs/{id}/restore` · `POST /required-documents/preview` | Rule packs: required documents by product × destination × terms; versions | SET-12, ONB-06 | C2 | main |
| `GET /check-rules` · `PATCH /check-rules/{id}` · `POST /check-rules/install-starter` | Cross-document check rules | SET-12 | C2 | main |
| `POST /shipments/{id}/split` · `POST /shipments/merge` · `POST /shipments/{id}/duplicate` | Split, merge, clone | SHP-17, SHP-22 | P1 | change |
| `GET/POST /shipments/{id}/trips` · `PATCH …/{trip_id}` | Inland transport | SHP-03a, SHP-18 | P1 | main |
| `GET/POST /shipments/{id}/pre-alerts` · `PATCH/DELETE …/{pre_alert_id}` | Supplier pre-alerts on an import shipment | SHP-23 | P1 | main |
| `GET/POST /freight-quotes` · `GET/PUT /freight-quotes/{id}` · `POST …/{id}/confirm` · `POST …/{id}/select` · `POST …/{id}/request-booking` · `POST /freight-quotes/requests` · `POST /freight-quotes/compare` | Freight quotes for a shipment (`?shipment_id=`): request, enter by hand, compare landed cost, select → booking | SHP-19 | P1 | change |
| `POST /freight-quotes/{id}/parse-reply` | Read a forwarder's reply into the quote (AI; manual twin: `PUT /freight-quotes/{id}`) | SHP-19 | AI | main |
| `GET /shipments/{id}/tracking` · `GET/POST /shipments/{id}/tracking/subscriptions` · `DELETE …/{subscription_id}` · `POST /webhooks/tracking/{provider}` | Carrier tracking: events, positions, free time | SHP-03h | P2/AI | main |
| `GET /shipments/{id}/exceptions` · `GET …/{exception_id}` · `POST …/{exception_id}/choose` · `POST /shipments/{id}/exceptions/plan` | Recovery plans for a broken schedule (rolled container) | SHP-03h | P2/AI | main |
| `GET /exceptions` | Recovery plans across all shipments, with each shipment ref | AIA-07 | P2/AI | main |
| `POST /share-links` · `DELETE /share-links/{id}` | Read-only share link | SHP-21, POR-01 | P1 | change |
| `GET /public/shares/{token}` · `GET /public/shares/{token}/documents/{document_id}/download` | The public share page, no login (#222): the shared shipment and documents; download a shared document (signed URL, at most 5 minutes; only when the link allows downloads) | POR-01 | P1 | main |
| `POST/GET /shipments/{id}/drive-sync` · `PATCH /shipments/{id}/drive-sync/{sync_id}` | Save the shipment's final documents to the workspace's cloud drive (proposed in Approvals; keep in sync proposes each new final version); its folders, uploads and waiting saves (#332, ADR 0418) | SHP-03 | C3 | main |

## 8. Customs (J)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET/PUT /shipments/{id}/customs-job` | CHA, documents sent, charges | CUS-02 | C4 | main |
| `POST /shipments/{id}/customs-job/checklists` | Upload a CHA checklist version (a document) | CUS-03 | C4 | main |
| `POST /shipments/{id}/customs-job/checklists/{v}/decision {approve or return, corrections}` | Approve or return the checklist | CUS-03 | C4 | main |
| `POST /shipments/{id}/customs-job/checklists/{v}/correction-note {note?}` | Draft the correction note to the broker from a returned checklist's corrections, into Approvals (nothing is sent until approved; again returns the same approval) | CUS-03 | C4 | main |
| `POST /shipments/{id}/customs-job/checklists/{v}/comparison` | Compare the latest pending checklist version field by field (and item by item) with our records: match / blocking / worth a check / not read / nothing to compare with, rounds against version N-1; re-runnable, unchanged differences keep their decision; deterministic, no AI (#647, ADR 0720) | CUS-03 | C4 | main |
| `GET /shipments/{id}/customs-job/checklists/{v}/comparison` | The stored comparison with its summary and suggested corrections (empty while never compared) | CUS-03 | C4 | main |
| `POST /shipments/{id}/customs-job/checklists/{v}/findings/{finding_id}/decision {decision, note?}` | Decide a difference: ask the broker, the broker is right, or not important (`If-Match`); open blocking differences hold back approval | CUS-03 | C4 | main |
| `GET /customs-declarations?type=&status=&shipment=` | Register (shipping bills; later BoE and others) | CUS-01 | C4 | main |
| `GET /customs-declaration-types?country=&direction=` | Declaration types with the country pack's fields, shapes and event kinds (the form) | CUS-04, CUS-05, CUS-06 | C4 | main |
| `POST /customs-declarations` · `GET/PATCH /customs-declarations/{id}` · `POST …/transitions {to: cancelled, reason}` | Declaration record; the country pack validates its fields (SB: port, type, FOB FC/INR, rate, LUT/IGST, line scheme flags); cancel before clearance | CUS-04, CUS-06, CUS-07 | C4 / P1 / P2 | main |
| `POST /customs-declarations/{id}/events {kind: leo, egm, ooc or amendment; date; ref}` | LEO, EGM, out-of-charge | CUS-05 | C4 | main |
| `POST /customs-declarations/proposals {document_id}` | Propose the export declaration from the filed shipping bill's document (read or typed fields): a `create` body or an `update` with only the differing fields, each value's source field, what wasn't read, the pack's issues and the mismatches with the invoice (IGST refund flag); writes nothing, no AI (#648, ADR 0720) | CUS-04 | C4 | main |
| `POST /customs-declarations/{id}/duties/compute` · `GET /customs-declarations/{id}/duties` | Import declaration duty and tax by the pack's levy formula: each line's customs value on the pack's basis (freight and insurance added by value when the declared basis is lower), every levy in the pack's order, rounded half-up per line to minor units; duty payable and recoverable tax; `If-Match` on compute; 422 `customs_value_rule_missing`, `customs_value_addition_missing`, `levy_rate_missing`; 409 `declaration_not_import`, `declaration_locked` (#93, BM-114) | CUS-07 | P1 | main |
| `PUT /customs-declarations/{id}/duties/{line_id}/{levy_code} {amount, reason}` | Set one levy's amount on a line (an exemption or licence debit): stored as entered, audited with the reason, kept on every recompute (`If-Match`) | CUS-07 | P1 | main |

## 9. Letters of credit and bank (K)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET /letters-of-credit` · `GET /letters-of-credit/{id}` | Register and record | LC-01, LC-03 | C4 | main |
| `POST /letters-of-credit` | Create by hand (MT700-shaped fields) or from MT700 text | LC-02 | C4 | main |
| `POST /ai/read-swift` | Read an LC (MT700) or amendment (MT707) from a PDF or scan into SWIFT text to review; nothing is saved (Document reading) | LC-02, LC-05 | C4 | main |
| `POST /letters-of-credit/from-purchase-order/{id}` | Import LC application (we are the applicant) drafted from an import purchase order (ADR 0397) | LC-02 | C4 | main |
| `PATCH /letters-of-credit/{id}` · `POST …/transitions {to: closed, cancelled or expired}` | Edit terms, review moves, close | LC-03a | C4 | main |
| `/letters-of-credit/{id}/amendments` list/create + accept/reject | Amendments | LC-03d, LC-05 | C4 | main |
| `GET/PUT /letters-of-credit/{id}/scrutiny` | Clause-by-clause decision and comment | LC-03c, LC-04 | C4 | main |
| `POST /letters-of-credit/{id}/clause-review` | AI review of the 46A/47A clauses against the order and shipment (`lc_clause_review`, Document check): each finding quotes its clause verbatim and is an open AI suggestion on the LC; the scrutiny checklist is unchanged; 409 `ai_feature_disabled` with AI off (#200) | LC-03b | C4 | main |
| `POST /letters-of-credit/{id}/links` · `DELETE /letters-of-credit/{id}/links/{id}` | Link to sales orders and shipments (unlink archives the link) | LC-06 | C4 | main |
| `GET /letters-of-credit/{id}/utilisation` | Drawings, balance, tolerance | LC-03e | C4 | main |
| `GET/POST /orders/sales-orders/{id}/lc-terms-sheets` · `GET/PATCH /orders/sales-orders/{id}/lc-terms-sheets/{id}` · `POST /orders/sales-orders/{id}/lc-terms-sheets/{id}/mark-sent` | LC terms sheet before the LC is opened: the clauses we can comply with, from the order, rule packs and UCP 600 defaults, generated through compose (ADR 0137) | LC-07 | P1 | main |
| `GET /letters-of-credit/{id}/terms-sheet-comparison` | A received LC compared with the terms sheet; deviations are also flagged in scrutiny | LC-03c | P1 | main |
| `GET/POST /bank-submissions` · `GET/PATCH /bank-submissions/{id}` · `POST …/transitions` | Bills under LC, D/P, D/A or direct; FBN; status | BNK-01, BNK-02, LC-03f | C4 | main |
| `GET/POST /letters-of-credit/{id}/presentations-received` · `GET/PATCH /lc-presentations-received/{id}` · `POST /lc-presentations-received/{id}/decide` · `POST /lc-presentations-received/{id}/payable` · `POST /lc-presentations-received/{id}/cancel` | Import LC: supplier presentations our bank notifies, discrepancies accepted (never-automatic approval) or refused, the maturity payable (ADR 0397 §9) | LC-03f | C4 | main |
| `POST /bank-submissions/{id}/discrepancies` · `PATCH …/{did}` | Bank discrepancies and resolution | BNK-03 | C4 | main |
| `POST /bank-submissions/{id}/acceptance {date, maturity, ref}` | Acceptance and maturity | BNK-04 | C4 | main |
| `/bank-facilities` CRUD · `POST /bank-facilities/{id}/drawdowns` · `POST /bank-facilities/{id}/drawdowns/{drawdown_id}/repay` | Packing credit, PCFC, discounting | BNK-05 | P2 | main |
| `GET/POST /bank-guarantees` · `GET/PATCH /bank-guarantees/{id}` · `POST /bank-guarantees/{id}/events` · `POST /bank-guarantees/{id}/transitions` | Bank guarantees and standby LCs: issued and received, expiry and claim alerts, reductions, claims, release | BNK-06, BNK-07 | P2 | main |

## 10. Documents and templates (I, U)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET /document-types` · `GET /canonical-fields` | Catalogues | DOC-02/03 | C2 | main |
| `GET/POST /documents` · `GET /documents/{id}` · `…/download` · `…/pages/{n}.png` · `…/render` | Upload, list, view | DOC-01/02/05 | C2 | main |
| `GET/PATCH /documents/{id}/fields…` · `POST …/confirm` | Key fields entered or confirmed by hand | DOC-05 | C2 | main |
| `PATCH /documents/{id}` · `DELETE /documents/{id}` | Edit metadata (type, number, date, issuer, links); archive | DOC-02, DOC-05 | C2 | main |
| `POST /documents` with any `subject_type/subject_id` | Attach to parties, products, LCs and invoices, not only shipment/SO/PO | W-07, PTY-03i | C0 | main |
| `POST /documents/{id}/review` | Mark reviewed | DOC-05 | C2 | main |
| `POST /documents/generate {type, subject, template, language}` · `GET /generated-documents` · `GET /generated-documents/{id}` · `GET …/{id}/export` | Create a generated document from record data (the core set incl. beneficiary certificate and shipment advice, pack declarations, in the buyer's or a chosen language; ADR 0124); list and download them | DOC-03, every PRN-* | C1 (quote, PI, PO) / C2 (PL, SI, VGM) / C3 (rest) | change |
| `GET/PUT /documents/{id}/data` | Data and logged overrides behind the editor | DOC-04 | C3 | main |
| `POST /documents/generate/preview` · `GET /generated-documents/{id}/html` | Live HTML preview (before and after generating) | DOC-04, QUO-04, PI-02, PO-03 | C1 | main (per-document `GET /documents/{id}/preview` not needed) |
| `POST /documents/{id}/finalize` · `POST /documents/{id}/revise {reason}` | Lock; new version | DOC-06/07 | C3 | main (a person finalises here; drafts proposed by Document drafting still go through Approvals) |
| `GET /documents/{id}/versions` · `GET …/diff?against=` | Version history and diff | DOC-08 | C3 | main |
| `POST/GET/DELETE /company/signatories/{signatory_id}/signing-certificate` · `POST /documents/{id}/finalize {sign}` · `GET /documents/{id}/signatures` | A signatory's signing certificate (PKCS#12, stored encrypted); sign the finalised PDF (PAdES) on finalise; report a document's signatures (ADR 0362) | DOC-06 | C3 | main |
| `GET /shipments/{id}/consistency` | Field-by-field matrix across invoice, PL, BL, LC and export declaration: each cell's value, source document/version or record, mismatch flags with severity and the recorded discrepancy to decide | DOC-09 | C3 | main (computed live from the check engine's matrix, nothing stored; ADR 0125) |
| `POST /shipments/{id}/check-runs` · `POST /check-runs` · `GET /check-runs/{id}` · `GET /discrepancies` · `GET /discrepancies/{id}` · `POST …/{id}/accept` · `POST …/{id}/dismiss` · `POST …/{id}/request-correction` | Document check by hand: run the checks, decide each finding, request a correction | DOC-09, SHP-03f | C2 | main |
| `GET/POST /shipments/{id}/origin-certificates` · `PATCH …/{certificate_id}` · `POST /shipments/{id}/origin-certificates/{certificate_id}/transitions` · `GET /shipments/{id}/origin-forms` | Certificates of origin on a shipment: non-preferential or preferential (agreement, criteria), lines with origin, applied → issued (number, date, the uploaded `COO_CERT`) or rejected/cancelled; forms from the exporting country's pack; the CoO data sheet prints the latest one; an issued one satisfies the `COO` requirement (ADR 0359) | DOC-14, PRN-12 | C3 | main |
| `POST /shipments/{id}/ai-check` | Document check with AI review: name/address analysis and correction drafts into Approvals | DOC-13 | AI | main |
| `/document-sets` CRUD + `POST …/{id}/merge` · `POST …/{id}/send` | Bundle and merge PDFs; send the merged set as a message (#285) | DOC-10 | P1 | main |
| `/document-sets` CRUD + `POST …/{id}/merge` | Bundle and merge PDFs | DOC-10 | P1 | main |
| `POST /generated-documents/{id}/reissue` | Reissue an out-of-date document from today's master data, same lineage (#681) | DOC-03 | P1 | main |
| `POST /document-sets/{id}/reissue` | Reissue every out-of-date document of a set and swap the items (#681) | DOC-10, DOC-12 | P1 | main |
| `/courier-dispatches` CRUD | Courier dispatches of original documents: courier, AWB, contents, recipient; prepared → sent → delivered or returned, stamps the dates; tracking link from a static template (#300, ADR 0357) | DOC-11 | P1 | main |
| `GET/POST /document-templates` · `GET/PATCH/DELETE /document-templates/{id}` · `POST /document-templates/{id}/restore` · `GET /document-templates/builtin` · `POST /document-templates/preview` | Letterhead, defaults, declarations per document type and language | TPL-01/02 | C1 | main |
| `POST /document-templates/from-sample` | Draft an inactive designer template from an uploaded sample (PDF, scan, Word, Excel) with AI; unmapped values listed (#662) | TPL-01/04 | C1 | main |
| `GET /document-templates/from-sample/{template_sample_run_id}` | A template drafted from a sample, with what it could not map and the fields added by default (#662) | TPL-01/04 | C1 | main |
| `GET /document-templates/layout-schema` | Block kinds, allowed values and default labels for the template designer (#333: layouts stored as data) | TPL-04 | C1 | main |
| `/templates/{doc_type}/variants` CRUD | Per-buyer variants | TPL-03 | P1 | change — missing: `GET /templates/{id}/variants/{id}` |
| `POST /documents/{id}/extract` · `GET …/extraction` · `/extraction/thresholds…` | AI reading (manual twin: `PATCH /documents/{id}/fields/{key}`) | DOC-13 | AI | main |
| `POST /documents/import-from-drive` | Store a file picked on the connected drive as a document (downloaded server-side, scanned and size-capped like any upload; #332, ADR 0418) | DOC-01 | C3 | main |

## 11. Money (L)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET /payments/summary` | Overview numbers | PAY-01 | C5 | main |
| `GET/POST /invoices` · `GET /invoices/{id}` | Invoices | INV-01/02 | C5 | main |
| `PATCH /invoices/{id}` · `POST /invoices/{id}/finalize` · `POST /invoices/{id}/transitions {cancel}` | Edit draft, lock, cancel | INV-02 | C5 | main |
| `GET /invoices/{id}/tax-treatments` · `PUT /invoices/{id}/e-invoice` | Tax treatments of the seller's pack and the default; record the e-invoice reference (ADR 0281) | INV-02 | C5 | main |
| `GET /gov-files/kinds` · `POST /gov-files/generate` · `POST /gov-files/import` · `GET /gov-files/runs` | Government data files: kinds the entities' packs declare, draft a portal upload file from invoices or shipments, read the portal's response back to record references (ADR 0396; never submitted) | INV-02, SHP-03f | C5 | main |
| `GET/POST /invoices/{id}/notes` · `PATCH …/{note_id}` | Credit and debit notes | INV-03 | C5 | main |
| `GET/POST /payments` · `GET /payments/{id}` | Payments received | RCP-01/02 | C5 | main |
| `GET /payments/{id}/suggestions` · `POST /payments/{id}/allocate` | Allocation, including suggested matches | RCP-03 | C5 | main |
| `DELETE /payments/{id}/allocations/{aid}` | Undo an allocation | RCP-03 | C5 | main |
| `POST /payments/statements` | Upload a bank statement (CSV, MT940, CAMT.053); the file and every line are kept as a bank statement (`statement_id`) | RCP-02 | C5 | main |
| `GET /bank-statements` · `GET /bank-statements/{id}` | Kept bank statements with reconciliation status and lines (ADR 0374) | RCP-02 | C5 | main |
| `GET /bank-statements/{id}/lines/{line_id}/suggestions` · `POST …/match` · `POST …/ignore` · `POST …/unmatch` | Suggest and confirm a debit against a recorded payment out; ignore a line with a reason; undo (ADR 0374) | RCP-02 | C5 | main |
| `GET /payments/ageing?group_by=buyer&currency=` | Ageing buckets in FC and base | AGE-01, RPT-06 | C5 | main |
| `GET /reminders` · `POST /invoices/{id}/reminders` | Due and overdue list; create a reminder | REM-01 | C5 | main |
| `GET/PUT /payments/settings` | Bank charges tolerance, reminder ladder | SET (money) | C5 | main |
| `GET/POST /fx-rates` · `PATCH/DELETE /fx-rates/{id}` | Exchange rates | FX-01 | C5 | main |
| `POST /payments/{id}/advances` · `GET /advances` · `GET /advances/{id}` · `POST /advances/{id}/apply` · `DELETE /advances/{id}/applications/{aid}` · `POST /advances/{id}/release` | Advances against orders: hold a receipt for an order (or its PI), apply to its invoices, undo, release (ADR 0121) | RCP-03, SO-02f | C5 | main |
| `GET /orders/sales-orders/{id}/money` | An order's money: invoiced, advances received, applied and remaining, what is owed | SO-02f | C5 | main |
| `GET /parties/{id}/statement` | A buyer's statement of account per currency, advances included | PTY-03h | C5 | main |
| `GET /payments/realised-fx` | Realised FX gain or loss per allocation, summed by month, buyer, shipment, invoice or receipt (ADR 0123) | FX-01, INV-02, PAY-01, RCP-01 | C5 | main |
| `/fx-contracts` CRUD + `/utilise` `/rollover` `/cancel` · `DELETE /fx-contracts/{id}/utilisations/{uid}` | Forward contracts; utilise against a receipt, roll over, undo a utilisation | FX-02 | P1 | main |
| `/vendor-bills` CRUD + `PUT /vendor-bills/{id}/lines/{id}/allocations` | Costs and vendor bills: goods and service bills, a service line charged to shipments and sales orders (ADR 0370) | CST-01/02 | P1 | main |
| `GET /vendor-bills` · `POST /vendor-bills` · `PUT /vendor-bills/{id}/lines/{id}/allocations` | A shipment's cost bills: service bills charged to it (`?shipment_id=`), recorded and allocated from its money tab (ADR 0370) | SHP-03i | P1 | main |
| `GET /shipments/{id}/costs` | Costed (cost sheet) vs actual (allocated bills) per cost category in base currency, hidden without cost visibility (ADR 0371) | SHP-03i, CST-01 | P1 | main |
| `GET /shipments/{id}/margin` | Profit: revenue, costs, bank charges, realised FX and incentives, costed vs actual in base currency, provisional flag (ADR 0371) | MRG-01, SHP-03i | P1 | main |
| `GET /shipments/{id}/landed-cost` | Landed cost of an import shipment per line, spread by `basis` value, gross weight (kg) or quantity so lines tie exactly: goods value + duty + non-recoverable tax + chosen freight quote + insurance + broker/port charges in base currency; recoverable import tax apart; `missing`, `unconverted`, `flags`; `finance:read`, 403 `costs_hidden`, 409 `landed_cost_not_import`, 422 `landed_cost_basis_missing` (#103, BM-119) | SHP-23 | P1 | main |
| `GET /orders/sales-orders/{sales_order_id}/margin` | Profit of a sales order: its shipments' margins plus order-level items (ADR 0371) | MRG-01, SO-02f | P1 | main |

## 12. Realisation, incentives and licences (M)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET /realisations` · `POST /realisations/{id}/stages` | Register; record stages (FIRA, e-BRC) | RLS-01, RLS-04 | C6 | main |
| `GET/POST /irms` · `GET /irms/{id}` · `POST /irms/{id}/allocations` · `DELETE /irms/{id}/allocations/{aid}` | Inward remittances and mapping to SB/invoices; undo a mapping | RLS-02/03 | C6 | main |
| `POST /ebrcs/import` · `GET /ebrcs` | Upload the DGFT e-BRC file; imported certificates and their match | RLS-04 | C6 | main |
| `GET/POST /realisation-requests` · `PATCH …/{id}` · `POST …/{realisation_request_id}/letter` · `POST …/{realisation_request_id}/send` | Extension, write-off and reduction requests; draft the letter to the bank (document engine, type `REALISATION_REQUEST`) and send it by email after approval; the request becomes `sent` on delivery (#291) | RLS-05 | P1 | main |
| `GET /export-proceeds` · `GET /export-proceeds/{declaration_id}` | Export proceeds countdown per shipping bill: realisation chain, due date and basis, risk band (ok, due soon, overdue, caution list), next action and prefilled extension / write-off drafts for `POST /realisation-requests`; read-only (#865) | RLS-01 | P1 | main |
| `PUT/GET /export-proceeds/{declaration_id}/bank-confirmation` | The bank's own view of a shipping bill (shows open / closed), recorded by a person; differences flagged on the countdown (#884) | RLS-01 | P1 | main |
| `GET/POST /incentives` · `GET/PATCH /incentives/{id}` | RoDTEP, drawback, IGST refund claims; a filed shipping bill opens them and fills `claimed_amount` (`claimed_amount_source` person/declaration, #703) | INC-01/02 | C6 | main |
| `POST /tax-returns/uploads` · `GET /tax-returns/uploads` · `GET /tax-returns/uploads/{upload_id}/lines` · `GET /tax-returns/checks` | IGST refund pre-check: GSTR-1 Table 6A uploaded per GSTIN and period (versioned), matched field by field to the open IGST refund claims' shipping bills (#864; never filed) | INC-04 | C6 | main |
| `GET/POST /scrips` · `GET/PATCH /scrips/{id}` · `POST /scrips/{id}/utilise` · `POST /scrips/{id}/transfer` · `DELETE /scrips/{id}/movements/{movement_id}` | Duty-credit scrips (RoDTEP/RoSCTL e-scrips): register, use against imports, transfer, reverse an entry (ADR 0377) | INC-03 | P1 | main |
| `GET /scrips/sales` · `GET /scrips/summary` · `POST /scrips/{id}/movements/{movement_id}/receipts` · `DELETE /scrips/{id}/movements/{movement_id}/receipts/{receipt_id}` | Scrip sales: payment due, money received matched to receipts, unpaid sales, register report with average discount (#868) | INC-03 | P1 | main |
| `GET /tax-refunds/schemes` · `POST /tax-refunds/calculate` · `GET/POST /tax-refunds/claims` · `GET/PATCH /tax-refunds/claims/{id}` · `POST /tax-refunds/claims/{id}/events` · `DELETE /tax-refunds/claims/{id}/events/{event_id}` | Unutilised ITC refunds (GST RFD-01): zero-rated and inverted-duty calculator with the working, claim register with stages, amounts and reply deadlines (#867) | INC-05 | P1 | main |
| `/licences` CRUD + `GET/POST /licences/{id}/links` | AA/EPCG entitlements, obligations, links to SB/BoE lines | LIC-01–03 | P1 | main |
| `POST /licences/{id}/links/from-declaration` · `POST /licences/{id}/transitions` | Link lines of a filed customs declaration (same currency, `declaration` source); record the closing application and the authority's closing (ADR 0376); the read carries `next_due` and `closing_due_on` for the compliance calendar | LIC-02, LIC-03 | P1 | main |
| `GET/POST /export-licences` | Export licence register (ADR 0284): holder entity, regime, authority, number, kind (individual, global, general such as an OGEL or GAET), validity, value and quantity caps with balances, status (valid, expired, exhausted, not yet valid); filters `regime`, `valid_on`, `q` | ECL-01 | P1 | main |
| `GET/PATCH/DELETE /export-licences/{id}` · `GET/POST …/end-user-statements` · `DELETE …/{statement_id}` | One export licence: countries, end users, items, document, drawdowns (used changes only through drawdowns); signed end-user statements kept with it; `DELETE` archives (409 while drawdowns stand) | ECL-02 | P1 | main |
| `POST /export-licences/{id}/drawdowns` · `POST /export-licences/{id}/drawdowns/{drawdown_id}/reverse` | Drawdowns by hand (ADR 0455 §5): record what a shipment used (value in the licence currency, quantity in its unit, a note); give a drawdown back (approvers, with a reason), the customs declaration unchanged | ECL-02 | P1 | main |
| `GET /compliance/calendar` | Renewals and obligations due | CMP-01 | P1 | main |

## 13. Messages and inbox (N)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET /inbox/threads` · `GET /inbox/threads/{id}` · `POST …/link` · `GET /inbox/messages/{id}/body` | Inbox | INB-01–03 | C3 | main |
| `PATCH /inbox/threads/{id}` | Assign, archive, mark read | INB-01 | C3 | main |
| `POST /messages` | Send email or WhatsApp from any record: contacts, template, attachments, `send_at`. Goes through the outbox; a person sending counts as approval | MSG-01 | C3 | main (the sender's send is the approval, ADR 0096) |
| `GET /messages?subject_type=&subject_id=` | Communication log per record | SHP-03l, PTY-03j | C3 | main |
| `POST /inbox/threads/{id}/replies` | Reply by hand (the manual twin of `POST …/draft-reply`) | INB-04 | C3 | main |
| `POST /inbox/messages/{id}/attachments/{aid}/save {subject}` | Save an attachment as a document on a record | INB-02 | C3 | main |
| `GET/POST /message-templates` · `GET /message-templates/merge-fields` · `GET/PATCH/DELETE /message-templates/{id}` · `POST /message-templates/{id}/render {subject}` | Message templates with merge fields | MSG-02 | C3 | main |
| `POST /outbox/{id}/undo` | Undo window | MSG-01 | C3 | main |
| `POST /outbox/{id}/report-wrong` | Report an automatic action as wrong; a critical reason lowers its policy to always ask (ADR 0210 §5.3, ADR 0459) | AI-02, AI-03 | AI | main |

## 14. Home, reports, data (C, O, P)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `GET /operations/summary` | Cut-offs today, at-risk shipments, tasks due, pending documents, deadlines, receivables | HOM-01/02 | C2 | main |
| `GET /dashboards/owner` | Owner dashboard: order book, cash, overdue, proceeds deadlines, shipments at risk, approvals, alerts, turnover, top buyers, incentives pending, pipeline, attention (ADR 0123) | HOM-04 | C7 | main |
| `GET /dashboards/owner/profit` | Profit of the shipments invoiced in the period, best and worst (from the per-shipment margin) | HOM-04 | C7 | main |
| `GET /money-at-risk` · `POST /money-at-risk/refresh` · `POST /money-at-risk/{key}/draft` | Money about to be lost or left unclaimed, per record, with totals and the recovered figure (ADR 0701) | HOM-04 | C7 | main |
| `GET /money-at-risk/government` | Owed by the government: refunds, drawback, incentives and unused scrips per programme with days waiting and next action (view over money at risk) | HOM-04 | C7 | main |
| `GET /alerts` · `GET /alerts/count` · `POST/DELETE /alerts/{key}/snooze` · `PUT /alerts/{key}/assignee` | One list of what needs attention, per record: severity, due date, snooze, assign (ADR 0700) | HOM-04, HOM-01 | C7 | main |
| `GET /reports` | Report catalogue | RPT-01 | C7 | main |
| `GET /reports/{key}?filters&group_by&cursor` | Report data: order-book, shipment-register, pending-documents, ageing, realisation, incentives, export-register (C7); lc, sales, margin, freight, licences (P1) | RPT-02–14 | C7 / P1 | main |
| `POST /reports/ask {question}` | A question answered as a catalogue report with its filters (no data, no SQL; ADR 0456) | RPT-01, RPT-02 | AG2 | main |
| `POST /reports/{key}/summary {query}` | AI highlights on a report result: 3-5 lines, each with its rows and figure; numbers come from code (#107) | RPT-02–14 | AG2 | main (planned) |
| `POST /exports {report: key}` | Report to XLSX/CSV/PDF (`{report, filters, group_by, sort, format}`, ADR 0111) | RPT-02 | C7 | main |
| `/saved-views` CRUD | Saved report views | RPT-02 | C7 | main (reuse with `page=report:<key>`) |
| `/dashboards` CRUD · `POST /dashboards/{id}/restore` | Saved dashboards: sets of report widgets, personal or team, one team default (ADR 0392) | RPT-01, RPT-15 | C7 | main |
| `/report-schedules` CRUD · `POST /report-schedules/{id}/pause` · `POST /report-schedules/{id}/resume` · `POST /report-schedules/{id}/restore` · `POST /report-schedules/{id}/send-now` · `GET /report-schedules/{id}/runs` | Scheduled email: definitions, cadence, pause/resume, archive/restore; outside recipients approved once (ADR 0393) | RPT-15 | P1 | main |
| `GET/POST /imports` · `GET /imports/{id}` · `POST /imports/{id}/confirm-mapping` · `POST /imports/{id}/confirm` | Import wizard: upload, map columns (rows are checked, nothing created), confirm (valid rows created; repeating it creates nothing) | IMX-02 | C0 | main (kinds: parties, products, contacts, price lists, open orders, open shipments, open invoices, open realisation entries, open LCs; ADR 0106, 0112) |
| `GET /imports/{id}/rows?status=invalid` · `PATCH /imports/{id}/rows/{n}` | Fix invalid rows in the UI (per-field errors; `If-Match` on the row) | IMX-02 | C0 | main |
| `GET /imports/templates/{kind}` | Download an import template (XLSX, CSV; JSON field list for the map step) | IMX-02 | C0 | main |
| `GET/POST /onboarding-imports` · `GET /onboarding-imports/{id}` · `POST /onboarding-imports/{id}/close` | Import from old documents: start a batch (`Idempotency-Key`), list newest first, file and proposal counts with the AI switch, close it (`If-Match`; refused while files are read) (#682, ADR 0724) | IMX-05 | C0 | main |
| `GET/POST /onboarding-imports/{id}/files` · `GET /onboarding-imports/{id}/files/{file_id}/content` | Upload old files (PDF, images, Excel/CSV, Tally XML; scanned, classified, queued for reading; a bad file fails alone), follow each file, download one as an attachment (#682, ADR 0724) | IMX-05 | C0 | main |
| `GET /onboarding-imports/{id}/template-candidates` | Documents of the import that look like templates: per kind the customer issues (invoice, proforma, packing list, quotation, certificate of origin) found at least twice among read PDFs of 1-5 pages, the file with most proposals to hand to template from a sample; rules over stored metadata, no model (#692, ADR 0724) | IMX-05 | C0 | main |
| `POST /workspace/exports` · `GET /workspace/data-requests` · `GET /workspace/data-requests/{id}` | Full workspace export (owner only): request it, follow it, download the archive | IMX-04 | P1 | main |
| `GET /onboarding-imports/{id}/proposals` · `GET/PATCH /onboarding-imports/{id}/proposals/{proposal_id}` · `POST /onboarding-imports/{id}/proposals/{proposal_id}/accept` · `POST /onboarding-imports/{id}/proposals/{proposal_id}/reject` · `POST /onboarding-imports/{id}/proposals/decide` | Review what an import from old documents proposes: by kind with evidence and duplicate warnings (bank numbers masked without `bank:reveal`), edit (`If-Match`), accept through the normal services (per-kind permission), link to the existing record, reject, or decide up to 200 at once (#690, ADR 0724) | IMX-05 | C0 | main |
| `GET /integrations` · `POST …/connect, …/sync` · `DELETE …` | Integrations | SET-13 | C3 | main |
| `GET/POST /integrations/drives` · `PATCH/DELETE /integrations/drives/{id}` | Cloud drives (Google Drive; OneDrive and Dropbox once verified): connect through Composio, choose the root folder, disconnect (#332, ADR 0418) | SET-13 | C3 | main |
| `GET /integrations/drives/{id}/browse` | Browse a connected drive's folders and files (choose the root folder, pick a file to import; #332, ADR 0418) | SET-13, DOC-01 | C3 | main |
| `GET /integrations/tally` · `GET/PUT …/mappings` · `GET …/sync-log` · `GET /integrations/tally/sync-log/{id}` · `POST /integrations/tally/sync-log/{id}/retry` · `POST /integrations/tally/masters/refresh` · `POST /integrations/tally/sync` · `GET/POST /integrations/tally/bridge-keys` · `POST /integrations/tally/bridge-keys/{id}/rotate` · `POST /integrations/tally/bridge-keys/{id}/revoke` · `GET /integrations/tally/reviews` · `POST /integrations/tally/reviews/{id}/resolve` | Tally status, voucher mapping, errors and retry, "Sync now" (queue everything not yet in Tally), names from Tally and the matches to review (renamed ledgers followed, new ledgers matched), bridge keys (shown once, rotated with overlap, revoked) | TLY-01 | C7 | main |
| `GET/DELETE /integrations/accounting/{provider}` · `POST /integrations/accounting/{provider}/connect` · `GET /integrations/accounting/{provider}/callback` · `GET /integrations/accounting/{provider}/options` · `GET/PUT /integrations/accounting/{provider}/mappings` · `GET /integrations/accounting/{provider}/sync-log` · `POST /integrations/accounting/{provider}/sync-log/{id}/retry` | Accounting books (Zoho Books, Xero, QuickBooks Online): status, connect by OAuth and its callback, disconnect, the provider's accounts/taxes/items, mapping, sync log and retry (#329, ADR 0395) | SET-13 | C7 | main |
| `POST /bridge/tally/register` · `GET /bridge/tally/jobs` · `POST /bridge/tally/jobs/{id}/result` | Endpoints the Windows Tally bridge calls (scoped API key) | TLY-01 | C7 | main |

## 15. Risk, claims, portals (R, S)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `/claims` CRUD + `/transitions` + `POST /claims/{id}/evidence` · `DELETE /claims/{id}/evidence/{evidence_id}` (#322) + `/settlement` | Claims | CLM-01/02 | P1 | change |
| `GET/POST /cases` · `GET/PATCH /cases/{id}` · `POST /cases/{id}/links` · `DELETE /cases/{id}/links/{link_id}` · `POST /cases/{id}/transitions` · `GET/PUT /settings/cases` | Cases: buyer and supplier complaints and requests with owner, priority and response target; resolving needs a note; response targets per priority (`settings:manage`) | CAS-01, CAS-02 | P1 | main |
| `POST /inbox/threads/{id}/case` | Open a case from a conversation (one case per conversation; the party comes from the conversation) | INB-01, CAS-01, CAS-02 | P1 | main |
| `GET /returns` | Returns of rejected goods by status, buyer and shipment (#294, ADR 0413) | RET-01 | P2 | main |
| `POST /returns` · `GET/PATCH /returns/{id}` · `POST /returns/{id}/agree` · `POST /returns/{id}/reimport-shipment` · `POST /returns/{id}/transitions` | A return: lines against the shipment with reasons, agree (a credit-note return books its credit note, ADR 0102), the re-import shipment with the export it reverses, in transit, received, closed or cancelled (#294, ADR 0413) | RET-02 | P2 | main |
| `GET /screenings` | Screening log across parties (`unresolved`, `status`, `party_id` filters), newest first | SCR-01 | P1 | main |
| `GET /screenings/{id}` · `POST /screening-matches/{id}/decide` | One screening with its matches (each names list and version); an owner or finance person clears or confirms a match with a reason, and only an owner authorises a confirmed match with a licence reference (ADRs 0234, 0235) | PTY-10, SCR-01 | P1 | main |
| `GET /screening-lists` | The official lists: publisher, licence, refreshed or not, current version (ADR 0234) | SCR-01 | P1 | main |
| `/insurance-policies` CRUD | Policies | INS-01 | P1 | main |
| `/insurance-declarations` CRUD · `POST /insurance-declarations/{id}/transitions` | Per-shipment declarations under a marine policy: insured value and premium computed from the policy, draft → declared → certified, late flag (ADR 0354) | INS-01, SHP-03 | P1 | main |
| `POST /insurance-policies/{id}/restore` | Restore an archived insurance policy (owners and admins, ADR 0354) | INS-01 | P1 | main |
| `/workspace/external-users` CRUD | CHA, forwarder, buyer and supplier accounts with record-level access | POR-02–06 | P2 | main |
| `GET /portal/me` | The signed-in outside person, their company, the workspace and their capabilities; first sign-in links the invitation (#182, ADR 0410 §5) | POR-02 | P2 | main |
| `GET /portal/shipments` · `POST /portal/shipments/{id}/documents` · `POST /portal/shipments/{id}/milestones` · `GET /portal/orders` · `POST /portal/purchase-orders/{id}/acknowledge` | Portal APIs scoped to the external user | POR-02–06 | P2 | new |

## 16. AI layer (T)

| Endpoint | Purpose | Screens | Phase | Status |
|---|---|---|---|---|
| `/approvals` list/get/approve/reject · `/automations` · `PUT …/policy` | Approvals and automations | AI-02–06 | AI | main |
| `POST /approvals/{id}/step-up` · `POST /approvals/{id}/step-up/decide` | Approvals from the phone: a one-time 15-minute step-up link (409 `not_phone_eligible` for bank details, payments, filings, deletion) and deciding through it after re-verifying the second factor; approval cards with one-time buttons go through the owner WhatsApp webhook (#125, ADR 0210 §7) | AI-02, AI-15 | AG3 | main |
| `GET /automations/{key}/readiness` | Readiness of each action × recipient class to run on its own: gate, evidence, missing items (ADR 0213) | AI-06 | AI | main |
| `/rule-suggestions` CRUD + accept/reject | Rule suggestions | AI-08 | AI | change — missing: `PATCH /rule-suggestions/{id}`, `DELETE /rule-suggestions/{id}` |
| `POST /purser/conversations` · `GET /purser/conversations` · `GET …/{id}` · `GET/POST …/{id}/messages` (streams over `/stream`) · `POST …/{id}/archive` · `POST …/{id}/restore` | Purser (the message body takes an optional `answer_language`: Purser answers in the language asked in, ASCII digits, figures untouched; 422 `answer_language_unsupported`) | AI-01 | AI | main |
| `POST /ai/drafts {kind, subject}` | "Draft with AI": returns a filled form payload, saves nothing | AI-09 | AI | main |
| `POST /ai/drafts` · `GET /ai/drafts/kinds` · `POST /ai/drafts/{draft_id}/outcome` | "Draft with AI": returns a filled form payload, saves nothing | AI-09 | AI | main |
| `GET /ai/suggestions` · `POST /ai/suggestions/{ai_suggestion_id}/accept` · `POST /ai/suggestions/{ai_suggestion_id}/dismiss` | AI twins' suggestions on a record (evidence, confidence); a person accepts or dismisses, nothing is ever "cleared" by AI (#179, ADR 0080 amendment) | AI-09 | AI | main |
| Intake (webhook-driven, no new routes) | Inbox classification and linking | INB-06 | AI | main |
| `GET /inbox/threads/{id}/analysis` · `POST /inbox/threads/{id}/draft-reply` | Smart inbox card; reply drafted by AI into Approvals | INB-06 | AI | main |
| `POST /orders/requirements/{id}/analyse` · `GET …/analysis` | AI analysis of an enquiry (manual twin: edit the enquiry's lines) | ENQ-06 | AI | main |
| `POST /inbox/messages/{id}/suggest-payment` | Payment suggested from a bank advice email (manual twin: `POST /payments`) | RCP-02 | AI | main |
| `GET /ai/features` · `PUT /ai/features/{key}` | AI switches: each feature's effective state and mode (`off`, `shadow`, `on`), why, and the manual way; owners and admins turn features off or set them to measure in the background (ADR 0212) | AI-06, SET-01 | AI | main |
| `GET /ai/accuracy` · `GET /ai/accuracy/{job}/samples` · `POST /ai/accuracy/samples/{sample_id}/review` | Accuracy dashboard: per AI job, shadow comparisons with what people did, match rates with n and a Wilson interval, critical errors; examples of what AI would have done; a reviewer's note on a sample, filter by reviewed (ADR 0212) | AI-12 | AI | main |
| `GET /voice-notes` · `POST /voice-notes` · `GET/PATCH /voice-notes/{id}` · `POST /voice-notes/{id}/transcribe` · `POST /voice-notes/{id}/proposals/{proposal_id}/accept` · `POST /voice-notes/{id}/proposals/{proposal_id}/reject` · `POST /voice-notes/{id}/archive` · `POST /voice-notes/{id}/restore` | Voice notes (#127, ADR 0463): upload a recording (scanned, ≤ 25 MB, ≤ 20 min), its transcript (AI, or typed by a person with AI off) and the tasks, notes, memories, replies and questions AI suggests with the quoted span each came from; a person accepts (task, comment, `confirm_memory` or draft-message approval flagged `voice_origin`, Purser question) or rejects; a party's note proposes nothing and goes to the inbox | AIA-02 | AI | main |
| `GET /ai/runs` · `GET /ai/runs/{id}` · `GET /ai/activity` | AI activity (#40): every model run with its job, outcome, model, prompt version, tokens, cost (hidden from members who may not see costs) and provider calls; the runs about one record. Read-only, never what the run read or produced | AI-13 | AI | main |
| `GET /memory` · `GET /memory/{id}` | Learned facts awaiting confirmation | AI-07 | AI | main |
| `GET /ai/usage` · `GET /ai/usage/export` · `PUT /ai/usage/allowances/{id}` | AI usage and allowances (ADR 0214): this month's usage per meter against the plan's allowance, overage and what is paused; the usage rows as CSV; what happens at 100% (pause or continue). Meters only, no prices | AI-14 | AI | main |
| `GET /ai/settings` · `PUT /ai/settings` | Workspace AI limits (ADR 0210 §5.2–5.3): daily cap on automatic outward actions, anomaly hold, "done automatically" digest schedule, monthly budget per desk case; owners and admins change them | AI-06 | AI | main |
| `GET /desk-cases` · `GET …/{id}` · `POST …/{id}/pause` · `POST …/{id}/resume` · `POST …/{id}/wake` | Desk cases (ADR 0211): a desk's open items on a record; pause, resume, look now (wake needs the desk's AI switch) | AI-10, AI-11 | AI | main |
| `GET /desk-cases/{id}/turns` | A desk case's turns: trigger, plan, candidates, choice and why, results | AI-10, AI-11 | AI | main |
| `GET /desks` · `GET /desks/{desk}/turns` | Desks overview (ADR 0211): each desk's mode, cases by state, spend this month, approval accuracy; a desk's turns | AI-10, AI-11 | AI | main |
| `GET /shipments/{id}/next-steps` · `GET /invoices/{id}/next-steps` · `GET /orders/requirements/{id}/next-steps` | Next steps on a record: the desks' deterministic open items (no model call; the manual twin with AI off) | AI-10 | AI | main |
| `POST /inspections/{id}/read-coa` | A supplier's certificate of analysis read by AI into the quality check, evidence on every value, results wait for a person (manual twin: results typed in `PATCH /inspections/{id}`) | QC-01, QC-02 | AI | main |
| `GET /ops/v1/me` | Platform operators (EximFlow staff, #168, ADR 0269): the signed-in operator and how recent their second factor is; `/ops/v1` sits at the app root, tenant tokens and API keys get 403 `operator_only` | — | AI | main |
| `GET /ops/v1/credits/requests` · `POST /ops/v1/workspaces/{id}/credit-requests/{id}/grant` · `…/decline` | Operators: the AI credits top-up queue across workspaces; grant with an amount or decline with a note (ADR 0702) | — | V1 | main |
| `GET/POST /ops/v1/workspaces/{id}/credits` · `GET /ops/v1/credits/rates` | Operators: a workspace's credit account and ledger, add or deduct credits with a reason, the rate card | — | V1 | main |
| `GET /ops/v1/insights/workspaces` · `GET /ops/v1/insights/workspaces/{id}` · `POST /ops/v1/insights/refresh` | Operators: daily insights per workspace (activity, adoption funnel, feature and AI usage, credits, internal cost), aggregates only, never customer content (ADR 0703) | — | V1 | main |
| `GET /ops/v1/workspaces` · `GET /ops/v1/workspaces/{id}` · `POST /ops/v1/workspaces/{id}/suspend` · `…/resume` | Operators: every workspace with plan, hold, members, credits and this month's AI usage (no business records); suspend with a reason and resume (ADR 0704) | — | V1 | main |
| `GET/PUT /ops/v1/credits/policy` | Operators: platform AI credit policy defaults (monthly grant, roll-over, at-zero mode, runaway cap, low line; ADR 0760) | — | V1 | main |
| `GET/PUT/DELETE /ops/v1/workspaces/{id}/credits/policy` | Operators: one workspace's credit policy override (null = inherit) and its effective policy | — | V1 | main |
| `GET/PUT /ops/v1/settings/signup-approval` | Operators: require approval for new sign-ups (default off; affects new sign-ups only, ADR 0705) | — | V1 | main |
| `GET /ops/v1/signups` · `POST /ops/v1/signups/{id}/approve` · `…/decline` | Operators: self-service sign-ups and their state; approve (first credit grant, welcome email) or decline (email, scheduled deletion) | — | V1 | main |
| `POST /ops/v1/credits/rates` | Operators: add a platform-wide rate-card row, effective now or later, never retroactive | — | V1 | main |
| `GET/PUT /ops/v1/limits/defaults` · `GET/PUT /ops/v1/workspaces/{id}/limits` | Operators: monthly caps on each AI meter plus seats, as a platform default and a per-workspace override; none by default, `alert_only` or `pause` (ADR 0763) | — | V1 | main |
| `GET/PUT /ops/v1/workspaces/{id}/ai-override` | Operators: turn all AI or chosen AI features off for one workspace, above its own settings (reason `platform_override`, ADR 0706) | — | V1 | main |
| `GET/POST /ops/v1/reg-sources` · `GET/PATCH /ops/v1/reg-sources/{id}` · `GET /ops/v1/reg-changes` | Operators: regulators' pages watched per country pack (address, regulator, kind, fetch interval shown as `schedule`, status); "source changed" items detected deterministically, AI on or off; AI proposals of pack changes follow when on (#169, ADR 0269) | — | V1.2 | main |

---

## 17. Totals

**Biggest new backend areas** (new tables, not just routes):
- Company registrations and bank accounts; party bank accounts with verification.
- Price lists, packing configurations, product classifications.
- Cost sheets.
- Packing list packages; transport documents; customs jobs and declarations.
- LC scrutiny and links; bank submissions.
- Notifications; generic tasks, files, comments and exports.
- Message templates and the outbound composer; reports.
- Tally bridge jobs.

**AI layer:** extraction, intake, purser, tracking automations, collections automations, memory and skills are built and each sits behind its own switch (ADR 0080, `GET /ai/features`). With AI off every manual path in the sections above still works.

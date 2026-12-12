# 0391 · Share links: read-only, expiring links for people outside the workspace

- Status: accepted
- Date: 2026-12-04
- Extends: ADR 0146 (API keys: token design), 0145 (field hiding), 0130 (legal entities), 0096
  (a person's own action as its approval), 0009 §6 (SECURITY DEFINER tenant lookups)
- Screens: SHP-21 (share dialog), `/share-links` list · Build Map: BM-167 · Ticket: #214

## Context

Exporters forward PDFs by email to a CHA, a forwarder or a buyer who has no account. A share link
replaces that: a read-only, expiring link to a shipment, or to a chosen set of its documents, that
the person copies and sends themselves. This ADR covers the workspace side and the token store;
the public page the link opens is #222, and full portals are P2.

## Decision

1. **Token.** The API-key design (ADR 0146) with the prefix `shl_`: `shl_<key_id>.<secret>`,
   `key_id` 16 lowercase base32 characters (80 bits, public), `secret` 43 base64url characters
   (256 bits). Only `sha256(token)` is stored, with the `key_id` (unique across workspaces) and
   `token_hint`, the token's last four characters (232 bits of the secret stay unknown). The token
   and its URL `{WEB_APP_URL}/s/{token}` are returned once, on create. Logs carry the link id and
   the hint only; audit and events never carry the token or its hash. Matching is constant-time
   (`hmac.compare_digest`). A slow password hash buys nothing against 256 random bits.
2. **What is shared.** A whole shipment (`subject_type: shipment`, `document_ids` empty: the public
   page shows its final documents at view time) or a document set (`document_set`: at least one
   document, every one a live document of that shipment; 422 `document_set_empty` /
   `documents_not_on_shipment`, the latter listing the offending ids). A whole-shipment link that
   names documents is refused (422 `document_ids_not_allowed`) rather than silently ignored.
   Archived or cancelled shipments can't get new links (409 `shipment_not_shareable` with the
   state); existing links are not touched by a later cancel (revoke them by hand). Every read joins
   the shipment, so a member limited to some legal entities sees and revokes only the links of
   shipments they can see.
3. **Expiry and revocation.** Expiry is required, in the future and at most 90 days ahead (422
   `expiry_out_of_range`). Revocation is immediate and permanent; revoking again answers 204 and
   writes nothing (no second audit row). Status is derived, never stored: `revoked` if
   `revoked_at`; else `pending_approval` if not `approved`; else `expired` once `expires_at` has
   passed; else `active`. The list filters on the same rule in SQL.
4. **Commercial values and downloads.** A member who can't see costs on documents
   (`field_visible(policy, cost, document)`: finance, trade writers, and no custom rule hiding
   them) can't share commercial values (403 `share_commercial_not_allowed`). Plain links (final
   documents, no commercial values, no downloads) need no approval.

   **The approval rule (option C).** The ticket asked for commercial values or downloads requested
   by a member without `approvals:decide` to be proposed through `ApprovalService.propose` and held
   at `pending_approval` until approved. `propose` takes a `ProposalCreate` whose `automation` is an
   `AutomationKey`; a person's own request is recorded as automation `manual` (ADR 0096), which
   `ProposalCreate` can't carry, and the orchestrator ruled that the approval service's internals
   are not changed for this ticket. So, per the orchestrator's fallback, such a request is refused:
   403 `share_link_needs_approver` (ask a colleague who approves, or turn the options off). No
   approval, action type or applier is added. Every built-in role that has `trade:write` also has
   `approvals:decide`, so the refusal reaches only custom roles. The `approved` and `approval_id`
   columns exist so that a later approval path (a `share_externally` internal action proposed as
   `manual`, applied by an applier that activates or revokes the link) can hold links at
   `pending_approval` without a migration.
5. **Lookup in any state.** `tenant_for_share_link(p_key_id text) RETURNS uuid` is a SECURITY
   DEFINER function owned by the scheduler role (it bypasses RLS), with `search_path = public,
   pg_temp`, EXECUTE for the app role only and nothing for PUBLIC: exactly `tenant_for_api_key`
   (migration 0075). It returns the owning tenant of the key id whatever the link's state, and NULL
   only for an unknown key id. #222 opens the tenant's transaction, compares the token's hash and
   only then looks at the state, so someone without the secret learns nothing beyond "a link with
   this public id exists", and the real recipient can be told "expired" or "revoked".
6. **No login for the recipient.** The recipient is an outside person with no account; the secret
   in the link is the credential, bounded by expiry, revocation and read-only scope. Accounts for
   outside parties are portals (P2).
7. **Idempotency.** Create takes `Idempotency-Key`. The token can't be shown again (only its hash
   is kept, and the idempotency store keeps only the link's id), so a retry with the same key
   creates nothing and answers 409 `share_token_shown_once` with `share_link_id`: revoke that link
   and create a new one.
8. **Audit and events.** `share_link.created` and `share_link.revoked` (subject `share_link`), with
   the shipment id, recipient name and token hint. `view_count` and `last_viewed_at` are written by
   #222; this ticket creates the columns.

## Consequences

- The frontend's `ShareLinkStatus` gains `pending_approval` (never returned until an approval path
  exists) and must handle 403 `share_link_needs_approver` in the dialog.
- `WEB_APP_URL` must be set per cell; it defaults to `http://localhost:3000`.
- Moving to the approval path later is additive: an action type, its CHECK value, an applier, and
  a `ProposalCreate` that can carry `manual`.

<!-- --- #222 public share -->
## Public view (#222, POR-01)

- **Routes.** `GET /api/v1/public/shares/{token}` (`get_public_share`) and
  `GET /api/v1/public/shares/{token}/documents/{document_id}/download`
  (`download_public_share_document`), tag `public`, no auth dependency: the token is the only
  credential. Every response, problems included, carries `Cache-Control: no-store`,
  `Referrer-Policy: no-referrer` and `X-Robots-Tag: noindex`. The secret never leaves the request:
  problem bodies (`instance`) and the request's log context carry the path with the token
  replaced by `shl_<key_id>.***`, and the routes have no OpenTelemetry span (`OTEL_EXCLUDED_URLS`
  in `app/main.py`). The routes declare their problem codes (#972: `share_not_found`, and on the
  download `download_not_allowed`, `document_not_shared`); the 410s can't be declared (410 isn't a
  problem-code status) and are answered by the routes' own handler.
- **Resolution.** `parse` (malformed → 404 `share_not_found`), `tenant_for_share_link` in a session
  with no tenant (NULL → 404), then the tenant's own transaction as `system`: the link by key id,
  `matches` in constant time (mismatch → 404), and only then the state: revoked → 410
  `share_revoked`, expired → 410 `share_expired`, pending approval → 404. A workspace that isn't
  active (suspended or deleted) is the same 404. The 410s use the `not-found` problem type (there is no `gone` class) with status 410.
- **What is shown.** Workspace name, country and a signed logo URL (5 minutes); the link's
  recipient name, expiry, download flag and note (never the recipient's email); the shipment's
  ref, buyer PO number (from its sales order), mode, POL/POD (port name and country), planned
  ETD/ETA, actual departure/arrival (the `SAILED`/`ARRIVED` milestones), carrier, vessel and
  voyage from the current booking, the goods (distinct line descriptions), numbered live
  containers and milestones. The invoice value (the shipment's cargo value) only with
  `show_commercial`.
- **Documents** (`visible_documents`, pure). Only finalised (`locked_at`), live documents of the
  link's shipment, never a bank statement. A whole-shipment link shows the latest finalised
  version of each lineage at view time and never an `internal` document; a document set shows
  exactly its chosen documents that are still final, in the chosen order. Commercial documents,
  shown only with `show_commercial`, are those whose type's category is `commercial`,
  `insurance` or `financial`, plus any document that shows supplier costs (ADR 0025). The
  packing list (`PL`) is the exception: the catalogue files it under `commercial`, but it carries
  no values, so every link shows it (orchestrator's decision on #222) unless it shows supplier
  costs.
- **Views and downloads.** A successful view runs one UPDATE (`view_count + 1`,
  `last_viewed_at`), no audit row. A download needs `allow_download` (else 403
  `download_not_allowed`) and a shown document (else 404 `document_not_shared`), returns a signed
  URL valid for at most 5 minutes whose file name is built from the document's type and number
  (`PL-PL-26-0418.pdf`; `<type>-<id8>` without a number; only `[A-Za-z0-9._-]`), never the
  uploader's file name (so it is signed directly, not through `DocumentService.download_url`),
  and writes one audit row on the
  shipment: action `share_link.downloaded`, changes `{document_id, share_link_id}`, actor
  `system`, no IP.
- **Limit.** `LimitScope.PUBLIC_SHARE`: 60 requests a minute per client IP across both routes,
  counted before the token is read; fails open like the invitation preview (the secret has 256
  random bits).
<!-- --- end #222 -->

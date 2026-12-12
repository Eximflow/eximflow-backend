# 0076 · Notifications from domain events; list exports as background jobs

- Status: accepted
- Date: 2026-12-01
- Extends: ADR 0027 (outbox), ADR 0028 (live stream), ADR 0068 (export pattern)

## Notifications

1. **Produced in the event's transaction.** `EventRepository.append` calls in-transaction event
   hooks (`app/repositories/event_hooks.py`) for the event types they registered; the
   notification producer (`app/services/notification_rules.py`) is one. A rolled-back change
   notifies nobody; each hook runs in a savepoint, so a failing hook never fails the business write;
   events a hook appends are not fed back to hooks. Hooks are installed at API and worker start.
2. **A small rules table** maps event types to a kind, recipients, the record it opens and the
   values its text needs (texts in `copy.NOTIFICATION_TEXT`): task assigned (`task.created/updated`,
   `shipment.task_added/updated`), task reminder, mention (`comment.created/updated`, new mentions
   only), approval waiting (`approval.created` while pending → members who may decide), cut-off
   near (`shipment.cutoff_reminder` → the reminder's assignee/shipment owner), payment overdue
   (`invoice.overdue` → finance), shipment alert (`tracking.alert` → owner), export ready.
3. **Per recipient**: never the actor; never someone whose role can't read that kind of record;
   channels from the member's preferences (`notification_preferences`: per kind in-app/email,
   defaults in-app on, email on for assignments, mentions and approvals); one row per
   `(kind, source, recipient)` dedupe key.
4. **Delivery**: in-app ones are pushed over `/stream` as `notification.created` events whose
   audience is only the recipient (and are hidden from the activity feed). Email goes through the
   outbox as `notification.email` items carried out by a `NotificationEmailSender` on the system
   mailer port (`app/clients/mailer`), never directly. The daily digest is a `notification.digest`
   timer per member at their local hour; it emails the last day's unread notifications through the
   outbox (idempotency key per member and day) and plans the next one.
5. **Hard rule 2 does not apply**: these emails go to the workspace's own members, from EximFlow,
   about their own work; nothing reaches a trade partner. Recipients come from membership data.
   TODO(verify): the production mailer (Amazon SES, ADR 0069) is not wired; `MAILER_PROVIDER=none`
   turns email off (in-app only) until it is.

## Exports

1. `POST /exports {resource, filters, columns, format}` checks the resource's permission, the
   columns and filters against the resource's registry entry (pluggable: `register(ExportSpec)`),
   and the row count against `EXPORT_MAX_ROWS` (422 above it), then stores a queued job and
   enqueues it after commit.
2. The Celery job streams rows from a server-side cursor (`yield_per`) in batches into a spooled
   temporary file (CSV with a BOM for spreadsheet apps, or XLSX in openpyxl write-only mode), puts
   it under the tenant's storage prefix and marks the job ready; an `export.expire` timer deletes
   the file after `EXPORT_TTL_DAYS` (the row stays as history). Cells that a spreadsheet would run
   as a formula are prefixed with `'`. Money stays exact (Decimal), times are UTC. Cost and margin
   fields are not exportable (ADR 0025).
3. `GET /exports/{id}` returns the status and, when ready, a signed link valid
   `EXPORT_SIGNED_URL_TTL_S`; `GET /exports` lists the caller's exports. Only the requester (or
   an admin) can see an export.

## Consequences

- A burst of events that match rules costs one savepoint and a few queries each; events without a
  rule cost a dict lookup.
- Starting resources: parties, products, shipments, quotations, sales orders, invoices.

## Amendment 1 (2026-12-01): notification emails are re-checked when sent

Notification emails carry no approval (§5), so hard rule 2 rests on their recipient being one of
the workspace's own members. That was true when the item was queued; it may not be when it is
sent (a member removed, an address changed, a role moved, or a row written by mistake). Defence in
depth, at send time:

1. The dispatcher, in the claim transaction under the tenant's RLS, re-resolves the recipient of
   every `notification.email` item from our own rows, never from the payload: the notification's
   `recipient_id` (`subject_type = notification`), or the member of a daily digest
   (`subject_type = user`). Anything else names no recipient.
2. It refuses the item when that person is not an active member (membership active, user active),
   when the payload's `to` is not exactly their current email, or when the notification is about a
   kind of record their role can no longer read (`app/services/notification_delivery.py`).
3. A refused item is `failed` for good (not retried) with `member_inactive`,
   `member_email_changed` or `member_no_access`, an audit entry on the outbox item and an
   `outbox.failed` event, like any other outbox failure. The in-app notification is untouched.

The mailer client stays without database access; the check lives where the data is.

## Amendment 2 (2026-12-11): attachments and report schedule run emails

#890, the prerequisite of report schedule runs (#281, ADR 0393). Still members only: nothing here
emails an outside address.

**Payload.** A `notification.email` payload keeps `{to, subject, body_text, summary}` and may add
`user_id` (a UUID; required for a run email) and `attachments: [{storage_key, file_name,
mime_type}]` with tenant-relative storage keys. `attachments` missing or `[]` is today's email.

**Sender** (`NotificationEmailSender(mailer, storage=get_storage)`). It loads each file in order
under the item's tenant (`ObjectStorage.get`), only for keys under `ATTACHMENT_KEY_PREFIXES =
("report-schedules/",)` with no `..` segment, and touches storage only when there are attachments.
Limits: at most 5 files and 10 MiB (10 × 1024 × 1024 bytes) of raw data per email (`SystemEmail`
enforces both). A malformed list, a key outside the allow-list, too many files or no storage wired
→ `malformed notification email`; a missing file → `attachment_missing`; over the size limit →
`attachments_too_large`; all not retryable, and the dispatcher records them as
`provider_rejected` (its mapping is unchanged). SES sends them in `Content.Simple.Attachments` of
SES v2 `SendEmail` (`ContentDisposition=ATTACHMENT`, `ContentTransferEncoding=BASE64`), only when
present. Logs carry the attachment count, never a file name or bytes.

**Run email re-check.** `subject_type = "report_schedule_run"`, `subject_id` = the run. In order,
the first failure wins:

1. the run's schedule, through the tenant's RLS session; none → `member_inactive`;
2. the payload's `user_id` is a recipient entry of that schedule with `external` false; otherwise
   (missing, not a UUID, not listed, an outside entry) → `member_inactive`;
3. the schedule is archived → `report_schedule_archived` (a paused schedule still sends: "Send
   now" works on paused schedules);
4. that person is an active member (`member_inactive`) whose current email is the payload's `to`
   (`member_email_changed`);
5. every attachment key starts with `report-schedules/{run_id}`; otherwise →
   `attachment_not_allowed`.

There is no record-type read check: the file is rendered with the schedule creator's access by
design (ADR 0393). Notification and digest emails never carry attachments: a non-empty
`attachments` on them is refused with `attachment_not_allowed` after their usual checks pass.

Files are sized (`ObjectStorage.size`, a HEAD on S3) before any is downloaded, so a missing or
oversized set is refused without reading it. They load before the mailer's duplicate check
(`mailer:sent:<key>`): if the process crashes after SES accepted the email and the file is then
deleted, the retry records `attachment_missing` although the email went out. That is a wrong
status, never a double send.

## Amendment 3 (2026-12-12): scheduled reports to outside addresses (#891)

§5 still holds for notification emails: the system mailer and `notification.email` only ever
reach members of the workspace. Outside addresses on a report schedule (ADR 0393) are never sent
by either. They go as `report_schedule.external_email` outbox items through the workspace's
connected mailbox, under the schedule's standing approval (the item carries its `approval_id`;
no new approval per run). The dispatcher re-checks each item right before sending, in the
tenant's RLS transaction, first failure wins and every failure is final:

1. the payload has `to`, `subject`, `body_text`, `summary`, `document_id`, `fingerprint` and the
   item names an approval; otherwise `report_email_malformed`;
2. the run's schedule exists; otherwise `report_schedule_changed`;
3. the schedule is archived → `report_schedule_archived`;
4. the schedule is not `active` (paused, pending approval, rejected) → `report_schedule_changed`;
5. the schedule's approval is not the item's, or not `approved` → `report_schedule_changed`;
6. the schedule's fingerprint differs from `approved_fingerprint` or from the item's →
   `report_schedule_changed`;
7. the item's `to`, lower-cased, is not one of the schedule's outside recipients →
   `recipient_changed`;
8. the run's `document_id` is null, not the item's, or archived → `attachment_not_allowed`.

Then the outbound content scanner (`blocked`) and a per-address rate limit (deferred
`rate_limited`); a workspace with no connected mailbox fails the item `no_connection`. The file
is a `REPORT_EXPORT` document, so ADR 0108's attachment rules apply. Logs carry the item id, run
id and code only, never the address, subject, body or file name.

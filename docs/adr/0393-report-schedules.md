# 0393 · Report schedules: definitions, and a standing approval for outside recipients

- Status: accepted
- Date: 2026-12-10
- Extends: ADR 0058 (internal approval actions and appliers), 0074 (archive, not delete), 0109-0111 (reports, exports), 0392 (dashboards)
- Screens: RPT-15 · Build Map: BM-174 · Issue: #264 (owner decision on the issue, 2026-12-10: option A, standing approval)

## Context

A member wants a report (optionally a saved view of it) or a dashboard emailed daily, weekly or
monthly at a local time: to colleagues, and sometimes to outside addresses (a bank's relationship
manager, a buyer's logistics desk). Hard rule 2 says nothing leaves the company without an
approval. Asking a person before every run would defeat a schedule; never asking would break the
rule. This ADR covers the definitions; sending is the "report schedule runs" ticket.

`send_document` can't carry this approval: it is a message (`sends_message`, not applied
internally, so no applier runs), and `propose` needs a party contact, while an outside recipient
here is a plain email address.

## Decision

1. **Tables.** `report_schedules` (RLS, versioned, archivable): name, target (`{kind: "report",
   report_key, saved_view_id}` or `{kind: "dashboard", dashboard_id}`), cadence, format (`xlsx`,
   `csv`, `pdf`; a dashboard `xlsx` or `pdf` only, 422 `format_not_supported`), recipients,
   subject, message, `skip_if_empty`, status (`pending_approval`, `active`, `paused`, `rejected`),
   `approval_id`, `rejection_reason`, `created_by`, `next_run_at`, `last_run_at`,
   `last_run_status`, `approved_fingerprint`. `report_schedule_runs` (RLS) is the runner's log.
2. **Cadence.** `daily`; `weekly` on ISO weekdays; `monthly` on day 1-28 or the last day (-1), at
   "HH:MM" in an IANA zone (default: the creator's profile zone, else the workspace's).
   `next_run_at` (UTC) comes from a pure function that keeps the local wall time across
   daylight-saving changes (a skipped time runs just past the change, a repeated one at its first
   occurrence). Only a live `active` schedule has a `next_run_at`.
3. **Recipients** are members by `user_id` (address and name from the member record, never from
   the request; 422 `recipient_not_member` unless an active member) or email addresses. An
   address that is an active member's counts as that member; any other is `external`. At most 20.
4. **Outside recipients need a person: `approve_report_schedule`.** A new internal decision
   (`is_decision`, `applies_internally`, `NEVER_AUTOMATIC`; only Purser's "any action" set holds
   it, and a schedule proposes it under `purser` with person provenance). Migration 0494 adds it
   to the approvals and autonomy-policy action-type CHECKs and to their never-automatic lists from
   the live definitions, so the database refuses a policy above `always_ask` for it and an
   approval decided by a policy. Its applier (`ReportScheduleApprovalApplier`, wired in
   `deps.py`) runs in the approval's transaction: approved, the schedule becomes `active` and
   records `approved_fingerprint`; rejected, it becomes `rejected` (the reason is the one the
   person gave on the approval). The approval service is unchanged.
5. **Standing approval.** The fingerprint is sha256 of the target, format, sorted outside
   addresses, subject and message. Approved once, every later run whose current fingerprint
   equals `approved_fingerprint` sends with no new approval; the runs ticket checks it before
   each send. A change to any of those five sends the schedule back to `pending_approval` with a
   new approval (a pending one is cancelled first); a change to the name, cadence,
   `skip_if_empty` or the member recipients doesn't (while an approval is still pending, a new
   cadence re-asks too, so the approval names the cadence approved). For a saved-view target the
   fingerprint covers the `saved_view_id`, not the view's filters or columns: a later edit to the
   saved view does not ask again. Removing every outside recipient makes it
   `active` with no approval. The applier refuses (409 `schedule_changed`, the approval stays
   pending) an approval the schedule no longer waits for or whose fingerprint differs.
6. **Access.** Any member with `trade:read` reads the workspace's schedules; creating one needs
   the target to be readable (403 `target_not_readable` for a report the caller's permissions
   don't open or another member's personal dashboard; 404 `dashboard_not_found`; 422
   `unknown_report`). Only the creator or a `settings:manage` member changes, pauses, archives
   or restores it (403 `schedule_change_not_allowed`). The report is rendered at send time with
   the creator's current access (runs ticket).
7. **Status moves.** pause (`active` → `paused`), resume (`paused` → `active`, 409
   `schedule_rejected` on a rejected one), DELETE archives, restore keeps the status it had. All
   need a current `If-Match`; status is checked before the version. Every write is audited and
   emits `report_schedule.created|updated|paused|resumed|archived|restored|approved|rejected`.

## Consequences

- One approval per schedule and outside-recipient list instead of one per run; the audit trail
  shows who approved what, and any change to what leaves the company is asked again.
- Editing a paused schedule's outside recipients makes it `pending_approval`; once approved it is
  `active` (the person resumes nothing).
- The runs ticket must refuse to send to outside recipients unless the schedule is `active` and
  its fingerprint equals `approved_fingerprint`.

## Runs (#281, part 1)

- **Timer per slot.** Timing uses the timers system (ADR 0022/0042), not Celery beat: kind
  `report_schedule.run`, subject the schedule, payload `{schedule_id, scheduled_for}`, dedupe key
  `report_schedule.run:{id}:{slot}`. `arm_schedule` (in `app/services/report_schedule_runner.py`)
  keeps exactly one pending timer at `next_run_at`; every write that sets it (create, update,
  pause/resume, archive/restore, the approval's decision) cancels the schedule's pending timers
  and re-arms; the handler arms the next slot without cancelling the timer that is firing.
- **Slot guard.** A run happens only if, under the schedule's row lock, it is live, `active` and
  `next_run_at == scheduled_for`; a partial unique index on `(schedule_id, scheduled_for) WHERE
  trigger = 'schedule'` (migration 0901) backs it, so a redelivered timer never sends twice.
- **Missed slots are skipped**, not caught up: after a run, `next_run_at = next_run(cadence,
  max(now, scheduled_for))`.
- **Rendering** walks the report engine with the creator's current access (custom role
  included): their hidden columns are never in the file. A saved-view target uses the view's
  filters, grouping, sort and columns. The file is stored under `report-schedules/{run_id}` and
  one `notification.email` per active member recipient carries it (ADR 0076 amendment 2). Runs
  are system writes: `last_run_*` and `next_run_at` change without bumping `version`; each run is
  audited and emits `report_schedule.run_sent|run_skipped|run_failed`.
- **Error codes** on a run: `creator_no_access` (the schedule is also paused, event
  `report_schedule.paused` with `reason`), `saved_view_unavailable`, `report_unavailable`,
  `too_many_rows`, `target_not_supported`, `external_not_sent`, `render_failed` (an unexpected
  error on a timer's second attempt; the first is retried by the dispatcher).
- **"Send now"** runs in the request (`manual`), never moves `next_run_at`, works on active and
  paused schedules, at most 5 an hour per schedule counted from the run log (429
  `send_now_limited`); 409 `schedule_not_sendable` when pending approval, rejected or archived.
- **Part-1 limits.** Outside recipients are never sent (the run records `external_not_sent`;
  part 2 sends them under the standing approval). Dashboard targets: see "Dashboard targets"
  below (#892).

## Dashboard targets (#892)

Supersedes the Part-1 limits bullet about dashboards: a run of a dashboard target is no longer
`target_not_supported` (that code stays in the enum for old runs).

- **One table per widget.** The file is one XLSX (a worksheet per widget, named after the widget's
  `title`, else the report's title, then the About sheet) or one PDF (a section per widget, in
  dashboard order, the dashboard name and run date once). Every widget becomes a table whatever
  its kind: the report's rows with the widget's grouping, subtotals and the report total, as a
  report export writes them. Charts are not drawn and a KPI's comparison is not computed.
- **Query rule.** `ReportService.prepare(widget.report_key, filters, group_by, sort)` with the
  schedule creator's current access, one service per run. With a `saved_view_id` the view
  (`SavedViewRepository.get_visible(view, created_by)`) gives the starting filters, grouping, sort
  and columns; the widget's own filters override key by key and its `group_by`, when set,
  replaces the view's. Without a view: the widget's filters and grouping, no sort, every shown
  column. The creator's visibility decides columns and widgets, never the recipient's.
- **Left-out widgets.** A widget is left out, listed under `Not included` on the About sheet (or at
  the end of the PDF) as `<title>: <reason>`, when `prepare` raises `PermissionDeniedError`
  (hidden for the schedule's owner), `NotFoundError` or `ValidationFailedError` (the report is no
  longer available), when its saved view is gone, or when it is past the first 20 widgets.
  The run fails with `dashboard_unavailable` (the schedule stays active) when the dashboard is not
  visible to the creator, is archived, has no widgets, or every widget is left out. A creator who
  is no longer an active member stays `creator_no_access` and the schedule is paused.
- **Limits.** The row limit (`max_rows`; PDF `min(max_rows, REPORT_PDF_MAX_ROWS)`) applies to the
  sum of the widgets' rows, counted for every widget before rendering (`too_many_rows`).
  `skip_if_empty` skips when every included widget has 0 rows.
- **Sheet names**: illegal characters `[]:*?/\` stripped, at most 31 characters, `Report` when
  empty, unique case-insensitively (a clash is ` (2)`, ` (3)`... inside the 31) and never the About
  sheet's name.
- **File name** `dashboard-{slug}-{local_date}{ext}`: the slug is the dashboard name lower-cased,
  runs of characters other than `a-z0-9` replaced by `-`, trimmed, at most 40 characters,
  `dashboard` when empty. The date is today in the cadence's zone.
- The email, audit and events are those of a report run; the email footer names the schedule.

## Alerts and clean-up (#893)

<!-- --- #893 report schedule alerts -->
- **Two notices, one kind** (`report_schedule_problem`, in-app, email on by default, push off),
  produced by the event-hook rules (ADR 0076). A schedule **paused because its creator lost
  access** (`report_schedule.paused`, reason `creator_no_access`) tells every `settings:manage`
  member. A schedule whose **scheduled runs fail three times in a row** tells those members and the
  schedule's creator (even without `settings:manage`).
- **Three in a row**: the runner counts the latest `trigger = schedule` runs (one query, at most
  four rows: one past the threshold, so the 4th failure is told apart from the 3rd) and puts `consecutive_failures`, `created_by` and `name` on the `run_failed` event.
  The notice goes out once, on the run that makes three; a success, or a run refused for lost access, resets the count (it restarts after a resume). Manual runs
  count 0 and never alert; runs refused with `creator_no_access` never alert (the pause notice
  covers them).
- **Stored files** are deleted 30 days after the run by a timer `report_schedule.file_expire`
  armed when the run stores its file. Its subject is the **run** (`report_schedule_run`), never the
  schedule: `arm_schedule` cancels every pending timer whose subject is the schedule, which would
  cancel the clean-up on every edit. The handler refuses a key outside `report-schedules/`. Files of
  earlier runs are not back-filled.
<!-- --- end #893 -->

## Outside recipients (#891)

<!-- --- #891 outside recipients -->
- **Item kind.** One run to one outside address is one outbox item of kind
  `report_schedule.external_email` (`subject_type = report_schedule_run`, `subject_id` = the run,
  `approval_id` = the schedule's standing approval, idempotency key
  `report_schedule_external:{run_id}:{sha256(lower(address))[:16]}`; payload `to`, `subject`,
  `body_text`, `summary`, `document_id`, `fingerprint`). It is sent through the workspace's
  connected mailbox (`MessagingSender`, the same path as approved messages), never by the system
  mailer nor as `notification.email`, and not as `message.send` (that kind needs a party and its
  contacts). The run's file is a `REPORT_EXPORT` document (migration 0910,
  `report_schedule_runs.document_id`), so ADR 0108's attachment rules apply (archived documents
  and changed bytes are not sent). No new approval per run.
- **Eight send-time checks**, in the dispatcher's claim transaction under the tenant's RLS; the
  first failure wins and every failure is final: (1) the payload is complete and the item names
  an approval (`report_email_malformed`); (2) the run's schedule exists in this workspace
  (`report_schedule_changed`); (3) it is not archived (`report_schedule_archived`); (4) it is
  `active` (`report_schedule_changed`); (5) its approval is the item's and is `approved`
  (`report_schedule_changed`); (6) its current fingerprint equals `approved_fingerprint` and the
  item's (`report_schedule_changed`); (7) the item's address, lower-cased, is still one of its
  outside recipients (`recipient_changed`); (8) the run's `document_id` is the item's and the
  document is not archived (`attachment_not_allowed`). Then the content scanner (only our own
  link domains allowed: `blocked`). The address always comes from the schedule's recipients: a
  tampered or stale item can't reach any other address.
- **A paused schedule never sends outside**, even through "Send now" (members still get theirs,
  amendment 2 of ADR 0076): pausing is how a person stops mail to a bank or buyer at once, and
  the approval covers the schedule running, not a schedule someone stopped.
- **Rate limit** per address (`outbox:{tenant}:email:{address}`, the dispatcher's
  `rate_limit`/`rate_window_s`): extra items wait (`rate_limited`) as messages do. No quiet hours:
  the person chose the send time.
- No post-send hook is registered for `report_schedule` approvals (ADR 0750).
- **Part 2 (runner)** stores the file as a document, sets `run.document_id`, enqueues the items
  and replaces the run error `external_not_sent`; until it merges, nothing enqueues this kind.
<!-- --- end #891 -->

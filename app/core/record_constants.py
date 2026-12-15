"""Value sets for the shared record framework: tasks, comments, notifications, exports,
interactions and files on any record (ADRs 0074-0076)."""

from __future__ import annotations

from enum import StrEnum


class TaskPriority(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class NotificationKind(StrEnum):
    """What a notification is about; preferences are kept per kind."""

    TASK_ASSIGNED = "task_assigned"
    TASK_REMINDER = "task_reminder"
    MENTION = "mention"
    APPROVAL_WAITING = "approval_waiting"
    CUTOFF_NEAR = "cutoff_near"
    PAYMENT_OVERDUE = "payment_overdue"
    SHIPMENT_ALERT = "shipment_alert"
    EXPORT_READY = "export_ready"
    # An AI allowance reached 80% or 100% this month (ADR 0214); owners and admins.
    AI_ALLOWANCE = "ai_allowance"
    # A KYC file or a registration is about to expire, or has (ADRs 0078, 0131).
    EXPIRY_REMINDER = "expiry_reminder"
    # An integration stopped working on its own (a webhook subscription turned off, ADR 0147).
    INTEGRATION_FAILED = "integration_failed"
    # --- #36 access requests: a member asked owners and admins for access to a page (ST-03).
    ACCESS_REQUEST = "access_request"
    # --- #316 leads: a lead from a website form or marketplace became an enquiry (in-app).
    LEAD_RECEIVED = "lead_received"
    # --- #30 autonomy demotion: a policy was lowered to "always ask" on its own (ADR 0459);
    # owners and admins, in-app. The digest of what ran on its own (the digest ticket).
    AUTOMATION_DEMOTED = "automation_demoted"
    AUTONOMY_DIGEST = "autonomy_digest"
    # --- #653 enquiry owner: an enquiry was given to you (in-app; email on by default).
    ENQUIRY_ASSIGNED = "enquiry_assigned"
    # --- #651 alerts feed: an alert was assigned to you (in-app; email off by default).
    ALERT_ASSIGNED = "alert_assigned"
    # --- #893 report schedule alerts: paused because the creator lost access, or failing (in-app; email on by default)
    REPORT_SCHEDULE_PROBLEM = "report_schedule_problem"


class NotificationChannel(StrEnum):
    IN_APP = "in_app"
    EMAIL = "email"
    # --- #98 web push (ADR 0432)
    PUSH = "push"


# Immediate email is on by default only where a person is waiting on the reader.
EMAIL_BY_DEFAULT = frozenset(
    {
        NotificationKind.TASK_ASSIGNED,
        NotificationKind.MENTION,
        NotificationKind.APPROVAL_WAITING,
        NotificationKind.INTEGRATION_FAILED,
        # --- #36 access requests: a person is waiting on the reader.
        NotificationKind.ACCESS_REQUEST,
    }
)


class ExportResource(StrEnum):
    PARTIES = "parties"
    PRODUCTS = "products"
    SHIPMENTS = "shipments"
    QUOTATIONS = "quotations"
    SALES_ORDERS = "sales_orders"
    INVOICES = "invoices"
    # Price lists (PRL-01, ADR 0083).
    PRICE_LISTS = "price_lists"
    # A report (RPT-02, ADR 0111): `exports.report` names which one.
    REPORT = "report"


class ExportFormat(StrEnum):
    CSV = "csv"
    XLSX = "xlsx"
    # Reports only (ADR 0111): rendered from HTML by the document engine's PDF renderer.
    PDF = "pdf"


class ExportStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"
    EXPIRED = "expired"


class InteractionKind(StrEnum):
    CALL = "call"
    MEETING = "meeting"
    VISIT = "visit"
    EMAIL = "email"
    WHATSAPP = "whatsapp"
    FOLLOW_UP = "follow_up"
    NOTE = "note"


class InteractionDirection(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"
    INTERNAL = "internal"


class RecordTimer(StrEnum):
    TASK_REMINDER = "task.reminder"
    NOTIFICATION_DIGEST = "notification.digest"
    EXPORT_EXPIRE = "export.expire"


# Outbox kind for notification emails to the workspace's own members (ADR 0076).
NOTIFICATION_EMAIL_KIND = "notification.email"
# What a `notification.email` outbox item is about: one notification (its `recipient_id` is the
# member), or a member's daily digest (the member's user id).
NOTIFICATION_EMAIL_SUBJECT = "notification"
DIGEST_EMAIL_SUBJECT = "user"
EXPORT_TASK = "eximflow.exports.run"

COMMENT_MAX_CHARS = 10_000
MAX_MENTIONS = 20
MAX_CHECKLIST_ITEMS = 100


# --- #55 support requests
# Outbox kind for a customer's message to the EximFlow support inbox (never to a member, never to
# an address taken from a request). Carried out by `SupportEmailSender`.
SUPPORT_EMAIL_KIND = "support.email"
SUPPORT_REQUEST_SUBJECT = "support_request"
SUPPORT_REFERENCE_PREFIX = "SUP-"
SUPPORT_MESSAGE_MAX = 2000
SUPPORT_PAGE_MAX = 300
SUPPORT_USER_AGENT_MAX = 300
SUPPORT_ERROR_REFERENCE_PATTERN = r"^[A-Za-z0-9._:-]{1,100}$"


class SupportRequestKind(StrEnum):
    ERROR_REPORT = "error_report"
    QUESTION = "question"
    FEEDBACK = "feedback"


# --- #185 playbooks
class PlaybookAnchor(StrEnum):
    """The shipment date a playbook step counts from (ADR 0390)."""

    BOOKING_CONFIRMED = "booking_confirmed"
    SI_CUTOFF = "si_cutoff"
    VGM_CUTOFF = "vgm_cutoff"
    CY_CUTOFF = "cy_cutoff"
    ETD = "etd"
    ETA = "eta"
    DELIVERED = "delivered"


# --- #98 web push notifications (ADR 0432)
# Push is on by default only for what a person is waiting on or must act on soon.
PUSH_BY_DEFAULT = frozenset(
    {
        NotificationKind.APPROVAL_WAITING,
        NotificationKind.CUTOFF_NEAR,
        NotificationKind.PAYMENT_OVERDUE,
        NotificationKind.MENTION,
    }
)
# Outbox kind for a browser push to one of a member's own subscriptions.
NOTIFICATION_PUSH_KIND = "notification.push"
# What a `notification.push` outbox item is about: the notification it announces.
NOTIFICATION_PUSH_SUBJECT = "notification"
# After this many failures in a row a subscription is turned off.
PUSH_DISABLE_AFTER_FAILURES = 5
# --- end #98

# --- #589 autonomy digest: the owner's summary of what ran on its own (ADR 0459 part 2c).
EMAIL_BY_DEFAULT = EMAIL_BY_DEFAULT | frozenset({NotificationKind.AUTONOMY_DIGEST})
# --- end #589

# --- #653 enquiry owner: a person is waiting on the new owner, like a task assignee.
EMAIL_BY_DEFAULT = EMAIL_BY_DEFAULT | frozenset({NotificationKind.ENQUIRY_ASSIGNED})
# --- end #653

# --- #890 member email attachments
# What a `notification.email` outbox item is about: one report schedule run sent to one member
# recipient (`subject_id` = `report_schedule_runs.id`, payload `user_id`), ADR 0076 amendment 2.
REPORT_SCHEDULE_RUN_EMAIL_SUBJECT = "report_schedule_run"
# --- end #890

# --- #893 report schedule alerts
EMAIL_BY_DEFAULT = EMAIL_BY_DEFAULT | frozenset({NotificationKind.REPORT_SCHEDULE_PROBLEM})
# --- end #893

# --- #891 outside recipients
# Outbox kind for one report schedule run emailed to one outside address through the workspace's
# connected mailbox, under the schedule's standing approval (ADR 0393, ADR 0076 amendment 3).
REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND = "report_schedule.external_email"
# The document type of a run's file sent to outside recipients (attached as a document, ADR 0108).
REPORT_EXPORT_DOCUMENT_TYPE = "REPORT_EXPORT"
# --- end #891

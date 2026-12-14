"""Value sets for the commercial module: requirements (RFQs), quotations, sales orders / proforma
invoices and purchase orders. Each mirrors a CHECK constraint in migration 0011 (ADR 0006).

Lowest layer: imports nothing from the app.
"""

from __future__ import annotations

from enum import StrEnum


class RequirementStatus(StrEnum):
    NEW = "new"
    ANALYSING = "analysing"
    QUOTED = "quoted"
    WON = "won"
    LOST = "lost"
    CANCELLED = "cancelled"


class QuotationStatus(StrEnum):
    DRAFT = "draft"
    SENT = "sent"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"


class SalesOrderStatus(StrEnum):
    DRAFT = "draft"
    PI_ISSUED = "pi_issued"
    CONFIRMED = "confirmed"
    PARTIALLY_SHIPPED = "partially_shipped"
    SHIPPED = "shipped"
    CLOSED = "closed"
    CANCELLED = "cancelled"


class PurchaseOrderStatus(StrEnum):
    DRAFT = "draft"
    ISSUED = "issued"
    ACKNOWLEDGED = "acknowledged"
    IN_PRODUCTION = "in_production"
    READY = "ready"
    DISPATCHED = "dispatched"
    CLOSED = "closed"
    CANCELLED = "cancelled"


class RequirementSource(StrEnum):
    """Where a requirement came from. `source_message_id` points at the message when there is one."""

    EMAIL = "email"
    WHATSAPP = "whatsapp"
    PHONE = "phone"
    PORTAL = "portal"
    MANUAL = "manual"
    # --- #316 leads: a website form or a B2B marketplace (which one: `lead_source_id`).
    WEBSITE = "website"
    MARKETPLACE = "marketplace"


class IncotermCode(StrEnum):
    """Incoterms 2020 (FAS kept: still quoted for bulk). Same codes as the `incoterms` table."""

    EXW = "EXW"
    FCA = "FCA"
    FAS = "FAS"
    FOB = "FOB"
    CFR = "CFR"
    CIF = "CIF"
    CPT = "CPT"
    CIP = "CIP"
    DAP = "DAP"
    DPU = "DPU"
    DDP = "DDP"


class PaymentMethod(StrEnum):
    ADVANCE = "advance"
    LC_SIGHT = "lc_sight"
    LC_USANCE = "lc_usance"
    CAD = "cad"
    DP = "dp"
    DA = "da"
    OPEN_ACCOUNT = "open_account"
    MIXED = "mixed"


class PriceSource(StrEnum):
    """Where a quotation line's unit price came from."""

    MANUAL = "manual"
    LAST_QUOTATION = "last_quotation"
    LAST_SALES_ORDER = "last_sales_order"
    # From a price list (`GET /price-lists/lookup`; its `match.source_ref`), migration 0051.
    PRICE_LIST = "price_list"
    NONE = "none"


class CostSource(StrEnum):
    """Where a line's supplier cost came from."""

    MANUAL = "manual"
    PURCHASE_ORDER = "purchase_order"


class PricingStatus(StrEnum):
    """`complete`: every amount is known and totals are stored. `incomplete`: a draft still misses
    a price, the freight or the insurance its Incoterm needs; totals are empty until it doesn't."""

    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


class FieldStatus(StrEnum):
    """Per-field state of the AI analysis of a requirement (filled by the RequirementGraph later)."""

    STATED = "stated"
    NOT_STATED = "not_stated"
    INFERRED = "inferred"
    CONFIRMED = "confirmed"


class EvidenceSource(StrEnum):
    MESSAGE = "message"
    DOCUMENT = "document"
    MANUAL = "manual"


class RequirementField(StrEnum):
    """Fields the AI analysis reports on, with confidence and evidence per field."""

    CUSTOMER = "customer"
    PRODUCT = "product"
    GRADE = "grade"
    QUANTITY = "quantity"
    PACKING = "packing"
    INCOTERM = "incoterm"
    DELIVERY_WINDOW = "delivery_window"
    PAYMENT_TERMS = "payment_terms"
    DOCUMENTS_REQUESTED = "documents_requested"
    DESTINATION = "destination"
    CURRENCY = "currency"
    TARGET_PRICE = "target_price"


class OrderGroupBy(StrEnum):
    STAGE = "stage"
    CUSTOMER = "customer"


class PurchaseOrderGroupBy(StrEnum):
    STAGE = "stage"
    SUPPLIER = "supplier"


# --- #255 commissions (ADR 0411)
class CommissionBasis(StrEnum):
    """What a commission is calculated on: a percentage of the order's FOB or invoice value, or a
    fixed amount per unit shipped or per order."""

    FOB_VALUE = "fob_value"
    INVOICE_VALUE = "invoice_value"
    FIXED_PER_UNIT = "fixed_per_unit"
    FIXED_PER_ORDER = "fixed_per_order"


# Bases priced as a percentage (`rate_pct`) or as a fixed amount (`amount` + `currency`).
COMMISSION_RATE_BASES: frozenset[CommissionBasis] = frozenset(
    {CommissionBasis.FOB_VALUE, CommissionBasis.INVOICE_VALUE}
)
COMMISSION_FIXED_BASES: frozenset[CommissionBasis] = frozenset(
    {CommissionBasis.FIXED_PER_UNIT, CommissionBasis.FIXED_PER_ORDER}
)


class CommissionEarnedOn(StrEnum):
    """When the commission is earned: the invoice is finalised, or the buyer has paid."""

    INVOICE_FINALISED = "invoice_finalised"
    PAYMENT_RECEIVED = "payment_received"


class CommissionAgreementStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    ENDED = "ended"


# --- #235 supplier rfqs
class SupplierRfqStatus(StrEnum):
    """A request for quotation sent to suppliers (RFQ-01); the buyer's RFQs are `requirements`."""

    DRAFT = "draft"
    SENT = "sent"
    QUOTED = "quoted"
    AWARDED = "awarded"
    CLOSED = "closed"
    CANCELLED = "cancelled"


# Where a supplier RFQ may go next. `cancelled` and `closed` are terminal; `cancelled` is allowed
# from every non-terminal state (ticket #235), an awarded one included.
SUPPLIER_RFQ_TRANSITIONS: dict[SupplierRfqStatus, frozenset[SupplierRfqStatus]] = {
    SupplierRfqStatus.DRAFT: frozenset({SupplierRfqStatus.SENT, SupplierRfqStatus.CANCELLED}),
    SupplierRfqStatus.SENT: frozenset({SupplierRfqStatus.QUOTED, SupplierRfqStatus.CANCELLED}),
    SupplierRfqStatus.QUOTED: frozenset({SupplierRfqStatus.AWARDED, SupplierRfqStatus.CANCELLED}),
    SupplierRfqStatus.AWARDED: frozenset({SupplierRfqStatus.CLOSED, SupplierRfqStatus.CANCELLED}),
    SupplierRfqStatus.CLOSED: frozenset(),
    SupplierRfqStatus.CANCELLED: frozenset(),
}
# Statuses that accept no more changes: quotes, PATCH and award answer 409 `not_editable`.
SUPPLIER_RFQ_LOCKED: frozenset[SupplierRfqStatus] = frozenset(
    {SupplierRfqStatus.AWARDED, SupplierRfqStatus.CLOSED, SupplierRfqStatus.CANCELLED}
)
SUPPLIER_RFQ_SERIES = "supplier_rfq"
SUPPLIER_RFQ_SUBJECT = "supplier_rfq"
SUPPLIER_RFQ_MAX_SUPPLIERS = 20


# --- #316 leads
class LeadSourceKind(StrEnum):
    """Where a lead source's leads come from (a website form, a B2B marketplace, anything else
    that can post a webhook, such as a mail-forwarding automation)."""

    WEBSITE = "website"
    MARKETPLACE = "marketplace"
    OTHER = "other"


class LeadAuthMode(StrEnum):
    """How the public intake URL authenticates a delivery: an HMAC-SHA256 of the raw body with
    the source's secret, or the long random token in the path alone (weaker)."""

    HMAC = "hmac"
    TOKEN = "token"  # noqa: S105 - a mode name, not a credential


class LeadField(StrEnum):
    """The fields of a lead block. A source's `field_map` maps each to the sender's key."""

    CONTACT_NAME = "contact_name"
    COMPANY = "company"
    EMAIL = "email"
    PHONE = "phone"
    COUNTRY = "country"
    MESSAGE = "message"
    PRODUCT = "product"
    QUANTITY = "quantity"
    SOURCE_REF = "source_ref"


class LeadFieldMapPreset(StrEnum):
    GENERIC = "generic"
    INDIAMART = "indiamart"


class LeadIntakeStatus(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"


# A lead with the same email and product text within this many days is a duplicate.
LEAD_DUPLICATE_WINDOW_DAYS = 14
LEAD_MAX_BODY_BYTES = 64 * 1024
# Per source: 60 a minute, at most 10 in any 10 seconds.
LEAD_RATE_PER_MINUTE = 60
LEAD_RATE_BURST = 10
LEAD_RATE_BURST_WINDOW_S = 10
LEAD_SIGNATURE_HEADER = "X-EximFlow-Signature"
LEAD_URL_KEY_PREFIX = "lsk_"
LEAD_SUBJECT = "lead_source"


# --- #294 returns
class ReturnStatus(StrEnum):
    """A return of goods the buyer rejected (RET-01, ADR 0413)."""

    OPEN = "open"
    AGREED = "agreed"
    IN_TRANSIT = "in_transit"
    RECEIVED = "received"
    CLOSED = "closed"
    CANCELLED = "cancelled"


class ReturnResolution(StrEnum):
    CREDIT_NOTE = "credit_note"
    REPLACEMENT = "replacement"
    REPAIR = "repair"
    DISCOUNT_KEPT = "discount_kept"
    WRITE_OFF = "write_off"


class ReturnReason(StrEnum):
    QUALITY = "quality"
    DAMAGE = "damage"
    WRONG_ITEM = "wrong_item"
    SHORT_SHELF_LIFE = "short_shelf_life"
    EXCESS = "excess"
    OTHER = "other"


# Where `POST /returns/{id}/transitions` may move a return. `agreed` is reached only through
# `POST …/agree`; `in_transit` needs a physical return and `closed` straight from `agreed` needs
# none (the service checks both); `closed` and `cancelled` are terminal.
RETURN_TRANSITIONS: dict[ReturnStatus, frozenset[ReturnStatus]] = {
    ReturnStatus.OPEN: frozenset({ReturnStatus.CANCELLED}),
    ReturnStatus.AGREED: frozenset(
        {ReturnStatus.IN_TRANSIT, ReturnStatus.CLOSED, ReturnStatus.CANCELLED}
    ),
    ReturnStatus.IN_TRANSIT: frozenset({ReturnStatus.RECEIVED}),
    ReturnStatus.RECEIVED: frozenset({ReturnStatus.CLOSED}),
    ReturnStatus.CLOSED: frozenset(),
    ReturnStatus.CANCELLED: frozenset(),
}
# Statuses a re-import shipment can be created in (the return is agreed, goods not yet closed).
RETURN_REIMPORT_STATUSES: frozenset[ReturnStatus] = frozenset(
    {ReturnStatus.AGREED, ReturnStatus.IN_TRANSIT, ReturnStatus.RECEIVED}
)
RETURN_SERIES = "return"
RETURN_SUBJECT = "return"
# --- end #294


# --- #301 job work
class JobWorkStatus(StrEnum):
    """A job work order: material sent to a job worker for processing (BM-74, ADR 0414)."""

    DRAFT = "draft"
    ISSUED = "issued"
    IN_PROCESS = "in_process"
    PARTLY_RECEIVED = "partly_received"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class JobWorkChargeBasis(StrEnum):
    """How the job worker's processing charge is priced: per unit of output, or one amount."""

    PER_UNIT = "per_unit"
    LUMP_SUM = "lump_sum"


class JobWorkGoodsClass(StrEnum):
    """What was sent: inputs (raw material, semi-finished goods), capital goods (machinery), or
    moulds, dies, jigs, fixtures and tools. Packs give each class its own return period, or none
    (ADR 0414)."""

    INPUT = "input"
    CAPITAL_GOODS = "capital_goods"
    TOOLS = "tools"  # --- #485


class JobWorkLineKind(StrEnum):
    """What came back on a job-work receipt line."""

    OUTPUT = "output"
    SCRAP = "scrap"
    RETURNED_MATERIAL = "returned_material"


class JobWorkBalanceResult(StrEnum):
    OK = "ok"
    WARN = "warn"


# Where `POST /job-work-orders/{id}/transitions` may move an order. `issued` also happens on the
# first issue of material, `partly_received` and `completed` on receipts; `completed` and
# `cancelled` are terminal. Cancelling needs every issue settled (the service checks).
JOB_WORK_TRANSITIONS: dict[JobWorkStatus, frozenset[JobWorkStatus]] = {
    JobWorkStatus.DRAFT: frozenset({JobWorkStatus.ISSUED, JobWorkStatus.CANCELLED}),
    JobWorkStatus.ISSUED: frozenset({JobWorkStatus.IN_PROCESS, JobWorkStatus.CANCELLED}),
    JobWorkStatus.IN_PROCESS: frozenset({JobWorkStatus.CANCELLED}),
    JobWorkStatus.PARTLY_RECEIVED: frozenset({JobWorkStatus.COMPLETED}),
    JobWorkStatus.COMPLETED: frozenset(),
    JobWorkStatus.CANCELLED: frozenset(),
}
# Statuses that take more material.
JOB_WORK_ISSUABLE: frozenset[JobWorkStatus] = frozenset(
    {
        JobWorkStatus.DRAFT,
        JobWorkStatus.ISSUED,
        JobWorkStatus.IN_PROCESS,
        JobWorkStatus.PARTLY_RECEIVED,
    }
)
# Statuses that take receipts of processed goods, scrap and returned material.
JOB_WORK_RECEIVABLE: frozenset[JobWorkStatus] = frozenset(
    {JobWorkStatus.ISSUED, JobWorkStatus.IN_PROCESS, JobWorkStatus.PARTLY_RECEIVED}
)
JOB_WORK_SERIES = "job_work"
JOB_WORK_SUBJECT = "job_work_order"
JOB_WORK_RETURN_TIMER = "job_work.return_due"
# Days before an issue's `due_back_on` the first reminder fires (the second fires on the day).
JOB_WORK_REMINDER_DAYS = 30
# --- end #301

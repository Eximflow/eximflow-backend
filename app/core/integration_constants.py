"""Value sets for integrations, the inbox and imports (ADR 0035). Lowest layer: no app imports.

Kept apart from `constants.py` because the set is large and module-specific. Every enum here is
mirrored by a CHECK constraint (ADR 0006); migration 0015 freezes copies of the values.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Final


class IntegrationProvider(StrEnum):
    """A connectable app on the Integrations screen, reached through Composio (ADR 0004)."""

    GMAIL = "gmail"
    OUTLOOK = "outlook"
    WHATSAPP = "whatsapp"


# Composio toolkit versions we built and tested against (ADR 0108). Executing a tool without a
# pinned version is refused by the SDK (`ToolVersionRequiredError`, composio 0.34.0) and "latest"
# would let Composio change argument shapes under us. Read from each toolkit page on
# docs.composio.dev on 2026-12-01; override per toolkit with `COMPOSIO_TOOLKIT_VERSIONS` (JSON).
DEFAULT_COMPOSIO_TOOLKIT_VERSIONS: Final[dict[str, str]] = {
    IntegrationProvider.GMAIL.value: "20261120_00",
    IntegrationProvider.OUTLOOK.value: "20261120_00",
    IntegrationProvider.WHATSAPP.value: "20261116_00",
}
COMPOSIO_TOOLKIT_VERSION_PATTERN: Final = re.compile(r"^\d{8}_\d{2}$")


class ConnectionStatus(StrEnum):
    PENDING = "pending"  # auth link created, the person hasn't finished signing in
    ACTIVE = "active"
    ERROR = "error"  # expired or revoked at the provider; needs reconnecting
    DISCONNECTED = "disconnected"


class ConnectionHealth(StrEnum):
    UNKNOWN = "unknown"
    OK = "ok"
    DEGRADED = "degraded"
    FAILING = "failing"


class ThreadChannel(StrEnum):
    EMAIL = "email"
    WHATSAPP = "whatsapp"
    # --- #138 AG4 wave base: an exchange with a party's AI system (A2A, ADR 0268). Threads and
    # messages only; `Channel` (parties, contacts, compose) does not offer it.
    A2A = "a2a"
    # --- #659 member WhatsApp: what a member sends the EximFlow number (ADR 0217). Provider
    # stays `whatsapp`, no connection.
    WHATSAPP_MEMBER = "whatsapp_member"


class MessageDirection(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class LinkStatus(StrEnum):
    LINKED = "linked"
    NEEDS_LINKING = "needs_linking"
    IGNORED = "ignored"


class RiskFlag(StrEnum):
    """Deterministic fraud signals from the intake security screen (BUILD_PROMPT §8.1, §12)."""

    LOOKALIKE_DOMAIN = "lookalike_domain"
    BANK_DETAIL_CHANGE = "bank_detail_change"
    URGENCY_PRESSURE = "urgency_pressure"
    RISKY_ATTACHMENT = "risky_attachment"
    # Added by the intake workflow (ADR 0049): deterministic phrases or the decide-tier reader's
    # signals. They can only add a flag, never clear one; both hold the thread.
    PROMPT_INJECTION = "prompt_injection"
    SUSPECTED_PHISHING = "suspected_phishing"


class ReferenceKind(StrEnum):
    """Trade references found in a message, matched to orders/shipments by the intake workflow."""

    CONTAINER = "container"
    BILL_OF_LADING = "bill_of_lading"
    BOOKING = "booking"
    INVOICE = "invoice"
    PURCHASE_ORDER = "purchase_order"
    INTERNAL = "internal"  # our own numbering series: EXP-0418, RFQ-0231, PI/26-27/088


class WebhookSource(StrEnum):
    COMPOSIO = "composio"
    CLERK = "clerk"
    # Container tracking providers (ADR 0055).
    TERMINAL49 = "terminal49"
    DCSA = "dcsa"
    FAKE_TRACKING = "fake_tracking"
    # --- #124 owner channel on WhatsApp (migration 0907): one row per inbound provider message id.
    OWNER_WHATSAPP = "owner_whatsapp"


class WebhookEventStatus(StrEnum):
    RECEIVED = "received"  # verified and recorded, not yet handed on
    ENQUEUED = "enqueued"  # handed to a background task
    PROCESSED = "processed"
    IGNORED = "ignored"  # verified but nothing to do (unknown account, unhandled type)
    FAILED = "failed"


class ImportKind(StrEnum):
    PARTIES = "parties"
    PRODUCTS = "products"
    CONTACTS = "contacts"  # people of existing parties (ADR 0107)
    # Master data and open balances (ADR 0112): a new workspace starts with its open book.
    PRICE_LISTS = "price_lists"  # rows are lines, grouped into lists by name
    OPEN_ORDERS = "open_orders"  # rows are lines, grouped into sales orders by number
    OPEN_SHIPMENTS = "open_shipments"  # rows are cargo lines, grouped by shipment number
    OPEN_INVOICES = "open_invoices"
    OPEN_REALISATIONS = "open_realisations"
    OPEN_LCS = "open_lcs"
    # --- #316 leads: buyer leads exported from a marketplace become enquiries.
    LEADS = "leads"


class ImportedSubject(StrEnum):
    """What an open-balance import creates (ADR 0112 §7): the record framework's subject type of
    each (the value modules write to `audit_log`)."""

    PRICE_LIST = "price_list"
    SALES_ORDER = "sales_order"
    SHIPMENT = "shipment"
    INVOICE = "invoice"
    REALISATION = "realisation_record"
    LETTER_OF_CREDIT = "letter_of_credit"


class ImportStatus(StrEnum):
    """Upload -> a person confirms the mapping (rows validated) -> confirm (rows created).
    ADR 0106."""

    MAPPING_PROPOSED = "mapping_proposed"
    VALIDATED = "validated"  # mapping confirmed, rows checked; nothing created yet
    COMPLETED = "completed"  # confirmed at least once; fixed rows can be confirmed again
    FAILED = "failed"


class ImportRowStatus(StrEnum):
    PENDING = "pending"  # uploaded, mapping not confirmed yet
    VALID = "valid"  # passes validation; created on confirm
    INVALID = "invalid"  # has errors; a person fixes it or leaves it out
    DUPLICATE = "duplicate"  # matches an existing record or an earlier row; never created
    CREATED = "created"
    SKIPPED = "skipped"  # empty row


class ImportTemplateFormat(StrEnum):
    XLSX = "xlsx"
    CSV = "csv"
    JSON = "json"  # the field list, for the wizard's map step


class ImportField(StrEnum):
    """Every field an import column can map to. Which apply depends on the import kind."""

    IGNORE = "ignore"
    # parties
    LEGAL_NAME = "legal_name"
    DISPLAY_NAME = "display_name"
    ROLES = "roles"
    COUNTRY = "country"
    TAX_ID = "tax_id"
    EMAIL = "email"
    WEBSITE = "website"
    PHONE = "phone"
    WHATSAPP = "whatsapp"
    CONTACT_NAME = "contact_name"
    ADDRESS_LINE1 = "address_line1"
    ADDRESS_LINE2 = "address_line2"
    CITY = "city"
    REGION = "region"
    POSTAL_CODE = "postal_code"
    DEFAULT_CURRENCY = "default_currency"
    PAYMENT_TERMS_DAYS = "payment_terms_days"
    NOTES = "notes"
    # products
    SKU = "sku"
    NAME = "name"
    DESCRIPTION = "description"
    CATEGORY = "category"
    HS_CODE = "hs_code"
    UNIT = "unit"
    NET_WEIGHT_PER_UNIT = "net_weight_per_unit"
    WEIGHT_UNIT = "weight_unit"
    ORIGIN_COUNTRY = "origin_country"
    DEFAULT_PACKING = "default_packing"
    IS_DG = "is_dg"
    # contacts (with LEGAL_NAME / TAX_ID / COUNTRY naming the party, CONTACT_NAME, EMAIL, PHONE,
    # WHATSAPP and NOTES)
    TITLE = "title"
    IS_PRIMARY = "is_primary"
    # open balances (ADR 0112); a buyer is named like a contact's company (ADR 0107)
    BUYER = "buyer"
    BUYER_TAX_ID = "buyer_tax_id"
    CURRENCY = "currency"
    INCOTERM = "incoterm"
    INCOTERM_PLACE = "incoterm_place"
    # price lists
    PRICE_LIST_NAME = "price_list_name"
    VALID_FROM = "valid_from"
    VALID_TO = "valid_to"
    COUNTRIES = "countries"
    MOQ = "moq"
    UNIT_PRICE = "unit_price"
    PRICE_BREAKS = "price_breaks"
    ACTIVE = "active"
    # open orders
    ORDER_NUMBER = "order_number"
    CUSTOMER_PO_NUMBER = "customer_po_number"
    CUSTOMER_PO_DATE = "customer_po_date"
    PI_NUMBER = "pi_number"
    PI_DATE = "pi_date"
    PAYMENT_TERM = "payment_term"
    PAYMENT_METHOD = "payment_method"
    LATEST_SHIP_DATE = "latest_ship_date"
    QUANTITY = "quantity"
    SHIPPED_QUANTITY = "shipped_quantity"
    # open shipments
    SHIPMENT_NUMBER = "shipment_number"
    TRADE_DIRECTION = "trade_direction"
    MODE = "mode"
    POL = "pol"
    POD = "pod"
    DESTINATION_COUNTRY = "destination_country"
    ETD = "etd"
    ETA = "eta"
    CONTAINER_NUMBERS = "container_numbers"
    BL_NUMBER = "bl_number"
    OPS_STATE = "ops_state"
    DOCUMENTS_STATE = "documents_state"
    MONEY_STATE = "money_state"
    REGULATORY_STATE = "regulatory_state"
    # open invoices
    INVOICE_NUMBER = "invoice_number"
    INVOICE_DATE = "invoice_date"
    DUE_DATE = "due_date"
    INVOICE_AMOUNT = "invoice_amount"
    OUTSTANDING_AMOUNT = "outstanding_amount"
    FX_RATE = "fx_rate"
    FX_RATE_DATE = "fx_rate_date"
    # open realisation entries
    REALISED_AMOUNT = "realised_amount"
    REALISED_ON = "realised_on"
    PAYMENT_REFERENCE = "payment_reference"
    REALISATION_STAGE = "realisation_stage"
    STAGE_REFERENCE = "stage_reference"
    STAGE_DATE = "stage_date"
    DECLARATION_NUMBER = "declaration_number"
    DECLARATION_DATE = "declaration_date"
    # open letters of credit
    LC_NUMBER = "lc_number"
    APPLICANT = "applicant"
    ISSUING_BANK = "issuing_bank"
    LC_AMOUNT = "lc_amount"
    TOLERANCE_PLUS = "tolerance_plus"
    TOLERANCE_MINUS = "tolerance_minus"
    ISSUE_DATE = "issue_date"
    EXPIRY_DATE = "expiry_date"
    EXPIRY_PLACE = "expiry_place"
    PRESENTATION_DAYS = "presentation_days"
    PARTIAL_SHIPMENTS = "partial_shipments"
    DRAWN_AMOUNT = "drawn_amount"
    SETTLED_AMOUNT = "settled_amount"
    LC_STATUS = "lc_status"
    # --- #316 leads (with CONTACT_NAME, LEGAL_NAME as the company, EMAIL, PHONE, COUNTRY, NAME as
    # the product text and QUANTITY as the buyer's words)
    MESSAGE = "message"
    LEAD_REFERENCE = "lead_reference"
    LEAD_SOURCE = "lead_source"


PARTY_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.LEGAL_NAME,
        ImportField.DISPLAY_NAME,
        ImportField.ROLES,
        ImportField.COUNTRY,
        ImportField.TAX_ID,
        ImportField.EMAIL,
        ImportField.WEBSITE,
        ImportField.PHONE,
        ImportField.WHATSAPP,
        ImportField.CONTACT_NAME,
        ImportField.ADDRESS_LINE1,
        ImportField.ADDRESS_LINE2,
        ImportField.CITY,
        ImportField.REGION,
        ImportField.POSTAL_CODE,
        ImportField.DEFAULT_CURRENCY,
        ImportField.PAYMENT_TERMS_DAYS,
        ImportField.NOTES,
    }
)

PRODUCT_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.SKU,
        ImportField.NAME,
        ImportField.DESCRIPTION,
        ImportField.CATEGORY,
        ImportField.HS_CODE,
        ImportField.UNIT,
        ImportField.NET_WEIGHT_PER_UNIT,
        ImportField.WEIGHT_UNIT,
        ImportField.ORIGIN_COUNTRY,
        ImportField.DEFAULT_PACKING,
        ImportField.IS_DG,
    }
)

CONTACT_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.LEGAL_NAME,
        ImportField.TAX_ID,
        ImportField.COUNTRY,
        ImportField.CONTACT_NAME,
        ImportField.TITLE,
        ImportField.EMAIL,
        ImportField.PHONE,
        ImportField.WHATSAPP,
        ImportField.IS_PRIMARY,
        ImportField.NOTES,
    }
)

PRICE_LIST_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.PRICE_LIST_NAME,
        ImportField.CURRENCY,
        ImportField.INCOTERM,
        ImportField.INCOTERM_PLACE,
        ImportField.VALID_FROM,
        ImportField.VALID_TO,
        ImportField.BUYER,
        ImportField.BUYER_TAX_ID,
        ImportField.COUNTRIES,
        ImportField.SKU,
        ImportField.UNIT,
        ImportField.MOQ,
        ImportField.UNIT_PRICE,
        ImportField.PRICE_BREAKS,
        ImportField.ACTIVE,
        ImportField.NOTES,
    }
)

OPEN_ORDER_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.ORDER_NUMBER,
        ImportField.BUYER,
        ImportField.BUYER_TAX_ID,
        ImportField.CUSTOMER_PO_NUMBER,
        ImportField.CUSTOMER_PO_DATE,
        ImportField.PI_NUMBER,
        ImportField.PI_DATE,
        ImportField.CURRENCY,
        ImportField.INCOTERM,
        ImportField.INCOTERM_PLACE,
        ImportField.PAYMENT_TERM,
        ImportField.PAYMENT_METHOD,
        ImportField.LATEST_SHIP_DATE,
        ImportField.SKU,
        ImportField.DESCRIPTION,
        ImportField.QUANTITY,
        ImportField.UNIT,
        ImportField.UNIT_PRICE,
        ImportField.SHIPPED_QUANTITY,
        ImportField.NOTES,
    }
)

OPEN_SHIPMENT_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.SHIPMENT_NUMBER,
        ImportField.TRADE_DIRECTION,
        ImportField.BUYER,
        ImportField.BUYER_TAX_ID,
        ImportField.ORDER_NUMBER,
        ImportField.MODE,
        ImportField.POL,
        ImportField.POD,
        ImportField.ORIGIN_COUNTRY,
        ImportField.DESTINATION_COUNTRY,
        ImportField.INCOTERM,
        ImportField.INCOTERM_PLACE,
        ImportField.PAYMENT_METHOD,
        ImportField.ETD,
        ImportField.ETA,
        ImportField.CONTAINER_NUMBERS,
        ImportField.BL_NUMBER,
        ImportField.OPS_STATE,
        ImportField.DOCUMENTS_STATE,
        ImportField.MONEY_STATE,
        ImportField.REGULATORY_STATE,
        ImportField.SKU,
        ImportField.QUANTITY,
        ImportField.UNIT,
        ImportField.NOTES,
    }
)

OPEN_INVOICE_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.INVOICE_NUMBER,
        ImportField.BUYER,
        ImportField.BUYER_TAX_ID,
        ImportField.ORDER_NUMBER,
        ImportField.SHIPMENT_NUMBER,
        ImportField.CURRENCY,
        ImportField.INVOICE_DATE,
        ImportField.DUE_DATE,
        ImportField.PAYMENT_TERMS_DAYS,
        ImportField.INVOICE_AMOUNT,
        ImportField.OUTSTANDING_AMOUNT,
        ImportField.CUSTOMER_PO_NUMBER,
        ImportField.FX_RATE,
        ImportField.FX_RATE_DATE,
        ImportField.NOTES,
    }
)

OPEN_REALISATION_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.INVOICE_NUMBER,
        ImportField.REALISED_AMOUNT,
        ImportField.REALISED_ON,
        ImportField.PAYMENT_REFERENCE,
        ImportField.REALISATION_STAGE,
        ImportField.STAGE_REFERENCE,
        ImportField.STAGE_DATE,
        ImportField.DECLARATION_NUMBER,
        ImportField.DECLARATION_DATE,
    }
)

OPEN_LC_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.LC_NUMBER,
        ImportField.APPLICANT,
        ImportField.ISSUING_BANK,
        ImportField.CURRENCY,
        ImportField.LC_AMOUNT,
        ImportField.TOLERANCE_PLUS,
        ImportField.TOLERANCE_MINUS,
        ImportField.ISSUE_DATE,
        ImportField.EXPIRY_DATE,
        ImportField.EXPIRY_PLACE,
        ImportField.LATEST_SHIP_DATE,
        ImportField.PRESENTATION_DAYS,
        ImportField.PARTIAL_SHIPMENTS,
        ImportField.DRAWN_AMOUNT,
        ImportField.SETTLED_AMOUNT,
        ImportField.LC_STATUS,
        ImportField.ORDER_NUMBER,
        ImportField.SHIPMENT_NUMBER,
    }
)

# Columns the mapping must include (every one of them).
REQUIRED_FIELDS: dict[ImportKind, frozenset[ImportField]] = {
    ImportKind.PARTIES: frozenset({ImportField.LEGAL_NAME}),
    ImportKind.PRODUCTS: frozenset({ImportField.SKU, ImportField.NAME}),
    ImportKind.CONTACTS: frozenset({ImportField.CONTACT_NAME}),
    ImportKind.PRICE_LISTS: frozenset(
        {
            ImportField.PRICE_LIST_NAME,
            ImportField.CURRENCY,
            ImportField.SKU,
            ImportField.UNIT_PRICE,
        }
    ),
    ImportKind.OPEN_ORDERS: frozenset(
        {
            ImportField.ORDER_NUMBER,
            ImportField.CURRENCY,
            ImportField.INCOTERM,
            ImportField.SKU,
            ImportField.QUANTITY,
            ImportField.UNIT_PRICE,
        }
    ),
    ImportKind.OPEN_SHIPMENTS: frozenset(
        {
            ImportField.SHIPMENT_NUMBER,
            ImportField.DESTINATION_COUNTRY,
            ImportField.INCOTERM,
            ImportField.PAYMENT_METHOD,
            ImportField.OPS_STATE,
        }
    ),
    ImportKind.OPEN_INVOICES: frozenset(
        {
            ImportField.INVOICE_NUMBER,
            ImportField.CURRENCY,
            ImportField.INVOICE_DATE,
            ImportField.INVOICE_AMOUNT,
            ImportField.OUTSTANDING_AMOUNT,
        }
    ),
    ImportKind.OPEN_REALISATIONS: frozenset(
        {
            ImportField.INVOICE_NUMBER,
            ImportField.REALISED_AMOUNT,
            ImportField.REALISED_ON,
            ImportField.REALISATION_STAGE,
        }
    ),
    ImportKind.OPEN_LCS: frozenset(
        {
            ImportField.LC_NUMBER,
            ImportField.CURRENCY,
            ImportField.LC_AMOUNT,
            ImportField.EXPIRY_DATE,
        }
    ),
}

_BUYER = frozenset({ImportField.BUYER, ImportField.BUYER_TAX_ID})

# Groups of columns the mapping must include at least one of.
REQUIRED_ONE_OF: dict[ImportKind, tuple[frozenset[ImportField], ...]] = {
    ImportKind.PARTIES: (),
    ImportKind.PRODUCTS: (),
    ImportKind.CONTACTS: (frozenset({ImportField.LEGAL_NAME, ImportField.TAX_ID}),),
    ImportKind.PRICE_LISTS: (),
    ImportKind.OPEN_ORDERS: (_BUYER,),
    ImportKind.OPEN_SHIPMENTS: (_BUYER,),
    ImportKind.OPEN_INVOICES: (_BUYER,),
    ImportKind.OPEN_REALISATIONS: (),
    ImportKind.OPEN_LCS: (),
}

_FIELDS: dict[ImportKind, frozenset[ImportField]] = {
    ImportKind.PARTIES: PARTY_FIELDS,
    ImportKind.PRODUCTS: PRODUCT_FIELDS,
    ImportKind.CONTACTS: CONTACT_FIELDS,
    ImportKind.PRICE_LISTS: PRICE_LIST_FIELDS,
    ImportKind.OPEN_ORDERS: OPEN_ORDER_FIELDS,
    ImportKind.OPEN_SHIPMENTS: OPEN_SHIPMENT_FIELDS,
    ImportKind.OPEN_INVOICES: OPEN_INVOICE_FIELDS,
    ImportKind.OPEN_REALISATIONS: OPEN_REALISATION_FIELDS,
    ImportKind.OPEN_LCS: OPEN_LC_FIELDS,
}


def fields_for(kind: ImportKind) -> frozenset[ImportField]:
    return _FIELDS[kind]


# --- #316 leads
LEAD_FIELDS: frozenset[ImportField] = frozenset(
    {
        ImportField.LEAD_SOURCE,
        ImportField.LEAD_REFERENCE,
        ImportField.CONTACT_NAME,
        ImportField.LEGAL_NAME,
        ImportField.EMAIL,
        ImportField.PHONE,
        ImportField.COUNTRY,
        ImportField.NAME,
        ImportField.QUANTITY,
        ImportField.MESSAGE,
    }
)
REQUIRED_FIELDS[ImportKind.LEADS] = frozenset()
REQUIRED_ONE_OF[ImportKind.LEADS] = (frozenset({ImportField.EMAIL, ImportField.PHONE}),)
_FIELDS[ImportKind.LEADS] = LEAD_FIELDS

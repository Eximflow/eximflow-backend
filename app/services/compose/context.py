"""The typed data context of a generated document, built ONLY from master data (ADR 0052).

`MasterSnapshot` is a frozen copy of the rows a document draws on (parties and their addresses,
products, the sales order / PI lines, the shipment with its lines, containers, booking and LC
terms). The compose service loads it from the database; nothing in it comes from message text.

`build_view` turns a `ComposeContext` (snapshot + document number and date) into the plain,
pre-formatted values templates print. `shared_fields` lists the values a document of each type must
show exactly as master data has them: the agreement check compares the rendered HTML against it.
"""

from __future__ import annotations

import base64
import re
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from functools import cache
from importlib import resources
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.compose_constants import ComposeDocType
from app.core.constants import TradeDirection
from app.packs.base import DeclarationFacts
from app.packs.document_wording import declarations_for
from app.services.compose import formatting as fmt
from app.services.compose import labels as catalog
from app.services.compose.layout import WORDING_SLOTS, LayoutOptions, amount_in_words
from app.validators.units import convert, normalize_unit

# Only languages whose fonts are vendored: add fa/ur/he together with their catalog and fonts.
RTL_LANGUAGES = frozenset({"ar"})
# Vendored fonts (see fonts/README.md): (family, weight, file). Inlined as `@font-face` data URIs
# only into Arabic documents, so every other document is unchanged and stays small.
_FONT_FILES = (
    ("Amiri", "normal", "Amiri-Regular.woff2"),
    ("Amiri", "bold", "Amiri-Bold.woff2"),
    ("Noto Sans", "normal", "NotoSans-Regular.woff2"),
    ("Noto Sans", "bold", "NotoSans-Bold.woff2"),
)


@cache
def _font_faces() -> tuple[dict[str, str], ...]:
    folder = resources.files("app.services.compose") / "fonts"
    return tuple(
        {
            "family": family,
            "weight": weight,
            "uri": "data:font/woff2;base64,"
            + base64.b64encode((folder / name).read_bytes()).decode("ascii"),
        }
        for family, weight, name in _FONT_FILES
    )


def text_direction(language: str) -> Literal["rtl", "ltr"]:
    return "rtl" if language.split("-", 1)[0] in RTL_LANGUAGES else "ltr"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AddressSnap(_Frozen):
    line1: str
    line2: str | None = None
    city: str
    region: str | None = None
    postal_code: str | None = None
    country: str

    def lines(self) -> list[str]:
        return fmt.address_lines(
            line1=self.line1,
            line2=self.line2,
            city=self.city,
            region=self.region,
            postal_code=self.postal_code,
            country_code=self.country,
        )


class TaxIdSnap(_Frozen):
    type: str
    value: str


class PartySnap(_Frozen):
    id: uuid.UUID | None = None
    name: str
    country: str
    address: AddressSnap | None = None
    tax_ids: list[TaxIdSnap] = Field(default_factory=list)

    def block(self) -> list[str]:
        """Name and address, one entry per printed line."""
        return [self.name, *(self.address.lines() if self.address else [])]


class DGSnap(_Frozen):
    un_number: str
    proper_shipping_name: str
    imdg_class: str
    packing_group: str | None = None
    subsidiary_risks: list[str] = Field(default_factory=list)
    marine_pollutant: bool = False
    flash_point_c: Decimal | None = None
    ems: str | None = None


class LineSnap(_Frozen):
    line_no: int
    packing: str | None = None
    description: str
    hs_code: str | None = None
    quantity: Decimal
    unit: str
    packages_count: int | None = None
    package_type: str | None = None
    net_weight: Decimal | None = None
    gross_weight: Decimal | None = None
    weight_unit: str | None = None
    volume: Decimal | None = None
    volume_unit: str | None = None
    unit_price: Decimal | None = None
    discount: Decimal | None = None
    amount: Decimal | None = None
    origin_country: str | None = None
    marks: str | None = None
    sku: str | None = None
    dg: DGSnap | None = None
    # --- #324 the product's customs description (package labels print it over `description`)
    customs_description: str | None = None


class ContainerSnap(_Frozen):
    id: uuid.UUID | None = None
    number: str | None = None
    size_type: str | None = None
    seals: list[str] = Field(default_factory=list)
    tare_weight: Decimal | None = None
    cargo_weight: Decimal | None = None
    vgm_weight: Decimal | None = None
    weight_unit: str | None = None
    vgm_method: str | None = None
    packages_count: int = 0
    net_weight: Decimal | None = None
    gross_weight: Decimal | None = None
    content_weight_unit: str | None = None


class PackageSnap(_Frozen):
    """One package range of the packing list (SHP-11, ADR 0092), with its row totals."""

    package_from: int
    package_to: int
    count: int
    line_no: int | None = None
    description: str | None = None
    package_type: str | None = None
    marks: str | None = None
    batch: str | None = None
    pallet_no: str | None = None
    container: str | None = None
    quantity: Decimal | None = None
    quantity_unit: str | None = None
    net_weight_kg: Decimal | None = None
    gross_weight_kg: Decimal | None = None
    volume_m3: Decimal | None = None
    dimensions: str | None = None


class PackingTotalsSnap(_Frozen):
    """What the packing list declares in total (a person's override wins over the sum)."""

    packages: int
    net_weight_kg: Decimal | None = None
    gross_weight_kg: Decimal | None = None
    volume_m3: Decimal | None = None
    shipping_marks: str | None = None


class VgmSnap(_Frozen):
    """One container's verified gross mass declaration (SOLAS VI/2, ADR 0091)."""

    container_number: str
    size_type: str | None = None
    seals: list[str] = Field(default_factory=list)
    method: str
    verified_gross_mass: Decimal
    mass_unit: str
    tare_mass: Decimal | None = None
    cargo_mass: Decimal | None = None
    packing_mass: Decimal | None = None
    max_gross_mass: Decimal | None = None
    weighed_at: datetime | None = None
    weighing_place: str | None = None
    weighing_reference: str | None = None
    method_approval_reference: str | None = None
    signatory_name: str
    signatory_position: str | None = None
    signed_at: datetime


class BookingSnap(_Frozen):
    booking_number: str | None = None
    carrier: PartySnap | None = None
    forwarder: PartySnap | None = None
    vessel_name: str | None = None
    voyage_no: str | None = None
    etd: datetime | None = None
    eta: datetime | None = None
    si_cutoff: datetime | None = None
    vgm_cutoff: datetime | None = None
    doc_cutoff: datetime | None = None
    cy_cutoff: datetime | None = None


class LCSnap(_Frozen):
    lc_number: str
    issue_date: date | None = None
    issuing_bank: str | None = None
    # 42C drafts at / 42a drawee (bill of exchange, ADR 0095).
    draft_terms: str | None = None
    drawee: str | None = None
    applicant: str | None = None
    beneficiary: str | None = None
    currency: str
    amount: Decimal
    tolerance_plus_pct: Decimal = Decimal(0)
    tolerance_minus_pct: Decimal = Decimal(0)
    latest_shipment_date: date | None = None
    expiry_date: date
    expiry_place: str | None = None
    goods_description: str | None = None
    port_of_loading: str | None = None
    port_of_discharge: str | None = None
    presentation_days: int = 21
    required_documents: list[str] = Field(default_factory=list)


class OrderTotalsSnap(_Frozen):
    subtotal: Decimal | None = None
    discount_total: Decimal | None = None
    goods: Decimal | None = None
    freight: Decimal | None = None
    insurance: Decimal | None = None
    total: Decimal
    advance: Decimal | None = None


class BankSnap(_Frozen):
    """The workspace's default account of the document's currency (ADR 0078), as printed."""

    currency: str
    account_holder: str
    bank_name: str
    bank_address: str | None = None
    account_number: str | None = None
    iban: str | None = None
    swift_bic: str | None = None
    routing_code: str | None = None
    routing_type: str | None = None
    ad_code: str | None = None
    intermediary_bank: str | None = None
    intermediary_swift: str | None = None


class SignatorySnap(_Frozen):
    name: str
    designation: str
    # Whose uploaded signature prints (a member of the workspace), when there is one.
    membership_id: uuid.UUID | None = None


class BillSnap(_Frozen):
    """What a bill of exchange and the bank covering letter print about the drawing (ADR 0095),
    derived from the LC (42C drafts at, 42a drawee) or the payment terms, and the company's
    bank. A person may change these values through the document's data."""

    tenor: str
    drawee_lines: list[str] = Field(default_factory=list)
    # "THE ORDER OF <our bank>" or "OURSELVES".
    payee: str
    drawn_under: str | None = None
    # D/P, D/A, CAD or LC: how the bank releases the documents.
    collection_terms: str | None = None
    instructions: list[str] = Field(default_factory=list)


class EnclosureSnap(_Frozen):
    """A document sent to the bank with the covering letter."""

    type_code: str
    name: str
    number: str | None = None
    originals: int = Field(default=1, ge=0, le=10)
    copies: int = Field(default=2, ge=0, le=20)


class StatementSnap(_Frozen):
    """One statement a beneficiary certificate certifies (ADR 0124)."""

    # Where it comes from: an LC 46A document clause, an LC 47A condition, or the buyer's own
    # document requirements (PTY-08).
    source: Literal["lc_46a", "lc_47a", "buyer"]
    # "46A 3": the clause it answers, printed small under the statement.
    reference: str | None = None
    # The LC's own words, kept so the statement can be compared with them.
    clause: str | None = None
    text: Annotated[str, Field(min_length=1, max_length=4000)]


# --- #128 destination requirements (ADR 0285)
class RequirementStatementSnap(_Frozen):
    """A statement a destination requirement asks to print (the AU packaging declaration on the
    invoice ...), and the document types that print it."""

    code: str
    text: Annotated[str, Field(min_length=1, max_length=2000)]
    document_types: list[str] = Field(default_factory=list)


def requirement_statements(ctx: ComposeContext) -> list[str]:
    """The statements this document prints, in requirement order."""
    doc = ctx.doc_type.value
    return [s.text for s in ctx.master.requirement_statements if doc in s.document_types]


# --- end #128


class CertificateSnap(_Frozen):
    """A beneficiary certificate: its title as the credit names it, and what it certifies."""

    title: Annotated[str, Field(min_length=1, max_length=200)]
    statements: Annotated[list[StatementSnap], Field(min_length=1, max_length=50)]


class TransportDocSnap(_Frozen):
    """The shipment's transport document (BL, AWB...) as recorded (ADR 0090)."""

    type_code: str
    number: str | None = None
    issue_date: date | None = None
    on_board_date: date | None = None
    status: str | None = None


class AdviceSnap(_Frozen):
    """What a shipment advice says beyond the shipment itself (ADR 0124)."""

    transport_document: TransportDocSnap | None = None
    # Under the agreed terms the buyer insures the main carriage: the advice is their notice
    # to arrange cover (Incoterms® 2020 A10).
    buyer_insures: bool = False
    # What the credit (46A/47A) asks a shipment advice to say or where to send it.
    lc_clauses: list[str] = Field(default_factory=list)


class DeclarationSnap(_Frozen):
    """A declaration the document prints, from the issuing company's country pack (ADR 0124)."""

    code: str
    text: str
    # The label catalog key of a translatable version (generic wording only).
    label: str | None = None


class LcTermsClauseSnap(_Frozen):
    tag: str
    label: str
    text: str


class LcTermsDocumentSnap(_Frozen):
    code: str
    name: str
    wording: str
    originals: int = 1
    copies: int = 0


class LcTermsSnap(_Frozen):
    """The LC terms we ask the buyer to open (ADR 0137): our terms sheet record."""

    ref: str
    revision: int
    clauses: list[LcTermsClauseSnap] = Field(default_factory=list)
    documents: list[LcTermsDocumentSnap] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)


class AnalysisRowSnap(_Frozen):
    """One parameter of a certificate of analysis: the spec line and the batch's result."""

    parameter: str
    method: str | None = None
    unit: str | None = None
    # The limits as printed ("99.5 to 100.5 %", "Complies").
    specification: str
    # As reported ("99.82", "< 0.05"); None when the parameter wasn't tested.
    result: str | None = None
    result_unit: str | None = None
    # pass / fail / reported / not_evaluated; None when not tested.
    outcome: str | None = None


class AnalysisSnap(_Frozen):
    """What a certificate of analysis prints (ADR 0135): the batch, the spec version and the
    results of one completed quality check."""

    inspection_ref: str
    product_name: str
    sku: str
    grade: str
    spec_revision: int
    spec_title: str | None = None
    cas_number: str | None = None
    batch_number: str | None = None
    manufactured_on: date | None = None
    expires_on: date | None = None
    inspected_on: date
    quantity: Decimal | None = None
    quantity_unit: str | None = None
    tested_by: str | None = None
    rows: list[AnalysisRowSnap] = Field(default_factory=list)
    # pass / fail / incomplete, and a concession when failed goods were accepted.
    outcome: str
    concession: str | None = None
    remarks: str | None = None


# --- #291 rrq letter (ADR 0375): what the letter to the bank prints about one request
class RealisationLetterDeclarationSnap(_Frozen):
    ref: str
    declared_on: date | None = None


class RealisationLetterInvoiceSnap(_Frozen):
    ref: str
    issue_date: date
    currency: str
    total: Decimal
    outstanding: Decimal


class RealisationLetterSnap(_Frozen):
    request_ref: str
    kind: Literal["extension", "write_off", "reduction"]
    reason: str
    currency: str | None = None
    # Write-off / reduction: the amount asked, exactly as the request holds it.
    amount: Decimal | None = None
    # Extension: the new deadline asked for and the deadline now in force.
    requested_date: date | None = None
    current_deadline: date | None = None
    outstanding: Decimal
    authority: str | None = None
    letter_template: str | None = None
    declarations: list[RealisationLetterDeclarationSnap] = Field(default_factory=list)
    invoices: list[RealisationLetterInvoiceSnap] = Field(default_factory=list)
    # The pack rule's `required_documents`, as an enclosure list.
    enclosures: list[str] = Field(default_factory=list)


# --- end #291 rrq letter


# --- #274 container load plan (ADR 0356): what the CLP document prints
class LoadLineSnap(_Frozen):
    line_no: int
    description: str
    packages: int
    gross_weight_kg: Decimal
    volume_cbm: Decimal | None = None
    imdg_class: str | None = None


class ContainerLoadSnap(_Frozen):
    number: str | None = None
    size_type: str | None = None
    packages: int
    gross_weight_kg: Decimal
    volume_cbm: Decimal | None = None
    max_payload_kg: Decimal | None = None
    internal_volume_cbm: Decimal | None = None
    payload_utilisation_pct: Decimal | None = None
    volume_utilisation_pct: Decimal | None = None
    lines: list[LoadLineSnap] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class LoadPlanSnap(_Frozen):
    containers: list[ContainerLoadSnap] = Field(default_factory=list)
    unassigned_packages: int = 0
    warnings: list[str] = Field(default_factory=list)


# --- end #274


# --- #324 package labels (ADR 0360): what the LABELS document prints
class LabelSnap(_Frozen):
    """One label: one package ("21 / 30") or one pallet with the packages it holds."""

    package_no: int | None = None  # None on a pallet label
    package_total: int
    pallet_no: str | None = None
    packages_text: str = ""  # a pallet's packages ("1-5, 9"); the package number otherwise
    package_count: int = 1
    marks: str | None = None
    description: str | None = None
    batch: str | None = None
    net_weight_kg: Decimal | None = None  # per package; a pallet label's is the pallet's sum
    gross_weight_kg: Decimal | None = None
    dg_lines: list[str] = Field(default_factory=list)


class LabelsSnap(_Frozen):
    labels: list[LabelSnap] = Field(default_factory=list)
    per: str = "package"
    labels_per_page: int = 4
    page_size: str = "A4"
    consignee: str = ""
    destination: str = ""
    # The buyer's own labelling instructions (party document requirements), printed on every label.
    buyer_labelling: str | None = None


# --- end #324


# --- #678 shipper declarations (ADR 0710)
class WoodPackagingSnap(_Frozen):
    """The NWPD's statement, from the shipment's packing material. The ISPM 15 mark details are
    not stored on the shipment: they start empty and a person fills them in the data editor."""

    statement: Literal["no_wood", "ispm15_treated"]
    treatment: str | None = Field(default=None, max_length=10)  # "HT" | "MB" as written
    mark_country: str | None = Field(default=None, max_length=2)  # ISO 3166 alpha-2
    mark_producer: str | None = Field(default=None, max_length=40)


# --- end #678 shipper declarations


# --- #233 si draft (ADR 0353)
class SiParticularsSnap(_Frozen):
    """What a person corrected on the shipping instructions that has no other place in the
    snapshot (edited consignee, notify and places print through their own fields). A value that
    is not set prints nothing: an SI nobody edited renders exactly as before."""

    shipper_lines: list[str] | None = None
    also_notify_lines: list[str] = Field(default_factory=list)
    transport_document_type: str | None = None
    bl_form: str | None = None
    originals_count: int | None = None
    copies_count: int | None = None
    freight_terms: str | None = None
    freight_payable_at: str | None = None
    shipping_marks_lines: list[str] = Field(default_factory=list)
    lc_clauses_lines: list[str] = Field(default_factory=list)
    special_instructions_lines: list[str] = Field(default_factory=list)


# --- end #233


# --- #220 dg declaration (ADR 0352): what a person added to the products' DG data
class DgDeclarationLineSnap(_Frozen):
    """One DG line's declaration details, by the shipment line's number."""

    line_no: int
    technical_name: str | None = None
    limited_quantity: bool = False
    net_quantity: Decimal | None = None
    net_quantity_unit: str | None = None
    containers: list[str] = Field(default_factory=list)


class DgDeclarationSnap(_Frozen):
    """The declaration a DGD prints: the 24-hour emergency contact, the signatory, the place of
    signing, the container packing certificate's signatory and the per-line details."""

    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None
    signatory_name: str | None = None
    signatory_position: str | None = None
    place_of_signing: str | None = None
    packing_certificate_name: str | None = None
    additional_information: str | None = None
    lines: list[DgDeclarationLineSnap] = Field(default_factory=list)


# --- end #220


# --- #686 preferential CoO draft (ADR 0713 "Draft print and criteria"): the form's boxes
class OriginBoxSnap(_Frozen):
    no: str
    label: str
    # What the box carries (`ORIGIN_BOX_KEYS`); None prints the box empty.
    key: str | None = None
    value: list[str] = Field(default_factory=list)


class OriginItemSnap(_Frozen):
    item_no: int
    # The shipment line it comes from, for the shared-field markers.
    line_no: int
    marks: str | None = None
    packages_description: str
    hs_code: str | None = None
    origin_criterion: str | None = None
    quantity_gross_weight: str | None = None
    fob_value: str | None = None


# --- end #686


# --- #317 origin certificates (ADR 0359): what the CoO data sheet prints of the certificate
class OriginCertificateLineSnap(_Frozen):
    line_no: int
    description: str
    hs_code: str | None = None
    origin_country: str
    origin_criterion: str | None = None


class OriginCertificateSnap(_Frozen):
    kind: Literal["non_preferential", "preferential"]
    form_code: str
    form_name: str
    agreement_code: str | None = None
    issuing_body: str | None = None
    exporting_country: str
    importing_country: str
    status: str
    applied_on: date | None = None
    application_ref: str | None = None
    certificate_no: str | None = None
    issued_on: date | None = None
    lines: list[OriginCertificateLineSnap] = Field(default_factory=list)
    # --- #686 the form's own layout (empty unless the certificate is preferential on a form
    # with boxes)
    boxes: list[OriginBoxSnap] = Field(default_factory=list)
    items: list[OriginItemSnap] = Field(default_factory=list)
    declaration: str | None = None
    # --- end #686


# --- end #317


# --- #252 insurance declarations (ADR 0354 "Declarations"): what the INS prints of the declaration
class InsuranceDeclarationSnap(_Frozen):
    ref: str
    policy_no: str
    insurer: str
    clauses: list[str] = Field(default_factory=list)
    status: str
    certificate_no: str | None = None
    currency: str
    cif_value: Decimal
    uplift_pct: Decimal
    insured_value: Decimal
    premium: Decimal


# --- end #252


# --- #66 invoice legends
class EInvoiceSnap(_Frozen):
    """The e-invoice reference the invoice carries (obtained elsewhere; EximFlow never issues
    one), with what the scheme calls it ("IRN") and the QR payload when the scheme gave one."""

    scheme: str
    label: str
    reference: str
    qr: str | None = None


class InvoiceTaxSnap(_Frozen):
    """What a CI or PI prints about its invoice's tax treatment (ADR 0230, 0281). `source` says
    where the legend came from: the treatment snapshot taken when the invoice was finalised, or
    the seller pack's current treatment (a draft); None when the invoice has no treatment."""

    source: Literal["snapshot", "pack"] | None = None
    treatment_code: str | None = None
    legend: str | None = None
    legal_basis: str | None = None
    legend_verbatim: bool = False
    e_invoice: EInvoiceSnap | None = None

    @property
    def has_treatment(self) -> bool:
        return self.source is not None

    @property
    def replaces_declarations(self) -> bool:
        """The legend prints, so it replaces the declarations it supersedes. A treatment without
        a legend (a snapshot with none, or a pack treatment that has none) prints nothing, so
        the old declarations stay: the document carries exactly one endorsement either way."""
        return self.legend is not None


# --- end #66


# --- #116 export-control legend
class ExportControlLineSnap(_Frozen):
    line_no: int
    regime: str
    code: str


class ExportControlSnap(_Frozen):
    """What a CI or PI prints for its controlled lines (ADR 0284): the legend of the regime's
    export-control treatment (the US Destination Control Statement) and each controlled line's
    code as classified."""

    legend: str | None = None
    lines: list[ExportControlLineSnap] = Field(default_factory=list)


# --- end #116


# --- #679 pack documents (ADR 0710): a pack-only document's form, rows in the form's order.
class PackFormRowSnap(_Frozen):
    key: str | None = None
    label: str
    # Filled from master data, else None (the person fills it in the data editor).
    value: str | None = None


# --- #680 one inward remittance (IRM) allocated to the shipment, in the remittance's currency.
_Date = date  # the field below is named `date`


class PackFormItemSnap(_Frozen):
    reference: str
    date: _Date | None = None
    currency: str
    amount: Decimal
    declaration_ref: str | None = None
    port_code: str | None = None


# --- end #680


class PackFormSnap(_Frozen):
    doc_type: str
    purpose: str | None = None
    title: str
    rows: list[PackFormRowSnap]
    declaration: str | None = None
    verified: bool = False
    # --- #680 a letter's addressee (the customs broker, the AD bank) and the IRM table; empty
    # elsewhere
    addressee: list[str] = Field(default_factory=list)
    items: list[PackFormItemSnap] = Field(default_factory=list)
    # --- end #680


# --- end #679


# --- #685 REX statements on origin (ADR 0713): the statement the CI prints, placeholders filled
class OriginStatementSnap(_Frozen):
    form_code: str
    agreement_code: str | None = None
    rex_number: str
    text: str


# --- end #685


class MasterSnapshot(_Frozen):
    """Every value a generated document may print, copied from master data."""

    # A quotation or purchase order prints our company as `seller` (the issuer, on the
    # letterhead) and the counterparty as `buyer`; the templates label them (ADR 0089). A
    # certificate of analysis is issued by us (`seller`) about one inspection (ADR 0135).
    subject: Literal[
        "shipment",
        "sales_order",
        "quotation",
        "purchase_order",
        "inspection",
        "realisation_request",  # --- #291
    ]
    trade_direction: str = "export"
    seller: PartySnap
    letterhead_lines: list[str] = Field(default_factory=list)
    buyer: PartySnap
    # The exact consignee / notify block (e.g. "TO THE ORDER OF <bank>" under an LC), else the
    # party's name and address.
    consignee_lines: list[str]
    notify_lines: list[str] = Field(default_factory=list)
    shipment_ref: str | None = None
    sales_order_ref: str | None = None
    pi_number: str | None = None
    pi_date: date | None = None
    customer_po_number: str | None = None
    customer_po_date: date | None = None
    # Quotation (QUO-04) and supplier purchase order (PO-03) references.
    quotation_ref: str | None = None
    quotation_revision: int | None = None
    valid_until: date | None = None
    purchase_order_ref: str | None = None
    cargo_ready_date: date | None = None
    ship_to_lines: list[str] = Field(default_factory=list)
    incoterm: str | None = None
    incoterm_place: str | None = None
    payment_terms: str | None = None
    payment_method: str | None = None
    currency: str | None = None
    mode: str | None = None
    pol: str | None = None
    pod: str | None = None
    pol_name: str | None = None
    pod_name: str | None = None
    place_of_receipt: str | None = None
    place_of_delivery: str | None = None
    origin_country: str | None = None
    destination_country: str | None = None
    lines: list[LineSnap] = Field(default_factory=list)
    containers: list[ContainerSnap] = Field(default_factory=list)
    booking: BookingSnap | None = None
    lc: LCSnap | None = None
    totals: OrderTotalsSnap | None = None
    latest_ship_date: date | None = None
    partial_shipment_allowed: bool | None = None
    transhipment_allowed: bool | None = None
    # Company setup (ADR 0078): the account buyers pay into and who signs.
    bank: BankSnap | None = None
    signatory: SignatorySnap | None = None
    # The packing list (ADR 0092) and a container's VGM declaration (ADR 0091), when drafted.
    packages: list[PackageSnap] = Field(default_factory=list)
    packing: PackingTotalsSnap | None = None
    vgm: VgmSnap | None = None
    # Bill of exchange and bank covering letter (ADR 0095).
    bill: BillSnap | None = None
    enclosures: list[EnclosureSnap] = Field(default_factory=list)
    # Declarations from the country pack (ADR 0124). None: the data predates them, and the
    # document prints the `_global` ones for its type.
    declarations: list[DeclarationSnap] | None = None
    # Advances received for the order (ADR 0121) that this shipment's invoice deducts: the CI
    # shows them taken off the total, the bill of exchange and covering letter draw what is left
    # (ISBP 745: an invoice may show a deduction for an advance payment).
    advance_received: Decimal | None = None
    # The shipment's current commercial invoice, which certificates and advices quote.
    invoice_number: str | None = None
    invoice_date: date | None = None
    # Beneficiary certificate and shipment advice (ADR 0124).
    certificate: CertificateSnap | None = None
    advice: AdviceSnap | None = None
    # The LC terms sheet (ADR 0137).
    lc_terms: LcTermsSnap | None = None
    # Certificate of analysis (ADR 0135).
    analysis: AnalysisSnap | None = None
    # --- #291 the letter to the bank about a realisation request; None on other documents
    realisation_letter: RealisationLetterSnap | None = None
    # --- #128: statements destination requirements print on documents (ADR 0285).
    requirement_statements: list[RequirementStatementSnap] = Field(default_factory=list)
    # --- #274 the container load plan (CLP)
    load_plan: LoadPlanSnap | None = None
    # --- #233 si draft: the shipping instructions' own particulars; None on every other document
    # and on an SI nobody edited.
    si: SiParticularsSnap | None = None
    # --- #220 dg declaration: the DGD's own declaration; None on every other document.
    dg_declaration: DgDeclarationSnap | None = None
    # --- #324 package labels
    labels: LabelsSnap | None = None
    # --- #317 the shipment's latest certificate of origin not cancelled; None on other documents
    origin_certificate: OriginCertificateSnap | None = None
    # --- #678 the wood packaging declaration's statement and ISPM 15 mark; None on other documents
    wood_packaging: WoodPackagingSnap | None = None
    # --- #646 the SLI's addressee: the shipment's forwarder, else the booking's carrier
    addressee: PartySnap | None = None

    # --- #252 the shipment's live insurance declaration; None on other documents and without one
    insurance_declaration: InsuranceDeclarationSnap | None = None
    # --- #66 invoice legends: the CI's or PI's invoice's tax legend and e-invoice reference; None
    # on other documents, without an invoice, and in data saved before it (old declarations).
    invoice_tax: InvoiceTaxSnap | None = None
    # --- #116 export-control legend: the controlled lines' legend and codes on a CI or PI; None
    # on other documents, without a regime that has a legend, and in data saved before it.
    export_control: ExportControlSnap | None = None
    # --- #679 the pack document's form (EVD...); None on every other document
    pack_form: PackFormSnap | None = None
    # --- #685 the CI's statement on origin (REX); None on every other document and without one
    origin_statement: OriginStatementSnap | None = None


class BuyerVariantRef(_Frozen):
    """Which buyer variant a document applied (#311), recorded so a revision can tell."""

    id: uuid.UUID
    version: int
    notes: list[str] = Field(default_factory=list)


class ComposeContext(_Frozen):
    """The typed data context one document is rendered from."""

    doc_type: ComposeDocType
    doc_number: str
    doc_date: date
    master: MasterSnapshot
    # Goods description harmonised with LC field 45A (deterministic: 45A verbatim), when an LC
    # applies to an invoice; otherwise the line descriptions are used.
    goods_description: str | None = None
    # --- #311 buyer variant: the buyer's layout switches (defaults = today's output), wording by
    # slot (plain text, printed escaped) and which variant was applied (None: none).
    layout: LayoutOptions = Field(default_factory=LayoutOptions)
    buyer_wording: dict[str, str] = Field(default_factory=dict)
    buyer_variant: BuyerVariantRef | None = None


# ---------------------------------------------------------------- derived values


def kg(value: Decimal, unit: str) -> Decimal:
    code = normalize_unit(unit).value or unit
    return convert(value, code, "KGM")


def weight_totals_kg(lines: list[LineSnap]) -> tuple[Decimal | None, Decimal | None]:
    """(net, gross) in kilograms; None when any line lacks that weight."""

    def total(attr: str) -> Decimal | None:
        values = [(getattr(line, attr), line.weight_unit) for line in lines]
        if not values or any(v is None or u is None for v, u in values):
            return None
        return sum((kg(v, u) for v, u in values if v is not None and u is not None), Decimal(0))

    return total("net_weight"), total("gross_weight")


def packages_total(lines: list[LineSnap]) -> int | None:
    counts = [line.packages_count for line in lines]
    if not counts or any(c is None for c in counts):
        return None
    return sum(c for c in counts if c is not None)


def goods_total(master: MasterSnapshot) -> Decimal | None:
    """The invoice total: the order's stored total (PI), else the sum of printed line amounts."""
    if master.totals is not None:
        return master.totals.total
    if master.currency is None or not master.lines:
        return None
    amounts = [line.amount for line in master.lines]
    if any(a is None for a in amounts):
        return None
    return sum((fmt.round_money(a, master.currency) for a in amounts if a is not None), Decimal(0))


def advance_deducted(master: MasterSnapshot) -> Decimal | None:
    """The advance the invoice takes off its total (never more than the total), or None."""
    total = goods_total(master)
    if not master.advance_received or master.advance_received <= 0 or total is None:
        return None
    return min(master.advance_received, total)


def amount_drawn(master: MasterSnapshot) -> Decimal | None:
    """What a bill of exchange or covering letter draws: the total less the advance received."""
    total = goods_total(master)
    if total is None:
        return None
    return total - (advance_deducted(master) or Decimal(0))


def single_hs(lines: list[LineSnap]) -> str | None:
    codes = {line.hs_code for line in lines if line.hs_code}
    if len(codes) == 1 and all(line.hs_code for line in lines):
        return codes.pop()
    return None


def equipment(containers: list[ContainerSnap]) -> dict[str, int]:
    return dict(Counter(c.size_type for c in containers if c.size_type))


def default_goods_description(ctx: ComposeContext) -> str:
    if ctx.goods_description:
        return ctx.goods_description
    return "; ".join(line.description for line in ctx.master.lines)


# ---------------------------------------------------------------- the template view


def _party_view(party: PartySnap | None) -> dict[str, Any] | None:
    if party is None:
        return None
    return {
        "name": party.name,
        "address": party.address.lines() if party.address else [],
        "block": party.block(),
        "country": party.country,
        "country_name": fmt.country_name(party.country),
        "tax_ids": [{"type": t.type, "value": t.value} for t in party.tax_ids],
    }


def _measure(value: Decimal | None) -> str:
    return fmt.plain(value) if value is not None else ""


def default_declarations(ctx: ComposeContext) -> list[DeclarationSnap]:
    """The `_global` declarations of the document's type, for data saved before declarations
    were part of it (nothing about the company is known there)."""
    try:
        direction = TradeDirection(ctx.master.trade_direction)
    except ValueError:
        direction = TradeDirection.EXPORT
    facts = DeclarationFacts(document_type=ctx.doc_type.value, trade_direction=direction)
    return [
        DeclarationSnap(code=d.code, text=d.text, label=d.label)
        for d in declarations_for(None, facts)
    ]


def _declaration_text(d: DeclarationSnap, language: str) -> str:
    if d.label is None:
        return d.text
    try:
        return catalog.text(language, d.label)
    except KeyError:
        return d.text


def build_view(
    ctx: ComposeContext,
    *,
    logo_data_uri: str | None = None,
    letterhead_data_uri: str | None = None,
    signature_data_uri: str | None = None,
    language: str = catalog.DEFAULT_LANGUAGE,
) -> dict[str, Any]:
    """Pre-formatted, JSON-like values: templates print them, they never compute. Words the
    data carries as codes (yes/no, VGM methods) print in `language`."""
    m = ctx.master
    cur = m.currency or ""
    words = catalog.labels(language)
    doc_lang = catalog.supported(language) or catalog.DEFAULT_LANGUAGE
    declarations = m.declarations if m.declarations is not None else default_declarations(ctx)

    def money(value: Decimal | None) -> str:
        return fmt.money(value, cur) if value is not None and cur else ""

    def rate(line: LineSnap) -> str:
        if line.unit_price is not None:
            return fmt.unit_price(line.unit_price)
        if ctx.doc_type is ComposeDocType.CI and line.amount is not None and line.quantity > 0:
            return fmt.unit_price(line.amount / line.quantity)
        return ""

    net_kg, gross_kg = weight_totals_kg(m.lines)
    total = goods_total(m)
    # Only the presentation view changes. Trade records retain their exact quantity
    # and UN/CEFACT unit, including when used in other regulatory documents.
    buyer_quote = ctx.doc_type is ComposeDocType.QUOTATION
    unit_labels = {"KGM": "kg", "GRM": "g", "TNE": "t", "LTR": "L", "MTR": "m", "MTQ": "m³"}
    lines = [
        {
            "no": line.line_no,
            "sku": line.sku or "",
            "description": line.description,
            "packing": line.packing or "",
            "hs_code": line.hs_code or "",
            "quantity": f"{Decimal(fmt.plain(line.quantity)):,f}"
            if buyer_quote
            else fmt.plain(line.quantity),
            "unit": unit_labels.get(line.unit, line.unit) if buyer_quote else line.unit,
            "packages": str(line.packages_count) if line.packages_count is not None else "",
            "package_type": line.package_type or "",
            "net_weight": _measure(line.net_weight),
            "gross_weight": _measure(line.gross_weight),
            "weight_unit": line.weight_unit or "",
            "volume": _measure(line.volume),
            "volume_unit": line.volume_unit or "",
            "unit_price": rate(line),
            "amount": money(line.amount),
            "origin": fmt.country_name(line.origin_country),
            "marks": line.marks or "",
            "dg": line.dg.model_dump(mode="json") if line.dg else None,
        }
        for line in m.lines
    ]
    containers = [
        {
            "number": c.number or "",
            "size_type": c.size_type or "",
            "seals": ", ".join(c.seals),
            "tare_weight": _measure(c.tare_weight),
            "cargo_weight": _measure(c.cargo_weight),
            "vgm_weight": _measure(c.vgm_weight),
            "weight_unit": c.weight_unit or "",
            "vgm_method": c.vgm_method or "",
            "packages": str(c.packages_count),
            "net_weight": _measure(c.net_weight),
            "gross_weight": _measure(c.gross_weight),
            "content_weight_unit": c.content_weight_unit or "",
        }
        for c in m.containers
    ]
    booking = m.booking
    lc = m.lc
    t = m.totals
    packages = packages_total(m.lines)
    volume: Decimal | None = None
    if m.packing is not None:
        # The packing list's declared totals are what a packing list prints.
        packages = m.packing.packages
        net_kg = m.packing.net_weight_kg if m.packing.net_weight_kg is not None else net_kg
        gross_kg = m.packing.gross_weight_kg if m.packing.gross_weight_kg is not None else gross_kg
        volume = m.packing.volume_m3
    return {
        "doc": {
            "type": ctx.doc_type.value,
            "number": ctx.doc_number,
            "date": fmt.iso_date(ctx.doc_date),
            "lang": doc_lang,
            "dir": text_direction(doc_lang),
            "font_faces": [dict(face) for face in _font_faces()] if doc_lang == "ar" else [],
            "statements": requirement_statements(ctx),  # --- #128
            "tax": tax_view(m.invoice_tax),  # --- #66
            "export_control": export_control_view(m.export_control),  # --- #116
        },
        "letterhead": {
            "lines": list(m.letterhead_lines),
            "logo": logo_data_uri,
            "image": letterhead_data_uri,
        },
        "bank": m.bank.model_dump(mode="json") if m.bank else None,
        "signatory": (
            {
                "name": m.signatory.name,
                "designation": m.signatory.designation,
                "signature": signature_data_uri,
            }
            if m.signatory
            else None
        ),
        "seller": _party_view(m.seller),
        "buyer": _party_view(m.buyer),
        "consignee": {"lines": list(m.consignee_lines), "text": "\n".join(m.consignee_lines)},
        "notify": {"lines": list(m.notify_lines), "text": "\n".join(m.notify_lines)},
        "refs": {
            "shipment": m.shipment_ref or "",
            "sales_order": m.sales_order_ref or "",
            "pi_number": m.pi_number or "",
            "pi_date": fmt.iso_date(m.pi_date),
            "customer_po": m.customer_po_number or "",
            "customer_po_date": fmt.iso_date(m.customer_po_date),
            "quotation": m.quotation_ref or "",
            "revision": str(m.quotation_revision) if m.quotation_revision else "",
            "valid_until": fmt.iso_date(m.valid_until),
            "purchase_order": m.purchase_order_ref or "",
            "cargo_ready_date": fmt.iso_date(m.cargo_ready_date),
            "ship_to_lines": list(m.ship_to_lines),
            "invoice_number": m.invoice_number or "",
            "invoice_date": fmt.iso_date(m.invoice_date),
        },
        "terms": {
            "incoterm": m.incoterm or "",
            "incoterm_place": m.incoterm_place or "",
            "payment_terms": m.payment_terms or "",
            "payment_method": m.payment_method or "",
            "currency": cur,
            "latest_ship_date": fmt.iso_date(m.latest_ship_date),
            "partial_shipment": _yes_no(m.partial_shipment_allowed, words),
            "transhipment": _yes_no(m.transhipment_allowed, words),
        },
        "transport": {
            "mode": m.mode or "",
            "pol": m.pol or "",
            "pod": m.pod or "",
            "pol_name": m.pol_name or "",
            "pod_name": m.pod_name or "",
            "place_of_receipt": m.place_of_receipt or "",
            "place_of_delivery": m.place_of_delivery or "",
            "origin_country": fmt.country_name(m.origin_country),
            "destination_country": fmt.country_name(m.destination_country),
            "vessel": (booking.vessel_name or "") if booking else "",
            "voyage": (booking.voyage_no or "") if booking else "",
            "booking_number": (booking.booking_number or "") if booking else "",
            "etd": fmt.iso_date(booking.etd) if booking else "",
            "eta": fmt.iso_date(booking.eta) if booking else "",
            "si_cutoff": fmt.iso_datetime(booking.si_cutoff) if booking else "",
            "vgm_cutoff": fmt.iso_datetime(booking.vgm_cutoff) if booking else "",
            "doc_cutoff": fmt.iso_datetime(booking.doc_cutoff) if booking else "",
            "carrier": _party_view(booking.carrier) if booking else None,
            "forwarder": _party_view(booking.forwarder) if booking else None,
        },
        "goods": {"description": default_goods_description(ctx)},
        "lines": lines,
        "containers": containers,
        "totals": {
            "subtotal": money(t.subtotal) if t else "",
            "discount": money(t.discount_total) if t and t.discount_total else "",
            "freight": money(t.freight) if t and t.freight is not None else "",
            "insurance": money(t.insurance) if t and t.insurance is not None else "",
            "advance": money(t.advance) if t and t.advance is not None else "",
            "amount": money(total),
            # An advance received, taken off the invoice; what is left is due and drawn.
            "advance_received": money(advance_deducted(m)),
            "amount_due": money(amount_drawn(m)) if advance_deducted(m) else "",
            "amount_drawn": money(amount_drawn(m)),
            "net_weight_kg": _measure(net_kg),
            "gross_weight_kg": _measure(gross_kg),
            "packages": str(packages) if packages is not None else "",
            "container_count": str(len(m.containers)),
            "volume_m3": _measure(volume),
        },
        "packages": [_package_view(p) for p in m.packages],
        "packing": (
            {"shipping_marks": m.packing.shipping_marks or ""} if m.packing is not None else None
        ),
        "vgm": _vgm_view(m.vgm, words),
        "declarations": [
            {"code": d.code, "text": _declaration_text(d, language)} for d in declarations
        ],
        "certificate": (
            {
                "title": m.certificate.title,
                "statements": [
                    {"text": st.text, "reference": st.reference or "", "source": st.source}
                    for st in m.certificate.statements
                ],
            }
            if m.certificate
            else None
        ),
        "advice": _advice_view(m.advice),
        "analysis": _analysis_view(m.analysis, words),
        "realisation_letter": _realisation_letter_view(m.realisation_letter, words),  # --- #291
        "load_plan": _load_plan_view(m.load_plan),  # --- #274
        "bill": (
            {
                "tenor": m.bill.tenor,
                "drawee": list(m.bill.drawee_lines),
                "payee": m.bill.payee,
                "drawn_under": m.bill.drawn_under or "",
                "collection_terms": m.bill.collection_terms or "",
                "instructions": list(m.bill.instructions),
                "amount_words": fmt.amount_in_words(drawn, cur)
                if (drawn := amount_drawn(m)) is not None and cur
                else "",
            }
            if m.bill
            else None
        ),
        "enclosures": [
            {
                "type": e.type_code,
                "name": e.name,
                "number": e.number or "",
                "originals": str(e.originals),
                "copies": str(e.copies),
            }
            for e in m.enclosures
        ],
        "lc_terms": (
            {
                "ref": m.lc_terms.ref,
                "revision": str(m.lc_terms.revision),
                "clauses": [c.model_dump() for c in m.lc_terms.clauses],
                "documents": [
                    {**d.model_dump(), "originals": str(d.originals), "copies": str(d.copies)}
                    for d in m.lc_terms.documents
                ],
                "conditions": list(m.lc_terms.conditions),
            }
            if m.lc_terms
            else None
        ),
        "lc": (
            {
                "number": lc.lc_number,
                "issue_date": fmt.iso_date(lc.issue_date),
                "issuing_bank": lc.issuing_bank or "",
                "applicant": lc.applicant or "",
                "beneficiary": lc.beneficiary or "",
                "amount": fmt.money(lc.amount, lc.currency),
                "currency": lc.currency,
                "expiry_date": fmt.iso_date(lc.expiry_date),
                "expiry_place": lc.expiry_place or "",
                "latest_shipment_date": fmt.iso_date(lc.latest_shipment_date),
                "goods_description": lc.goods_description or "",
                "presentation_days": str(lc.presentation_days),
                "required_documents": list(lc.required_documents),
            }
            if lc
            else None
        ),
        "si": _si_view(m.si, words),  # --- #233
        "dg_declaration": _dg_declaration_view(m.dg_declaration, words),  # --- #220
        "labels": labels_view(m.labels),  # --- #324
        "origin_certificate": _origin_certificate_view(
            m.origin_certificate, words, [line.line_no for line in m.lines]
        ),  # --- #317 #686
        # --- #646 customs invoice and SLI: always present (the environment is StrictUndefined)
        "charges": _charges_view(m),
        "freight_payable_by": freight_payable_by(m.incoterm),
        "documents_requested": list(m.si.lc_clauses_lines) if m.si is not None else [],
        "addressee": _party_view(m.addressee),
        # --- end #646
        # --- #678 shipper declarations: always present (the environment is StrictUndefined)
        "wood_packaging": _wood_packaging_view(m.wood_packaging),
        "dg_regime": dangerous_goods_regime(m.mode),
        # --- end #678 shipper declarations
        # --- #311 buyer variant: switches, wording slots and the total in words
        "layout": ctx.layout.model_dump(),
        "buyer_wording": {slot: ctx.buyer_wording.get(slot, "") for slot in WORDING_SLOTS},
        "amount_words": _amount_words(ctx, total, cur, doc_lang),
        "pack_form": _pack_form_view(m.pack_form),  # --- #679 always present
        "insurance_declaration": _insurance_declaration_view(m.insurance_declaration, words),
        "origin_statement": _origin_statement_view(m.origin_statement),  # --- #685 always present
    }


# --- #679 pack documents (ADR 0710)
def _pack_form_view(form: PackFormSnap | None) -> dict[str, Any] | None:
    """The form's title, rows (label and value, empty when blank) and declaration lines."""
    if form is None:
        return None
    return {
        "title": form.title,
        "rows": [{"label": r.label, "value": r.value or ""} for r in form.rows],
        "declaration": [line for line in (form.declaration or "").splitlines() if line.strip()],
        "verified": form.verified,
        # --- #680 the letter's addressee lines and the IRM table, pre-formatted
        "addressee": list(form.addressee),
        "items": [
            {
                "reference": i.reference,
                "date": fmt.iso_date(i.date),
                "currency": i.currency,
                "amount": fmt.money(i.amount, i.currency),
                "declaration_ref": i.declaration_ref or "",
                "port_code": i.port_code or "",
            }
            for i in form.items
        ],
        # --- end #680
    }


# --- end #679


# --- #646 customs invoice and SLI (ADR 0710)
def _charges_view(m: MasterSnapshot) -> dict[str, str]:
    """Freight, insurance and other charges shown apart from the goods; a charge the order does
    not have is empty (the template prints no row, never a zero)."""
    t = m.totals
    cur = m.currency or ""
    return {
        "freight": fmt.money(t.freight, cur) if t and t.freight and cur else "",
        "insurance": fmt.money(t.insurance, cur) if t and t.insurance and cur else "",
        "other": "",
        "discount": fmt.money(t.discount_total, cur) if t and t.discount_total and cur else "",
    }


def freight_payable_by(incoterm: str | None) -> str:
    """Who pays the main carriage under the Incoterm: the shipper under the C and D rules, else
    the consignee; empty when the Incoterm is unknown."""
    from app.validators.incoterms import INCOTERMS_2020, includes_main_carriage

    if (incoterm or "").strip().upper() not in INCOTERMS_2020:
        return ""
    return "shipper" if includes_main_carriage(incoterm or "") else "consignee"


# --- end #646


# --- #678 shipper declarations (ADR 0710)
_DG_REGIMES = {"sea": "imdg", "air": "iata_dgr", "road": "adr", "rail": "rid"}


def dangerous_goods_regime(mode: str | None) -> str:
    """The catalog key of the dangerous goods rules of the transport mode (`non_haz.intro_<key>`):
    IMDG Code by sea, IATA DGR by air, ADR by road, RID by rail; the generic wording otherwise."""
    return _DG_REGIMES.get((mode or "").strip().lower(), "generic")


def _wood_packaging_view(w: WoodPackagingSnap | None) -> dict[str, str] | None:
    if w is None:
        return None
    return {
        "statement": w.statement,
        "treatment": w.treatment or "",
        "mark_country": w.mark_country or "",
        "mark_producer": w.mark_producer or "",
    }


# --- end #678 shipper declarations


# --- #311 buyer variant
def _amount_words(ctx: ComposeContext, total: Decimal | None, cur: str, language: str) -> str:
    if not ctx.layout.amount_in_words or total is None or not cur:
        return ""
    return amount_in_words(total, cur, language) or ""


# --- #233 si draft (ADR 0353)
def _si_view(si: SiParticularsSnap | None, words: catalog.Labels) -> dict[str, Any] | None:
    """The shipping instructions' B/L particulars, pre-formatted; every value is empty when it is
    not set, so the template prints only what a person set."""
    if si is None:
        return None
    labels = words["si"]
    document_type = si.transport_document_type
    form = si.bl_form
    freight = si.freight_terms
    view: dict[str, Any] = {
        "shipper": list(si.shipper_lines) if si.shipper_lines else [],
        "also_notify": list(si.also_notify_lines),
        "transport_document": str(labels[f"document_type_{document_type.lower()}"])
        if document_type
        else "",
        "bl_form": str(labels[f"bl_form_{form}"]) if form else "",
        "originals": str(si.originals_count) if si.originals_count is not None else "",
        "copies": str(si.copies_count) if si.copies_count is not None else "",
        "freight": str(words["terms"][f"freight_{freight}"]) if freight else "",
        "freight_payable_at": si.freight_payable_at or "",
        "marks": list(si.shipping_marks_lines),
        "lc_clauses": list(si.lc_clauses_lines),
        "instructions": list(si.special_instructions_lines),
    }
    view["particulars"] = any(
        view[key]
        for key in (
            "transport_document",
            "bl_form",
            "originals",
            "copies",
            "freight_payable_at",
            "marks",
            "lc_clauses",
            "instructions",
        )
    )
    return view


# --- end #233


# Catalog keys (section `coa`) of a result's conformity and of the batch's conclusion.
_OUTCOME_KEYS = {
    "pass": "complies",
    "fail": "does_not_comply",
    "reported": "reported",
    "not_evaluated": "see_remarks",
}
_CONCLUSION_KEYS = {
    "pass": "conclusion_pass",
    "fail": "conclusion_fail",
    "incomplete": "conclusion_incomplete",
}


def _analysis_view(a: AnalysisSnap | None, words: catalog.Labels) -> dict[str, Any] | None:
    if a is None:
        return None
    return {
        "inspection_ref": a.inspection_ref,
        "product": a.product_name,
        "sku": a.sku,
        "grade": a.grade,
        "spec": f"{a.grade} v{a.spec_revision}",
        "spec_title": a.spec_title or "",
        "cas_number": a.cas_number or "",
        "batch_number": a.batch_number or "",
        "manufactured_on": fmt.iso_date(a.manufactured_on),
        "expires_on": fmt.iso_date(a.expires_on),
        "inspected_on": fmt.iso_date(a.inspected_on),
        "quantity": _measure(a.quantity),
        "quantity_unit": a.quantity_unit or "",
        "tested_by": a.tested_by or "",
        "rows": [
            {
                "parameter": r.parameter,
                "method": r.method or "",
                "unit": r.unit or "",
                "specification": r.specification,
                "result": (
                    f"{r.result} {r.result_unit}" if r.result and r.result_unit else r.result or ""
                ),
                "outcome": words["coa"][_OUTCOME_KEYS.get(r.outcome or "", "not_tested")],
            }
            for r in a.rows
        ],
        "outcome": a.outcome,
        "conclusion": (
            words["coa"][_CONCLUSION_KEYS[a.outcome]] if a.outcome in _CONCLUSION_KEYS else ""
        ),
        "concession": a.concession or "",
        "remarks": a.remarks or "",
    }


def _package_view(p: PackageSnap) -> dict[str, Any]:
    numbers = str(p.package_from) if p.count == 1 else f"{p.package_from}-{p.package_to}"
    return {
        "numbers": numbers,
        "count": str(p.count),
        "line_no": str(p.line_no) if p.line_no is not None else "",
        "description": p.description or "",
        "package_type": p.package_type or "",
        "marks": p.marks or "",
        "batch": p.batch or "",
        "pallet_no": p.pallet_no or "",
        "container": p.container or "",
        "quantity": _measure(p.quantity),
        "quantity_unit": p.quantity_unit or "",
        "net_weight_kg": _measure(p.net_weight_kg),
        "gross_weight_kg": _measure(p.gross_weight_kg),
        "volume_m3": _measure(p.volume_m3),
        "dimensions": p.dimensions or "",
    }


def _advice_view(a: AdviceSnap | None) -> dict[str, Any] | None:
    if a is None:
        return None
    td = a.transport_document
    return {
        "transport_document": (
            {
                "type": td.type_code,
                "number": td.number or "",
                "issue_date": fmt.iso_date(td.issue_date),
                "on_board_date": fmt.iso_date(td.on_board_date),
            }
            if td
            else None
        ),
        "buyer_insures": a.buyer_insures,
        "lc_clauses": list(a.lc_clauses),
    }


def _vgm_view(v: VgmSnap | None, words: catalog.Labels) -> dict[str, Any] | None:
    if v is None:
        return None
    return {
        "container_number": v.container_number,
        "size_type": v.size_type or "",
        "seals": ", ".join(v.seals),
        "method": v.method,
        "method_label": (
            words["vgm_methods"]["method_1"]
            if v.method == "method_1"
            else words["vgm_methods"]["method_2"]
        ),
        "verified_gross_mass": _measure(v.verified_gross_mass),
        "mass_unit": v.mass_unit,
        "tare_mass": _measure(v.tare_mass),
        "cargo_mass": _measure(v.cargo_mass),
        "packing_mass": _measure(v.packing_mass),
        "max_gross_mass": _measure(v.max_gross_mass),
        "weighed_at": fmt.iso_datetime(v.weighed_at) if v.weighed_at else "",
        "weighing_place": v.weighing_place or "",
        "weighing_reference": v.weighing_reference or "",
        "method_approval_reference": v.method_approval_reference or "",
        # MSC.1/Circ.1475 §6.2: the authorised person's name in capitals stands for a signature.
        "signatory_name": v.signatory_name.upper(),
        "signatory_position": v.signatory_position or "",
        "signed_at": fmt.iso_date(v.signed_at),
    }


def _yes_no(value: bool | None, words: catalog.Labels) -> str:
    if value is None:
        return ""
    return str(words["common"]["allowed"] if value else words["common"]["not_allowed"])


# ---------------------------------------------------------------- shared fields (agreement)


def _parties(view: dict[str, Any]) -> dict[str, str]:
    buyer = view["buyer"]
    out = {
        "consignee.text": view["consignee"]["text"],
        "buyer.name": buyer["name"],
        "buyer.address": "\n".join(buyer["address"]),
        "seller.name": view["seller"]["name"],
    }
    if view["notify"]["text"]:
        out["notify.text"] = view["notify"]["text"]
    return out


def _terms(view: dict[str, Any]) -> dict[str, str]:
    out = {"incoterm": view["terms"]["incoterm"], "incoterm.place": view["terms"]["incoterm_place"]}
    for key in ("pol", "pod"):
        if view["transport"][key]:
            out[f"transport.{key}"] = view["transport"][key]
    return {k: v for k, v in out.items() if v}


def _line_fields(view: dict[str, Any], keys: tuple[str, ...]) -> dict[str, str]:
    out: dict[str, str] = {}
    for i, line in enumerate(view["lines"]):
        for key in keys:
            if line[key]:
                out[f"lines.{i}.{key}"] = line[key]
    return out


def shared_fields(ctx: ComposeContext, view: dict[str, Any] | None = None) -> dict[str, str]:
    """`{field key: printed value}` every document of this type must show exactly."""
    view = view if view is not None else build_view(ctx)
    doc = ctx.doc_type
    out: dict[str, str] = {"doc.number": view["doc"]["number"], "doc.date": view["doc"]["date"]}
    if doc in (ComposeDocType.QUOTATION, ComposeDocType.SUPPLIER_PO):
        # Our company issues both (the seller block is us; on a supplier PO we are the buyer);
        # the counterparty prints as `buyer`. No consignee: nothing ships on these yet.
        out["seller.name"] = view["seller"]["name"]
        out["buyer.name"] = view["buyer"]["name"]
        out["buyer.address"] = "\n".join(view["buyer"]["address"])
        out["incoterm"] = view["terms"]["incoterm"]
        out["incoterm.place"] = view["terms"]["incoterm_place"]
        out["invoice.currency"] = view["terms"]["currency"]
        out["invoice.amount"] = view["totals"]["amount"]
        keys: tuple[str, ...] = ("description", "quantity", "unit", "unit_price", "amount")
        if doc is ComposeDocType.QUOTATION:
            keys = ("description", "hs_code", *keys[1:])
        out |= _line_fields(view, keys)
        for key in ("subtotal", "discount", "freight", "insurance"):
            if view["totals"][key]:
                out[f"totals.{key}"] = view["totals"][key]
    elif doc is ComposeDocType.COA and view["analysis"]:
        # The batch and every result exactly as the inspection recorded them (ADR 0135).
        a = view["analysis"]
        out["seller.name"] = view["seller"]["name"]
        out["analysis.product"] = a["product"]
        out["analysis.batch_number"] = a["batch_number"]
        for i, row in enumerate(a["rows"]):
            for key in ("parameter", "specification", "result"):
                out[f"analysis.rows.{i}.{key}"] = row[key]
    elif doc in (ComposeDocType.PI, ComposeDocType.CI):
        out |= _parties(view)
        out |= _terms(view)
        out["invoice.currency"] = view["terms"]["currency"]
        out["invoice.amount"] = view["totals"]["amount"]
        out |= _line_fields(
            view, ("description", "hs_code", "quantity", "unit", "unit_price", "amount")
        )
        for key in ("subtotal", "discount", "freight", "insurance"):
            if view["totals"][key]:
                out[f"totals.{key}"] = view["totals"][key]
        if doc is ComposeDocType.CI and view["lc"]:
            out["lc.number"] = view["lc"]["number"]
            out["goods.description"] = view["goods"]["description"]
    elif doc is ComposeDocType.PL:
        out |= _parties(view)
        out |= _terms(view)
        out |= _line_fields(
            view,
            (
                "description",
                "hs_code",
                "quantity",
                "unit",
                "packages",
                "package_type",
                "net_weight",
                "gross_weight",
                "weight_unit",
            ),
        )
        for key in ("net_weight_kg", "gross_weight_kg", "packages"):
            if view["totals"][key]:
                out[f"totals.{key}"] = view["totals"][key]
        for i, c in enumerate(view["containers"]):
            for key in ("number", "size_type", "seals"):
                if c[key]:
                    out[f"containers.{i}.{key}"] = c[key]
    # --- #311 buyer variant: a column the buyer's variant hides is not printed, so it is not
    # expected either (data, not layout, is compared).
    hidden = _hidden_fields(ctx.layout)
    return {k: v for k, v in out.items() if v != "" and not hidden.match(k)}


def _hidden_fields(layout: LayoutOptions) -> re.Pattern[str]:
    parts = [r"(?!)"]
    if not layout.show_hs_codes:
        parts.append(r"lines\.\d+\.hs_code")
    if not layout.show_net_weight:
        parts.append(r"lines\.\d+\.net_weight|totals\.net_weight_kg")
    return re.compile("^(?:" + "|".join(parts) + ")$")


# --- #291 rrq letter (ADR 0375)
def _realisation_letter_view(
    r: RealisationLetterSnap | None, words: catalog.Labels
) -> dict[str, Any] | None:
    """Pre-formatted: the subject line names the kind and the shipping bills; amounts print as
    `<currency> <amount>` through the money formatter."""
    if r is None:
        return None

    def amount(value: Decimal, currency: str) -> str:
        return f"{currency} {fmt.money(value, currency)}"

    refs = [d.ref for d in r.declarations]
    subject = words["rrq"]["subject_" + r.kind]
    return {
        "request_ref": r.request_ref,
        "kind": r.kind,
        "subject": f"{subject} \u2014 {', '.join(refs)}" if refs else str(subject),
        "reason": r.reason,
        "authority": r.authority or "",
        "currency": r.currency or "",
        "amount": amount(r.amount, r.currency) if r.amount is not None and r.currency else "",
        "requested_date": fmt.iso_date(r.requested_date),
        "current_deadline": fmt.iso_date(r.current_deadline),
        "outstanding": amount(r.outstanding, r.currency) if r.currency else "",
        "declarations": [
            {"ref": d.ref, "date": fmt.iso_date(d.declared_on)} for d in r.declarations
        ],
        "invoices": [
            {
                "ref": i.ref,
                "date": fmt.iso_date(i.issue_date),
                "currency": i.currency,
                "total": fmt.money(i.total, i.currency),
                "outstanding": fmt.money(i.outstanding, i.currency),
            }
            for i in r.invoices
        ],
        "enclosures": list(r.enclosures),
    }


# --- end #291 rrq letter


# --- #274 container load plan (ADR 0356)
def _load_plan_view(plan: LoadPlanSnap | None) -> dict[str, Any] | None:
    if plan is None:
        return None
    return {
        "containers": [
            {
                "number": c.number or "",
                "size_type": c.size_type or "",
                "packages": str(c.packages),
                "gross_kg": _measure(c.gross_weight_kg),
                "volume_cbm": _measure(c.volume_cbm),
                "max_payload_kg": _measure(c.max_payload_kg),
                "capacity_cbm": _measure(c.internal_volume_cbm),
                "payload_pct": _measure(c.payload_utilisation_pct),
                "volume_pct": _measure(c.volume_utilisation_pct),
                "lines": [
                    {
                        "line_no": str(x.line_no),
                        "description": x.description,
                        "packages": str(x.packages),
                        "gross_kg": _measure(x.gross_weight_kg),
                        "volume_cbm": _measure(x.volume_cbm),
                        "imdg_class": x.imdg_class or "",
                    }
                    for x in c.lines
                ],
                "warnings": list(c.warnings),
            }
            for c in plan.containers
        ],
        "unassigned_packages": str(plan.unassigned_packages) if plan.unassigned_packages else "",
        "warnings": list(plan.warnings),
    }


# --- end #274


# --- #220 dg declaration (ADR 0352)
def _dg_declaration_view(
    d: DgDeclarationSnap | None, words: catalog.Labels
) -> dict[str, Any] | None:
    """The declaration's header and its line details keyed by line number (as text), every
    value pre-formatted; empty when not set."""
    if d is None:
        return None
    return {
        "emergency_contact_name": d.emergency_contact_name or "",
        "emergency_contact_phone": d.emergency_contact_phone or "",
        "signatory_name": d.signatory_name or "",
        "signatory_position": d.signatory_position or "",
        "place_of_signing": d.place_of_signing or "",
        "packing_certificate_name": d.packing_certificate_name or "",
        "additional_information": [
            line.strip() for line in (d.additional_information or "").splitlines() if line.strip()
        ],
        "lines": {
            str(line.line_no): {
                "technical_name": line.technical_name or "",
                "limited_quantity": str(
                    words["common"]["answer_yes" if line.limited_quantity else "answer_no"]
                ),
                "net_quantity": (
                    f"{fmt.plain(line.net_quantity)} {line.net_quantity_unit or ''}".strip()
                    if line.net_quantity is not None
                    else ""
                ),
                "containers": ", ".join(line.containers),
            }
            for line in d.lines
        },
    }


# --- end #220


# --- #324 package labels (ADR 0360)
def _kg_text(value: Decimal | None) -> str:
    """Weights print with one decimal when that is exact (180.0), else as they are (172.505)."""
    if value is None:
        return ""
    one = value.quantize(Decimal("0.1"))
    return f"{one:.1f}" if one == value else fmt.plain(value)


def labels_view(snap: LabelsSnap | None) -> dict[str, Any] | None:
    from app.services.compose.labels_sheet import (
        SHEET_GRIDS,
        THERMAL_GRID,
        fit_per_page,
        paginate,
    )

    if snap is None:
        return None
    single = snap.page_size != "A4"
    if single:
        per_page, (columns, rows, width, height) = 1, THERMAL_GRID
    else:
        per_page = fit_per_page(
            snap.labels,
            requested=snap.labels_per_page,
            consignee=snap.consignee,
            destination=snap.destination,
            buyer_labelling=snap.buyer_labelling,
        )
        columns, rows, width, height = SHEET_GRIDS[per_page]
    items = []
    for label in snap.labels:
        pallet = label.package_no is None
        items.append(
            {
                "kind": "pallet" if pallet else "package",
                "number": (
                    label.pallet_no or ""
                    if pallet
                    else f"{label.package_no} / {label.package_total}"
                ),
                "packages": label.packages_text,
                "package_count": str(label.package_count),
                "marks": label.marks or "",
                "description": label.description or "",
                "batch": label.batch or "",
                "net_kg": _kg_text(label.net_weight_kg),
                "gross_kg": _kg_text(label.gross_weight_kg),
                "dg": list(label.dg_lines),
            }
        )
    pages = paginate(items, per_page)
    return {
        "count": str(len(items)),
        "pages": pages,
        "page_count": len(pages),
        "page_size": snap.page_size,
        "labels_per_page": per_page,
        "columns": columns,
        "rows": rows,
        "label_width": width,
        "label_height": height,
        # One label per page may grow past its box (the text flows on to the next page); a label in
        # a grid keeps its box, and `fit_per_page` has already chosen a grid its text fits.
        "grows": per_page == 1,
        "consignee": snap.consignee,
        "destination": snap.destination,
        "buyer_labelling": snap.buyer_labelling or "",
    }


# --- end #324


# --- #317 origin certificates (ADR 0359)
def _origin_certificate_view(
    c: OriginCertificateSnap | None, words: catalog.Labels, line_nos: Sequence[int] = ()
) -> dict[str, Any] | None:
    """The certificate the CoO data sheet prints, pre-formatted; empty strings when unset."""
    if c is None:
        return None
    labels = words["coo_certificate"]
    return {
        "kind": str(labels[f"kind_{c.kind}"]),
        "form": f"{c.form_name} ({c.form_code})",
        "agreement": c.agreement_code or "",
        "issuing_body": c.issuing_body or "",
        "countries": f"{c.exporting_country} → {c.importing_country}",
        "status": str(labels[f"status_{c.status}"]),
        "applied_on": fmt.iso_date(c.applied_on),
        "application_ref": c.application_ref or "",
        "certificate_no": c.certificate_no or "",
        "issued_on": fmt.iso_date(c.issued_on),
        "preferential": c.kind == "preferential",
        "lines": [
            {
                "line_no": str(x.line_no),
                "description": x.description,
                "hs_code": x.hs_code or "",
                "origin": x.origin_country,
                "criterion": x.origin_criterion or "",
            }
            for x in c.lines
        ],
        **_origin_form_view(c, line_nos),  # --- #686
    }


# --- end #317


# --- #686 preferential CoO draft (ADR 0713 "Draft print and criteria")
_ITEM_BOX_KEYS = frozenset(
    {
        "item_no",
        "marks",
        "packages_description",
        "hs_code",
        "origin_criterion",
        "quantity_gross_weight",
        "fob_value",
        "invoice_number_date",
    }
)


def _origin_form_view(c: OriginCertificateSnap, line_nos: Sequence[int]) -> dict[str, Any]:
    """The form's own layout, pre-formatted: `boxes` in the form's order, the item table's
    `columns` (the boxes that repeat per certificate line) and `rows`, and `layout`, the order the
    template prints them in (the item table sits where the form's first item box is). All keys
    are present; `boxes` is empty when the form has no boxes."""
    index = {no: i for i, no in enumerate(line_nos)}
    boxes: list[dict[str, Any]] = [
        {
            "no": b.no,
            "label": b.label,
            "key": b.key or "",
            "value": list(b.value),
            "column": b.key in _ITEM_BOX_KEYS,
        }
        for b in c.boxes
    ]
    columns = [b for b in boxes if b["column"]]
    rows: list[dict[str, Any]] = []
    for item in c.items:
        values = {
            "item_no": str(item.item_no),
            "marks": item.marks or "",
            "packages_description": item.packages_description,
            "hs_code": item.hs_code or "",
            "origin_criterion": item.origin_criterion or "",
            "quantity_gross_weight": item.quantity_gross_weight or "",
            "fob_value": item.fob_value or "",
        }
        cells = []
        for col in columns:
            key = str(col["key"])
            text = values[key] if key in values else " ".join(col["value"])
            marker = ""
            if key == "hs_code" and text and item.line_no in index:
                marker = f"lines.{index[item.line_no]}.hs_code"
            cells.append({"text": text, "field": marker})
        rows.append({"cells": cells})
    layout: list[dict[str, Any]] = []
    for b in boxes:
        if not b["column"]:
            layout.append({"kind": "box", "box": b})
        elif not any(x["kind"] == "items" for x in layout):
            layout.append({"kind": "items", "box": None})
    return {
        "boxes": boxes,
        "columns": columns,
        "rows": rows,
        "layout": layout,
        "declaration": c.declaration or "",
        "declaration_in_box": any(b["key"] == "exporter_declaration" for b in boxes),
    }


# --- end #686


# --- #252 insurance declarations (ADR 0354 "Declarations")
def _insurance_declaration_view(
    d: InsuranceDeclarationSnap | None, words: catalog.Labels
) -> dict[str, Any] | None:
    """The declaration the INS prints, pre-formatted; the certificate number is empty until the
    insurer has issued one."""
    if d is None:
        return None
    labels = words["ins_declaration"]
    return {
        "ref": d.ref,
        "policy_no": d.policy_no,
        "insurer": d.insurer,
        "clauses": [str(labels.get(f"clause_{c}", c)) for c in d.clauses],
        "status": str(labels[f"status_{d.status}"]),
        "certified": d.status == "certified",
        "certificate_no": d.certificate_no or "",
        "currency": d.currency,
        "cif_value": fmt.money(d.cif_value, d.currency),
        "uplift_pct": f"{d.uplift_pct.normalize():f}",
        "insured_value": fmt.money(d.insured_value, d.currency),
        "premium": fmt.money(d.premium, d.currency),
    }


# --- end #252


# --- #66 invoice legends (ADR 0230 "Findings", 0281)
from collections.abc import Mapping  # noqa: E402

from app.packs.base import CountryPack  # noqa: E402


def tax_view(tax: InvoiceTaxSnap | None) -> dict[str, Any] | None:
    """`doc.tax`: the legend (printed as it is, `to_verify` ones too: it is legal text the tenant
    chose), the legal basis (the template prints it when the legend isn't the statute's own
    words) and the e-invoice reference. None when there is nothing to print."""
    if tax is None or (tax.legend is None and tax.e_invoice is None):
        return None
    e = tax.e_invoice
    return {
        "legend": tax.legend,
        "legal_basis": tax.legal_basis,
        "legend_verbatim": tax.legend_verbatim,
        "e_invoice": (
            {"label": e.label, "reference": e.reference, "qr": e.qr} if e is not None else None
        ),
    }


def _text_or_none(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def invoice_tax_snap(
    pack: CountryPack,
    *,
    snapshot: Mapping[str, Any] | None,
    treatment_code: str | None,
    on: date,
    e_invoice_scheme: str | None = None,
    e_invoice_reference: str | None = None,
    e_invoice_qr: str | None = None,
) -> InvoiceTaxSnap | None:
    """The source of truth for the legend: the invoice's treatment snapshot (taken when it was
    finalised), else the seller pack's current treatment of its code (a draft preview: in force
    on the issue date, else the code's latest wording), else nothing. Pure."""
    source: Literal["snapshot", "pack"] | None = None
    code = legend = basis = None
    verbatim = False
    if snapshot and _text_or_none(snapshot.get("code")):
        source, code = "snapshot", _text_or_none(snapshot.get("code"))
        legend = _text_or_none(snapshot.get("legend"))
        basis = _text_or_none(snapshot.get("legal_basis"))
        verbatim = snapshot.get("legend_verbatim") is True
    elif treatment_code:
        treatment = pack.tax_treatment(treatment_code, on) or pack.tax_treatment(treatment_code)
        if treatment is not None:
            source, code = "pack", treatment.code
            legend, basis, verbatim = (
                treatment.legend,
                treatment.legal_basis,
                treatment.legend_verbatim,
            )
    e_invoice = None
    if e_invoice_scheme and e_invoice_reference:
        scheme = pack.e_invoice_scheme(e_invoice_scheme)
        label = (scheme.reference_label or scheme.name) if scheme is not None else None
        e_invoice = EInvoiceSnap(
            scheme=e_invoice_scheme,
            label=label or e_invoice_scheme,
            reference=e_invoice_reference,
            qr=e_invoice_qr or None,
        )
    if source is None and e_invoice is None:
        return None
    return InvoiceTaxSnap(
        source=source,
        treatment_code=code,
        legend=legend,
        legal_basis=basis,
        legend_verbatim=verbatim,
        e_invoice=e_invoice,
    )


# --- end #66


# --- #116 export-control legend (ADR 0284)
def export_control_view(snap: ExportControlSnap | None) -> dict[str, Any] | None:
    """`doc.export_control`: the legend and each controlled line's code; None when nothing is
    controlled (the template then prints nothing, byte for byte)."""
    if snap is None or (snap.legend is None and not snap.lines):
        return None
    return {
        "legend": snap.legend,
        "lines": [
            {"line_no": ln.line_no, "regime": ln.regime, "code": ln.code} for ln in snap.lines
        ],
    }


# --- end #116


# --- #685 REX statements on origin (ADR 0713)
def _origin_statement_view(snap: OriginStatementSnap | None) -> dict[str, Any] | None:
    """`origin_statement`: the statement's text and form; None prints nothing (byte for byte)."""
    if snap is None:
        return None
    return {"form_code": snap.form_code, "agreement_code": snap.agreement_code, "text": snap.text}


# --- end #685

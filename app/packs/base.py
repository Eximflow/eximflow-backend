"""Country-pack framework (ADR 0003, ADR 0012).

A `CountryPack` is immutable data plus validators: the jurisdiction's tax-id types, national tariff
schedule (digits over HS-6), fiscal-year start, customs declaration types per trade direction,
incentive programmes, default currency and the sources it was built from. The core asks the pack;
it never hard-codes a jurisdiction (CLAUDE.md hard rule 9). Pack framework v2 (ADR 0230) adds facts
with provenance: tax treatments, e-invoicing, retention, customs value, advance filings, calendar,
residency, document languages and numbering (`app/packs/facts.py`).

Packs import only `app.core` and `app.validators`. No database, no vendor SDKs.
"""

from __future__ import annotations

import calendar
import dataclasses
import itertools
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from app.core.constants import TradeDirection, TradeFlow
from app.core.payment_constants import CertificateStatus
from app.packs.facts import (
    AdvanceFiling,
    CustomsValueRule,
    DocumentLanguageRule,
    EInvoiceScheme,
    ExportControlRegime,  # --- #109 export-control contracts
    NoRule,
    NumberingRule,
    PackCalendar,
    PackFact,
    Residency,
    RetentionRule,
    TaxTreatment,
)
from app.packs.gov_files import GovFileKind  # --- #339 government files
from app.packs.tax_refunds import TaxRefundScheme  # --- #867 tax refund schemes
from app.packs.tax_returns import TaxReturnKind  # --- #864 IGST refund pre-check
from app.validators.codes import ValidationCode
from app.validators.hs import validate_hs_code
from app.validators.result import Result, failed, passed, warning

if TYPE_CHECKING:
    from app.packs.customs import DeclarationSchema

type TaxIdValidator = Callable[[str], Result[str]]


class TaxIdHolder(StrEnum):
    BUSINESS = "business"
    INDIVIDUAL = "individual"
    ANY = "any"


class ChecksumStatus(StrEnum):
    """How much a failed check digit means for this identifier."""

    VERIFIED = "verified"  # published algorithm: a mismatch is an error
    UNOFFICIAL = "unofficial"  # widely used but not published: a mismatch is a warning
    NONE = "none"  # no public check digit: format only


@dataclass(frozen=True, slots=True)
class TaxIdType:
    code: str  # stable key, e.g. "GSTIN", "VAT", "EORI"
    name: str  # display name
    validator: TaxIdValidator
    holder: TaxIdHolder = TaxIdHolder.BUSINESS
    checksum: ChecksumStatus = ChecksumStatus.NONE
    hint: str = ""  # shape description shown in messages
    on_trade_documents: bool = True

    def validate(self, raw: str) -> Result[str]:
        return self.validator(raw)


@dataclass(frozen=True, slots=True)
class TariffSchedule:
    name: str
    import_digits: tuple[int, ...]
    export_name: str | None = None
    export_digits: tuple[int, ...] = ()
    national_chapters: bool = True  # chapters 98/99 reserved for national use

    def digits_for(self, direction: TradeDirection) -> tuple[int, ...]:
        if direction is TradeDirection.EXPORT and self.export_digits:
            return self.export_digits
        return self.import_digits

    def name_for(self, direction: TradeDirection) -> str:
        if direction is TradeDirection.EXPORT and self.export_name:
            return self.export_name
        return self.name


@dataclass(frozen=True, slots=True)
class DeclarationType:
    code: str
    name: str
    direction: TradeDirection
    system: str | None = None
    # Fields, shapes, rules and event kinds (ADR 0098); None: the generic schema for the direction.
    schema: DeclarationSchema | None = None


# ---------------------------------------------------------------------------------------------
# Incentive programmes and their blocker rules (ADR 0045)


class BlockerAction(StrEnum):
    """What resolves a blocker. Only `amend_declaration` drafts something (a correction request
    to the customs broker, through Approvals); nothing is ever filed for the tenant."""

    NONE = "none"
    AMEND_DECLARATION = "amend_declaration"


@dataclass(frozen=True, slots=True)
class IncentiveFacts:
    """What a blocker rule may look at: generic facts plus the pack-defined declaration facts."""

    programme: str
    declaration_ref: str | None
    declaration_date: date | None
    # Pack-defined facts from the customs declaration ({"rodtep_claimed": True, ...}).
    declaration: Mapping[str, object]
    invoice_ref: str | None
    invoice_amount: Decimal | None
    invoice_currency: str | None
    realised: bool
    today: date
    # The programme's claim type the claim names (US drawback: unused merchandise...), if any.
    claim_type: str | None = None


@dataclass(frozen=True, slots=True)
class Blocker:
    code: str  # stable, lower_snake
    message: str  # shown to the tenant
    action: BlockerAction = BlockerAction.NONE
    # The line the correction request to the broker carries (AMEND_DECLARATION only).
    correction: str | None = None


type IncentiveRule = Callable[[IncentiveFacts], Blocker | None]


class ProgrammeKind(StrEnum):
    """What a programme gives the trader (ADR 0126). The core treats the money kinds alike; a
    relief has no credit to record, it is discharged."""

    INCENTIVE = "incentive"  # a credit, scrip or grant for exporting (RoDTEP, EEG, cash incentives)
    REFUND = "refund"  # taxes paid come back (export VAT rebate, IGST refund)
    DRAWBACK = "drawback"  # import duties come back when the goods (or their products) leave
    RELIEF = "relief"  # duties suspended up front, discharged by exporting (IP, IMMEX, AA, FTZ)


MONEY_KINDS: frozenset[ProgrammeKind] = frozenset(
    {ProgrammeKind.INCENTIVE, ProgrammeKind.REFUND, ProgrammeKind.DRAWBACK}
)


class DeadlineAnchor(StrEnum):
    """The date a claim window counts from. When the exact date isn't recorded, the core counts
    from an earlier one it knows (exit -> clearance -> declaration date), so a deadline shown is
    never later than the legal one."""

    EXPORT_DATE = "export_date"  # the export declaration's date
    EXIT_DATE = "exit_date"  # the goods left the country (ship sailed, aircraft departed)
    # When the goods were imported: the claim fact `import_date`; for an import-side relief, the
    # date of the claim's own (import) declaration.
    IMPORT_DATE = "import_date"


IMPORT_DATE_FACT = "import_date"


def add_months(day: date, months: int) -> date:
    """Same day `months` later, clamped to the month's last day (31 Jan + 1 month = 28/29 Feb)."""
    month0 = day.month - 1 + months
    year, month = day.year + month0 // 12, month0 % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _in_window(start: date | None, end: date | None, on: date) -> bool:
    return (start is None or start <= on) and (end is None or on <= end)


@dataclass(frozen=True, slots=True)
class ClaimWindow:
    """How long a claim (or a relief's discharge) may wait (ADR 0126): a period counted from an
    anchor date, or "by month/day of the year after the anchor". Effective-dated by the anchor
    date. A window not confirmed against a primary source carries `verified=False` and says what
    to check; its deadline is still shown, marked to verify."""

    anchor: DeadlineAnchor
    basis: str  # the rule, in the regulation's words
    sources: tuple[str, ...]
    months: int = 0
    days: int = 0
    next_year_by: tuple[int, int] | None = None  # (month, day) of the year after the anchor
    effective_from: date | None = None  # inclusive, on the anchor date
    effective_to: date | None = None  # inclusive
    verified: bool = True
    verify: str | None = None
    # A claim not filed by the deadline is lost (US drawback: abandoned). The core then blocks an
    # unfiled claim; windows that allow late claims (China, with proceeds) leave this False.
    lapses: bool = False

    def __post_init__(self) -> None:
        period = self.months > 0 or self.days > 0
        if period == (self.next_year_by is not None):
            raise ValueError("a claim window is a period or a day of the next year, not both")
        if not 0 <= self.months <= 120 or not 0 <= self.days <= 366:
            raise ValueError("a claim window is at most 120 months and 366 days")
        if self.next_year_by is not None:
            date(2001, *self.next_year_by)  # raises on an impossible day (29 Feb never allowed)
        if not self.sources or not all(s.startswith("https://") for s in self.sources):
            raise ValueError("a claim window cites its https sources")
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("a window can't end before it starts")
        if not self.verified and not self.verify:
            raise ValueError("an unverified window says what to verify")

    def applies(self, on: date) -> bool:
        return _in_window(self.effective_from, self.effective_to, on)

    def deadline(self, anchor_date: date) -> date:
        if self.next_year_by is not None:
            return date(anchor_date.year + 1, *self.next_year_by)
        return add_months(anchor_date, self.months) + timedelta(days=self.days)


@dataclass(frozen=True, slots=True)
class ClaimDates:
    """The dates the core knows about a claim, for its window's anchor."""

    declaration_date: date | None
    cleared_on: date | None = None
    exited_on: date | None = None
    facts: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Deadline:
    on: date
    window: ClaimWindow
    anchor_date: date


@dataclass(frozen=True, slots=True)
class ClaimType:
    """A kind of claim under one programme (US drawback: 19 USC 1313(j)(1) unused merchandise,
    direct identification). Its windows, when it has any, replace the programme's."""

    code: str  # stable, upper-case
    name: str
    basis: str  # the legal basis, cited
    records: tuple[str, ...] = ()  # records this type needs beyond the programme's
    windows: tuple[ClaimWindow, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ClaimStep:
    """One step of the claim process, as the trader lives it. Nothing is filed for the tenant:
    steps a government system takes are recorded by a person (hard rule 9)."""

    name: str
    by: str  # who does it: "you", "your customs broker", "the bank", "customs", "tax office"
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ReliefTerms:
    """How a relief is held and discharged, for the duty-relief ledgers (P1, ADR 0126). Each claim
    under a relief programme is one ledger entry; the ledger groups them by the authorisation the
    claim fact `authorisation_fact` names."""

    authorisation_label: str  # what the authorisation is called ("IMMEX programme number")
    debit: str  # what puts goods under the relief
    discharge: str  # what discharges it
    closing: str  # the return or report that closes a period, with its deadline
    sources: tuple[str, ...]
    authorisation_fact: str = "authorisation_ref"


def _unique(codes: Sequence[str], what: str) -> None:
    if len(codes) != len(set(codes)):
        raise ValueError(f"{what} codes must be unique")


def _no_overlap(windows: Sequence[ClaimWindow], what: str) -> None:
    ranges = sorted((w.effective_from or date.min, w.effective_to or date.max) for w in windows)
    for (_, end), (start, _) in itertools.pairwise(ranges):
        if start <= end:
            raise ValueError(f"{what} windows overlap")


# --- #880 refund account
@dataclass(frozen=True, slots=True, kw_only=True)
class PayoutAccountRule:
    """The account the authority pays a programme's refund into must be registered with it and
    validated by its payment system (IN: ICEGATE incentive account, validated by PFMS). A person
    records what they saw; only an explicit "not validated" blocks the programme's claims."""

    label: str
    authority: str
    # Where the person sees the status (IN: ICEGATE "IEC wise PFMS invalidated A/Cs" report).
    where_to_check: str
    # The blocker message shown on the claim.
    blocked_message: str
    # The account currency the rule applies to (IN: "INR"); None = any.
    currency: str | None
    sources: tuple[str, ...]
    accessed_on: date
    verified: bool = False
    verify: str | None = None

    def __post_init__(self) -> None:
        for name in ("label", "authority", "where_to_check", "blocked_message"):
            if not str(getattr(self, name)).strip():
                raise ValueError(f"a payout account rule needs a {name}")
        if not self.sources:
            raise ValueError("a payout account rule cites its sources")
        if not all(s.startswith("https://") for s in self.sources):
            raise ValueError("payout account rule sources are https links")
        if not self.verified and not (self.verify or "").strip():
            raise ValueError("an unverified payout account rule says what to verify")
        if self.currency is not None and not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("a payout account rule's currency is an ISO 4217 code")


# --- end #880


@dataclass(frozen=True, slots=True)
class IncentiveProgram:
    """A refund, drawback, incentive or relief a pack offers (ADR 0045, ADR 0126): its rules,
    claim windows, claim types, steps and records, all effective-dated with cited sources."""

    code: str
    name: str
    direction: TradeDirection = TradeDirection.EXPORT
    rules: tuple[IncentiveRule, ...] = ()
    # Declaration facts the rules read, for the API to show and accept.
    declaration_fields: tuple[str, ...] = ()
    kind: ProgrammeKind = field(kw_only=True)
    sources: tuple[str, ...] = field(default=(), kw_only=True)
    # The exports (or imports, for a relief) the programme covers, by declaration date.
    effective_from: date | None = field(default=None, kw_only=True)
    effective_to: date | None = field(default=None, kw_only=True)
    windows: tuple[ClaimWindow, ...] = field(default=(), kw_only=True)
    claim_types: tuple[ClaimType, ...] = field(default=(), kw_only=True)
    steps: tuple[ClaimStep, ...] = field(default=(), kw_only=True)
    records: tuple[str, ...] = field(default=(), kw_only=True)
    relief: ReliefTerms | None = field(default=None, kw_only=True)
    notes: tuple[str, ...] = field(default=(), kw_only=True)
    # False while the programme's dates or process come from a secondary source; `verify` says
    # what to check. An unverified end date never blocks a claim.
    verified: bool = field(default=True, kw_only=True)
    verify: str | None = field(default=None, kw_only=True)
    # --- #315 scrips: how the programme's duty-credit scrips live, when it pays in scrips.
    scrip: ScripTerms | None = field(default=None, kw_only=True)
    # --- #703 claims from the declaration: a bool fact that, true on a live filed declaration,
    # opens the claim; the fact holding the claimed amount in the declaration's base currency.
    opened_by_fact: str | None = field(default=None, kw_only=True)
    claimed_amount_fact: str | None = field(default=None, kw_only=True)
    # --- #880 refund account: the account the refund is paid into must be validated (IN: IGST
    # refund into the ICEGATE incentive account, validated by PFMS); None = no such rule.
    payout_account: PayoutAccountRule | None = field(default=None, kw_only=True)
    # --- end #880

    def __post_init__(self) -> None:
        if self.relief is not None and self.kind is not ProgrammeKind.RELIEF:
            raise ValueError("only a relief programme has relief terms")
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("a programme can't end before it starts")
        if not all(s.startswith("https://") for s in self.sources):
            raise ValueError("programme sources are https links")
        if (self.windows or self.claim_types or self.steps) and not self.sources:
            raise ValueError("a documented programme cites its sources")
        if not self.verified and not self.verify:
            raise ValueError("an unverified programme says what to verify")
        _unique([t.code for t in self.claim_types], "claim type")
        _no_overlap(self.windows, f"{self.code}")
        for t in self.claim_types:
            _no_overlap(t.windows, f"{self.code}/{t.code}")

    def claim_type(self, code: str | None) -> ClaimType | None:
        key = (code or "").strip().upper()
        return next((t for t in self.claim_types if t.code == key), None)

    def in_force(self, on: date) -> bool:
        return _in_window(self.effective_from, self.effective_to, on)

    def windows_for(self, claim_type: str | None) -> tuple[ClaimWindow, ...]:
        chosen = self.claim_type(claim_type)
        return chosen.windows if chosen is not None and chosen.windows else self.windows

    def anchor_date(self, anchor: DeadlineAnchor, dates: ClaimDates) -> date | None:
        if anchor is DeadlineAnchor.IMPORT_DATE:
            found = _iso_date(dates.facts.get(IMPORT_DATE_FACT))
            if found is None and self.direction is TradeDirection.IMPORT:
                return dates.declaration_date
            return found
        if anchor is DeadlineAnchor.EXIT_DATE:
            return dates.exited_on or dates.cleared_on or dates.declaration_date
        return dates.declaration_date

    def deadline(self, claim_type: str | None, dates: ClaimDates) -> Deadline | None:
        """The claim's deadline: the window in force on its anchor date (None when the anchor
        isn't known or no window covers it)."""
        for window in self.windows_for(claim_type):
            anchor_date = self.anchor_date(window.anchor, dates)
            if anchor_date is not None and window.applies(anchor_date):
                return Deadline(window.deadline(anchor_date), window, anchor_date)
        return None

    def blockers(self, facts: IncentiveFacts) -> tuple[Blocker, ...]:
        built_in: list[Blocker] = []
        if self.claim_types and self.claim_type(facts.claim_type) is None:
            names = ", ".join(t.name for t in self.claim_types)
            built_in.append(
                Blocker("claim_type_missing", f"Choose the kind of {self.name} claim: {names}.")
            )
        on = facts.declaration_date
        if self.verified and on is not None and not self.in_force(on):
            built_in.append(
                Blocker(
                    "programme_not_in_force",
                    f"{self.name} doesn't cover declarations dated {on.isoformat()}"
                    f" (in force {_span(self.effective_from, self.effective_to)}).",
                )
            )
        found = (rule(facts) for rule in self.rules)
        return (*built_in, *(b for b in found if b is not None))


def _span(start: date | None, end: date | None) -> str:
    if start and end:
        return f"{start.isoformat()} to {end.isoformat()}"
    if start:
        return f"from {start.isoformat()}"
    return f"until {end.isoformat()}" if end else "always"


def _iso_date(value: object) -> date | None:
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


# ---------------------------------------------------------------------------------------------
# Realisation of export proceeds (ADR 0045): payment received -> bank advice -> certificate


class StageRecorder(StrEnum):
    PAYMENT = "payment"  # recorded by the system when the payment is matched to the invoice
    PERSON = "person"  # a person records it, with the document's reference


@dataclass(frozen=True, slots=True)
class RealisationStage:
    code: str
    name: str
    recorded_by: StageRecorder = StageRecorder.PERSON
    reference_label: str | None = None
    # Once this stage is recorded, the filing data is drafted (data only, never filed).
    drafts_filing: bool = False


@dataclass(frozen=True, slots=True)
class RealisationFacts:
    invoice_ref: str
    invoice_date: date
    invoice_currency: str
    invoice_amount: Decimal
    realised_amount: Decimal
    realised_on: date
    payment_reference: str | None
    bank_advice_ref: str | None
    declaration_ref: str | None
    declaration_date: date | None
    buyer_name: str
    buyer_country: str | None
    # --- #641 the inward remittance (and its mapping) the payment arrived on; pack-neutral names,
    # all None when no remittance is mapped to the invoice.
    port_code: str | None = None
    remittance_reference: str | None = None
    remittance_issue_date: date | None = None
    remittance_date: date | None = None
    remittance_currency: str | None = None
    remittance_mapped_amount: Decimal | None = None
    remittance_bank_code: str | None = None
    remittance_branch_code: str | None = None
    remittance_purpose_code: str | None = None
    # The IRM's lines name different ports: the port code is left for the person to pick.
    port_code_conflict: bool = False


type FilingDraftBuilder = Callable[[RealisationFacts], dict[str, str | None]]


@dataclass(frozen=True, slots=True)
class RealisationPeriod:
    """How long exporters have to realise proceeds, for invoices dated in a window (ADR 0105).
    A period with a `currency` applies only to invoices in that currency and wins over a general
    one for the same date."""

    months: int
    basis: str  # what the period is counted from, in the regulation's words
    sources: tuple[str, ...]
    effective_from: date | None = None  # inclusive; None: since ever
    effective_to: date | None = None  # inclusive; None: until further notice
    currency: str | None = None
    # What still needs a primary source before relying on this row (shown with it).
    verify: str | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.months <= 60:
            raise ValueError("a realisation period is 1-60 months")
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("a period can't end before it starts")

    def applies(self, on: date, currency: str) -> bool:
        if self.currency is not None and self.currency != currency:
            return False
        if self.effective_from is not None and on < self.effective_from:
            return False
        return self.effective_to is None or on <= self.effective_to


# ---------------------------------------------------------------------------------------------
# Realisation certificates (ADR 0104): the pack reads the certificate data a person uploads


@dataclass(frozen=True, slots=True)
class CertificateRow:
    """One certificate as the pack read it from an uploaded file (all values checked)."""

    line_no: int
    number: str
    issued_on: date
    status: CertificateStatus
    currency: str
    amount: Decimal
    realised_on: date
    declaration_ref: str | None = None
    declaration_date: date | None = None
    bill_ref: str | None = None
    port_code: str | None = None
    utilisation: str | None = None
    raw: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RowIssue:
    line_no: int
    code: str  # stable: missing_value, bad_date, bad_amount, bad_currency, ...
    detail: str


@dataclass(frozen=True, slots=True)
class CertificateParse:
    rows: tuple[CertificateRow, ...]
    issues: tuple[RowIssue, ...]


class CertificateFormatError(ValueError):
    """The file's columns aren't the certificate format the pack knows (nothing is imported)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


# (headers, [(line number, cells)]) -> rows and per-line issues; raises CertificateFormatError.
type CertificateReader = Callable[
    [Sequence[str], Sequence[tuple[int, Sequence[str | None]]]], CertificateParse
]


@dataclass(frozen=True, slots=True)
class CertificateFormat:
    name: str  # what people call the certificate ("e-BRC")
    reader: CertificateReader
    # The realisation stage a certificate proves (its number is that stage's reference).
    completes_stage: str
    sources: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


# --- #865 export proceeds countdown
@dataclass(frozen=True, slots=True)
class CautionRule:
    """When unrealised proceeds put an exporter at risk of the regulator's caution list. A
    `None` threshold means no official source states a number of days: the countdown then shows
    `overdue`, never `caution`."""

    label: str
    after_days_overdue: int | None
    sources: tuple[str, ...]
    accessed_on: date | None = None
    verified: bool = False
    verify: str | None = None
    notes: tuple[str, ...] = ()
    # --- #885 caution alert: the regulator's restriction on further exports once proceeds stay
    # unrealised this many months past the due date (None: the pack states none), in its words.
    restriction_after_months: int | None = None
    restriction_label: str | None = None
    # --- end #885

    def __post_init__(self) -> None:
        if self.after_days_overdue is not None and not 1 <= self.after_days_overdue <= 3650:
            raise ValueError("a caution threshold is 1-3650 days overdue")
        if not self.sources:
            raise ValueError("a caution rule cites its sources")
        # --- #885 caution alert
        months = self.restriction_after_months
        if months is not None and not 1 <= months <= 120:
            raise ValueError("a restriction applies 1-120 months after the due date")
        if months is not None and not (self.restriction_label or "").strip():
            raise ValueError("a restriction states what it restricts (restriction_label)")
        # --- end #885


# --- end #865


@dataclass(frozen=True, slots=True)
class RealisationScheme:
    name: str
    stages: tuple[RealisationStage, ...]
    filing_name: str | None = None
    filing_draft: FilingDraftBuilder | None = None
    # Fallback: proceeds realised within this many months of the invoice date (None: no rule).
    deadline_months: int | None = None
    directions: tuple[TradeDirection, ...] = (TradeDirection.EXPORT,)
    notes: tuple[str, ...] = field(default=())
    # Effective-dated periods (ADR 0105); they win over `deadline_months` when one applies.
    periods: tuple[RealisationPeriod, ...] = ()
    # The certificate people import to complete realisation (ADR 0104), if the pack has one.
    certificate: CertificateFormat | None = None
    # --- #283 realisation requests: what the pack allows (ADR 0375); none -> request_not_in_pack.
    requests: tuple[RealisationRequestRule, ...] = ()
    # --- end #283
    # --- #865 export proceeds countdown: the regulator's caution list, and which declaration
    # field names the bank that tracks the shipping bill (IN: "ad_code"); the core reads both.
    caution: CautionRule | None = None
    declaration_bank_field: str | None = None
    # --- end #865

    def __post_init__(self) -> None:
        if not self.stages or self.stages[0].recorded_by is not StageRecorder.PAYMENT:
            raise ValueError("a realisation scheme starts with the payment stage")
        codes = [s.code for s in self.stages]
        if len(codes) != len(set(codes)):
            raise ValueError("realisation stage codes must be unique")
        if self.certificate is not None and self.certificate.completes_stage != codes[-1]:
            raise ValueError("a certificate completes the last realisation stage")

    def stage(self, code: str) -> RealisationStage | None:
        return next((s for s in self.stages if s.code == code), None)

    def index(self, code: str) -> int:
        return next(n for n, s in enumerate(self.stages) if s.code == code)

    def period_for(self, on: date, currency: str) -> RealisationPeriod | None:
        """The period in force on `on` for an invoice in `currency` (currency-specific first)."""
        found = [p for p in self.periods if p.applies(on, currency)]
        specific = [p for p in found if p.currency is not None]
        candidates = specific or found
        return candidates[0] if candidates else None

    def deadline_months_for(self, on: date, currency: str) -> int | None:
        period = self.period_for(on, currency)
        return period.months if period is not None else self.deadline_months


# ---------------------------------------------------------------------------------------------
# Inward remittances (ADR 0104): the bank's message about money received from abroad


@dataclass(frozen=True, slots=True)
class PurposeCode:
    code: str
    name: str
    # The certificate (e-BRC) can be generated from a remittance with this purpose.
    certificate_eligible: bool


@dataclass(frozen=True, slots=True)
class RemittanceScheme:
    name: str  # "Inward remittance message (IRM)"
    short_name: str  # "IRM"
    reference_label: str
    reference_pattern: re.Pattern[str]
    bank_code_label: str
    bank_code_pattern: re.Pattern[str]
    branch_code_label: str
    branch_code_pattern: re.Pattern[str]
    purpose_pattern: re.Pattern[str]
    purpose_codes: tuple[PurposeCode, ...] = ()
    sources: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def purpose(self, code: str) -> PurposeCode | None:
        return next((p for p in self.purpose_codes if p.code == code), None)

    def certificate_eligible(self, code: str | None) -> bool:
        """Unknown or missing purpose codes are not assumed eligible."""
        found = self.purpose(code) if code else None
        return found is not None and found.certificate_eligible


# ---------------------------------------------------------------------------------------------
# Effective-dated parameters a pack publishes (SET-11, ADR 0105)


@dataclass(frozen=True, slots=True)
class PackParameter:
    key: str
    label: str
    value: str
    sources: tuple[str, ...]
    unit: str | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    applies_to: str | None = None
    verify: str | None = None


# ---------------------------------------------------------------------------------------------
# Statutory record retention (ADR 0068): which documents a deleted workspace must keep, how long


@dataclass(frozen=True, slots=True)
class RecordRetention:
    """Trade and accounting records the law of the tenant's country requires to be kept. When a
    workspace is deleted, current documents of these types are kept (file + record, nothing else)
    until `years` after they were issued (or received), then removed."""

    years: int
    document_types: frozenset[str]
    basis: str  # the rule, in words, for the deletion screen and the audit
    sources: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not 0 <= self.years <= 30:
            raise ValueError("retention years must be 0-30")

    def retain_until(self, document_type: str, issued: date) -> date | None:
        """The date until which a document must be kept, or None when it needn't be."""
        if self.years == 0 or document_type not in self.document_types:
            return None
        try:
            return issued.replace(year=issued.year + self.years)
        except ValueError:  # 29 February
            return issued.replace(year=issued.year + self.years, day=28)


# Commercial, transport and customs records most jurisdictions require exporters and importers to
# keep. Packs narrow or widen the list.
TRADE_RECORD_TYPES = frozenset(
    {
        "CI",
        "CUSTOMS_DEC",
        "BL",
        "SWB",
        "AWB",
        "CMR",
        "COO",
        "COO_PREF",
        "FREIGHT_INV",
        "PAYMENT_ADVICE",
    }
)


# ---------------------------------------------------------------------------------------------
# Company registrations (ADR 0078): the numbers a business holds in this jurisdiction


@dataclass(frozen=True, slots=True)
class RegistrationType:
    """A registration a company holds (IEC, AD code, LUT, RCMC, AEO...). Tax ids become
    registration types too (`CountryPack.registration_types`), so one screen holds them all."""

    code: str  # stable key, upper-case
    name: str
    # None: free text (an issuer-specific number without a public shape).
    validator: TaxIdValidator | None = None
    hint: str = ""
    # The registration lapses: it carries an expiry date and gets renewal reminders.
    expires: bool = False
    # Printed as the seller's id on trade documents (PI, invoice) when the company holds it.
    on_trade_documents: bool = False
    # Several registrations of this type may be live at once (AD codes, one per port).
    multiple: bool = False

    def validate(self, raw: str) -> Result[str]:
        if self.validator is not None:
            return self.validator(raw)
        value = " ".join(raw.split())
        if not value:
            return failed(ValidationCode.REQUIRED, field=self.name)
        if len(value) > 64:
            return failed(
                ValidationCode.TAX_ID_FORMAT, name=self.name, hint="at most 64 characters"
            )
        return passed(value)


@dataclass(frozen=True, slots=True)
class AccountingProfile:
    """What the jurisdiction calls things in the books an accounts system keeps (ADR 0117): the
    name of the indirect tax a note's tax part is (IN: GST), shown when mapping its ledger."""

    tax_label: str = "Tax"


# Accepted in every jurisdiction for registrations the pack doesn't model (free text).
OTHER_REGISTRATION = RegistrationType("OTHER", "Other registration", hint="as issued", expires=True)


# ---------------------------------------------------------------------------------------------
# Declarations printed on documents we generate (ADR 0124): the wording a jurisdiction prescribes


@dataclass(frozen=True, slots=True)
class DeclarationFacts:
    """What a document declaration's condition may look at. Master data only, never message
    text: the document's type and direction, and the registrations the issuing company holds on
    the document date (type code -> number)."""

    document_type: str
    trade_direction: TradeDirection
    registrations: Mapping[str, str] = field(default_factory=dict)
    payment_method: str | None = None
    has_lc: bool = False
    # --- #38 trade flow (ADR 0301): how the goods move; None when the caller doesn't know,
    # which a condition treats like `direct` (today's behaviour).
    trade_flow: TradeFlow | None = None
    # --- end #38


type DeclarationCondition = Callable[[DeclarationFacts], bool]


@dataclass(frozen=True, slots=True)
class DocumentDeclaration:
    """A sentence a document of these types prints. `text` is the wording as the rule gives it;
    `{TYPE}` placeholders take the number of the company's registration of that type (a
    declaration whose registration is missing never applies). `label` names a translatable
    version in the document label catalog (generic wording only: statutory wording prints as the
    law words it). `replaces` drops `_global` declarations of those codes."""

    code: str  # stable, lower_snake with dots ("in.ci.export_under_lut")
    document_types: frozenset[str]
    text: str
    directions: tuple[TradeDirection, ...] = (TradeDirection.EXPORT,)
    when: DeclarationCondition | None = None
    label: str | None = None
    replaces: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    verify: str | None = None
    # --- #66 invoice legends: the invoice's tax treatment legend says this already, so a document
    # of an invoice that has a treatment doesn't print it (one endorsement only, ADR 0230).
    superseded_by_treatment: bool = False
    # --- end #66

    def placeholders(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(re.findall(r"\{([A-Z][A-Z0-9_]*)\}", self.text)))

    def applies(self, facts: DeclarationFacts) -> bool:
        if facts.document_type not in self.document_types:
            return False
        if facts.trade_direction not in self.directions:
            return False
        if any(not facts.registrations.get(p) for p in self.placeholders()):
            return False
        return self.when is None or self.when(facts)

    def render(self, facts: DeclarationFacts) -> str:
        """The text with each registration number filled in (call only when it applies)."""
        return re.sub(
            r"\{([A-Z][A-Z0-9_]*)\}", lambda m: facts.registrations[m.group(1)], self.text
        )


@dataclass(frozen=True, slots=True)
class CountryPack:
    code: str  # ISO alpha-2, "EU", or "_global"
    name: str
    default_currency: str
    fiscal_year_start_month: int  # 1-12, the usual default; tenants may override
    tariff: TariffSchedule
    tax_ids: tuple[TaxIdType, ...] = ()
    declarations: tuple[DeclarationType, ...] = ()
    incentive_programs: tuple[IncentiveProgram, ...] = ()
    customs_systems: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    member_state: str | None = None  # set when an EU member state resolves to the EU pack
    # Pack-defined realisation tracking; None when the jurisdiction has none (ADR 0045).
    realisation: RealisationScheme | None = None
    # Statutory record retention; None falls back to the `_global` pack's rule (ADR 0068).
    record_retention: RecordRetention | None = None
    # Registrations beyond the tax ids (ADR 0078): export licences, bank codes, certifications.
    registrations: tuple[RegistrationType, ...] = ()
    # Inward remittance messages people map to invoices and declarations (ADR 0104).
    remittance: RemittanceScheme | None = None
    # Effective-dated parameters shown on SET-11 (ADR 0105).
    parameters: tuple[PackParameter, ...] = ()
    # Pack framework v2 (ADR 0230, `app/packs/facts.py`): facts with provenance. Empty means the
    # pack states nothing yet, never "no such rule".
    tax_treatments: tuple[TaxTreatment, ...] = ()
    e_invoice: tuple[EInvoiceScheme, ...] = ()
    retention: tuple[RetentionRule, ...] = ()
    customs_value: tuple[CustomsValueRule, ...] = ()
    advance_filings: tuple[AdvanceFiling, ...] = ()
    calendar: tuple[PackCalendar, ...] = ()
    residency: Residency | None = None
    document_languages: tuple[DocumentLanguageRule, ...] = ()
    numbering: tuple[NumberingRule, ...] = ()
    # Declarations its documents must print (ADR 0124); `_global`'s print everywhere unless
    # a country declaration replaces them.
    document_declarations: tuple[DocumentDeclaration, ...] = ()
    # Accounting labels for voucher sync (ADR 0117); None means the generic "Tax".
    accounting: AccountingProfile | None = None
    # --- #21 pack tiers
    # Rules the jurisdiction doesn't have, stated as facts (ADR 0300): they let a tier row reach
    # Deep where "no such rule" is the honest answer. Empty: the pack states none.
    no_rules: tuple[NoRule, ...] = ()
    # --- end #21
    # --- #109 export-control contracts
    # Control lists products are classified against (ADR 0284). Empty: the pack states none yet.
    export_control_regimes: tuple[ExportControlRegime, ...] = ()
    # --- end #109

    def __post_init__(self) -> None:
        if not 1 <= self.fiscal_year_start_month <= 12:
            raise ValueError("fiscal_year_start_month must be 1-12")

    def facts(self) -> Iterator[PackFact]:
        """Every v2 fact the pack states, nested ones (evidence, levies) after their parent."""
        return (fact for _, fact in self.keyed_facts())

    def keyed_facts(self) -> Iterator[tuple[str, PackFact]]:
        """Every v2 fact with a stable key: its kind and code (`retention:CUSTOMS_RECORDS`,
        `calendar`), then its member state and window when it has them
        (`retention:BUSINESS_RECORDS:NL`, `tax_treatment:EXPORT:2025-07-01..`); a nested fact
        extends its parent's key (`tax_treatment:EXPORT_LUT:evidence`). The VERIFY register
        anchors facts to verify by these keys (ADR 0127, ADR 0230)."""

        def key(fact: PackFact, *parts: str) -> str:
            out = list(parts)
            if fact.member_state is not None:
                out.append(fact.member_state)
            if fact.effective_from is not None or fact.effective_to is not None:
                start, end = fact.effective_from, fact.effective_to
                out.append(
                    f"{start.isoformat() if start else ''}..{end.isoformat() if end else ''}"
                )
            return ":".join(out)

        for treatment in self.tax_treatments:
            parent = key(treatment, "tax_treatment", treatment.code)
            yield parent, treatment
            if treatment.evidence is not None:
                yield key(treatment.evidence, parent, "evidence"), treatment.evidence
        for scheme in self.e_invoice:
            yield key(scheme, "e_invoice", scheme.code), scheme
        for rule in self.retention:
            yield key(rule, "retention", rule.code), rule
        for value in self.customs_value:
            parent = key(value, "customs_value")
            yield parent, value
            for levy in value.levies:
                yield key(levy, parent, "levy", levy.code), levy
        for filing in self.advance_filings:
            yield key(filing, "advance_filing", filing.code), filing
        for calendar_row in self.calendar:
            yield key(calendar_row, "calendar"), calendar_row
        for residency_rule in self.residency.rules if self.residency is not None else ():
            yield key(residency_rule, "residency", residency_rule.code), residency_rule
        for language in self.document_languages:
            yield key(language, "document_language", language.document), language
        for numbering in self.numbering:
            yield key(numbering, "numbering", numbering.document), numbering
        # --- #21 pack tiers: last, so no other fact's key changes (`no_rule:NO_FX_RULE`).
        for no_rule in self.no_rules:
            yield key(no_rule, "no_rule", no_rule.code), no_rule
        # --- #109 export-control contracts: after #21's, so no other fact's key changes.
        for regime in self.export_control_regimes:
            yield key(regime, "export_control_regime", regime.code), regime
        # --- #339 government files: last, so no other fact's key changes (`gov_file:<CODE>`).
        for kind in self.gov_file_kinds:
            yield key(kind, "gov_file", kind.code), kind
        # --- #864 IGST refund pre-check: after #339's, so no other fact's key changes.
        for return_kind in self.tax_return_kinds:
            yield key(return_kind, "tax_return", return_kind.code), return_kind
        # --- #867 tax refund schemes: after #864's, so no other fact's key changes.
        for refund in self.tax_refund_schemes:
            yield key(refund, "tax_refund_scheme", refund.code), refund

    def narrowed_to(self, member_state: str) -> CountryPack:
        """The pack with only the union-wide facts and `member_state`'s own (EU pack)."""

        def keep[F: PackFact](facts: tuple[F, ...]) -> tuple[F, ...]:
            return tuple(f for f in facts if f.member_state in (None, member_state))

        # --- #211 member-state e-invoicing: a member state's own treatment with a union row's
        # code, direction and validity window stands in for that row, in its place, so the
        # member state's invoice sees one option per code (ADR 0330 "Member-state e-invoicing").
        def own_over_union(treatments: tuple[TaxTreatment, ...]) -> tuple[TaxTreatment, ...]:
            def slot(t: TaxTreatment) -> tuple[object, ...]:
                return (t.code, t.direction, t.effective_from, t.effective_to)

            own = {slot(t): t for t in treatments if t.member_state == member_state}
            union = {slot(t) for t in treatments if t.member_state is None}
            return tuple(
                own.get(slot(t), t) if t.member_state is None else t
                for t in keep(treatments)
                if t.member_state is None or slot(t) not in union
            )

        residency = self.residency
        return dataclasses.replace(
            self,
            tax_treatments=own_over_union(self.tax_treatments),
            e_invoice=keep(self.e_invoice),
            retention=keep(self.retention),
            customs_value=tuple(
                dataclasses.replace(rule, levies=keep(rule.levies))
                for rule in keep(self.customs_value)
            ),
            advance_filings=keep(self.advance_filings),
            calendar=keep(self.calendar),
            residency=dataclasses.replace(residency, rules=keep(residency.rules))
            if residency is not None
            else None,
            document_languages=keep(self.document_languages),
            numbering=keep(self.numbering),
            no_rules=keep(self.no_rules),  # --- #21 pack tiers
            export_control_regimes=keep(self.export_control_regimes),  # --- #109
            gov_file_kinds=keep(self.gov_file_kinds),  # --- #339 government files
            tax_return_kinds=keep(self.tax_return_kinds),  # --- #864 IGST refund pre-check
            tax_refund_schemes=keep(self.tax_refund_schemes),  # --- #867 tax refund schemes
        )

    def tax_treatment(self, code: str, on: date | None = None) -> TaxTreatment | None:
        """The treatment with this code (in force on `on`, when given)."""
        key = code.strip().upper()
        return next(
            (t for t in self.tax_treatments if t.code == key and (on is None or t.in_force(on))),
            None,
        )

    def e_invoice_scheme(self, code: str, on: date | None = None) -> EInvoiceScheme | None:
        key = code.strip().upper()
        return next(
            (s for s in self.e_invoice if s.code == key and (on is None or s.in_force(on))), None
        )

    def calendar_on(self, on: date) -> PackCalendar | None:
        return next((c for c in self.calendar if c.in_force(on)), None)

    def customs_value_on(self, on: date) -> CustomsValueRule | None:
        return next((r for r in self.customs_value if r.in_force(on)), None)

    @property
    def country(self) -> str | None:
        """The ISO country this pack instance serves (None for `_global` and plain `EU`)."""
        if self.member_state:
            return self.member_state
        return self.code if len(self.code) == 2 and self.code != "EU" else None

    def tax_id_type(self, code: str) -> TaxIdType | None:
        key = code.strip().upper()
        return next((t for t in self.tax_ids if t.code == key), None)

    def validate_tax_id(self, type_code: str, raw: str) -> Result[str]:
        t = self.tax_id_type(type_code)
        if t is None:
            return failed(
                ValidationCode.TAX_ID_TYPE_UNKNOWN,
                tax_id_type=type_code.strip().upper(),
                country=self.name,
            )
        return t.validate(raw)

    def validate_tariff_code(
        self, raw: str, direction: TradeDirection = TradeDirection.IMPORT
    ) -> Result[str]:
        return validate_hs_code(
            raw,
            lengths=self.tariff.digits_for(direction),
            schedule=self.tariff.name_for(direction),
            allow_national_chapters=self.tariff.national_chapters,
        )

    def registration_types(self) -> tuple[RegistrationType, ...]:
        """Every registration a company can record here: the pack's own types, then its tax ids
        (a tax id with the same code as a pack registration is not repeated), then OTHER."""
        own = {r.code for r in self.registrations}
        from_tax_ids = tuple(
            RegistrationType(
                t.code,
                t.name,
                t.validator,
                hint=t.hint,
                on_trade_documents=t.on_trade_documents and t.holder is not TaxIdHolder.INDIVIDUAL,
            )
            for t in self.tax_ids
            if t.code not in own
        )
        return (*self.registrations, *from_tax_ids, OTHER_REGISTRATION)

    def registration_type(self, code: str) -> RegistrationType | None:
        key = code.strip().upper()
        return next((r for r in self.registration_types() if r.code == key), None)

    def validate_registration(self, type_code: str, raw: str) -> Result[str]:
        r = self.registration_type(type_code)
        if r is None:
            return failed(
                ValidationCode.REGISTRATION_TYPE_UNKNOWN,
                registration_type=type_code.strip().upper(),
                country=self.name,
            )
        return r.validate(raw)

    def declarations_for(self, direction: TradeDirection) -> tuple[DeclarationType, ...]:
        return tuple(d for d in self.declarations if d.direction is direction)

    # --- #38 trade flow (ADR 0301)
    def declaration_for(self, direction: TradeDirection, flow: TradeFlow) -> DeclarationType | None:
        """The home-country customs declaration goods moving this way need, or None when the
        home country takes no declaration for them. Default: the pack's first declaration for
        the direction for `direct` and `re_export` (the goods cross the home border); None for
        `merchant` (they never touch it) and `transshipment` (they stay on a through bill of
        lading, never imported). A pack whose rules differ answers here; the core never decides.
        """
        if flow in (TradeFlow.MERCHANT, TradeFlow.TRANSSHIPMENT):
            return None
        return next(iter(self.declarations_for(direction)), None)

    # --- end #38

    def incentive_program(self, code: str) -> IncentiveProgram | None:
        key = code.strip().upper()
        return next((p for p in self.incentive_programs if p.code == key), None)

    def realisation_for(self, direction: TradeDirection) -> RealisationScheme | None:
        scheme = self.realisation
        return scheme if scheme is not None and direction in scheme.directions else None

    # --- #109 export-control contracts
    def export_control_regime(
        self, code: str, on: date | None = None
    ) -> ExportControlRegime | None:
        """The regime with this code (in force on `on`, when given)."""
        key = code.strip().upper()
        return next(
            (
                r
                for r in self.export_control_regimes
                if r.code == key and (on is None or r.in_force(on))
            ),
            None,
        )

    # --- end #109

    # --- #241 bank facilities: the pack's names for the core's facility kinds.
    # Pairs of (kind, label); a kind the pack doesn't name gets the generic English label.
    facility_labels: tuple[tuple[str, str], ...] = ()

    def facility_label(self, kind: str) -> str:
        """The local name of a facility kind ("Packing credit" in India)."""
        return dict(self.facility_labels).get(kind) or GENERIC_FACILITY_LABELS.get(kind, kind)

    # --- end #241

    # --- #294 returns: duty relief on goods re-imported after export (ADR 0413). Empty: the
    # pack states none, so `reimport_relief` is None (the `_global` default; no relief invented).
    reimport_reliefs: tuple[ReimportRelief, ...] = ()

    def reimport_relief(self, facts: ReimportFacts) -> ReimportRelief | None:
        """The pack's relief (declaration type, relief code) for these re-imported goods, the first
        that applies; None when the pack states none."""
        return next((r for r in self.reimport_reliefs if r.applies(facts)), None)

    # --- end #294

    # --- #301 job work (ADR 0414): how long material sent for job work may stay out before the
    # law treats it as supplied, per goods class (`input`, `capital_goods`), in days; and the
    # document types sending material for job work needs (a job-work challan). Empty: the pack
    # states none (the `_global` default), so no return period is set and no document required.
    job_work_return_days: tuple[tuple[str, int], ...] = ()
    job_work_document_types: tuple[str, ...] = ()

    def job_work_return_period(self, goods_class: str) -> int | None:
        """Days the goods class may stay at the job worker; None when the pack sets no limit."""
        return dict(self.job_work_return_days).get(goods_class)

    def job_work_documents(self) -> list[str]:
        """Document type codes material sent for job work needs (empty: none)."""
        return list(self.job_work_document_types)

    # --- end #301

    # --- #339 government files (ADR 0396): files the jurisdiction's portals take or return.
    # Empty: the pack declares none yet.
    gov_file_kinds: tuple[GovFileKind, ...] = ()

    def gov_file_kind(self, code: str, on: date | None = None) -> GovFileKind | None:
        """The government file kind with this code (in force on `on`, when given)."""
        key = code.strip().upper()
        return next(
            (k for k in self.gov_file_kinds if k.code == key and (on is None or k.in_force(on))),
            None,
        )

    # --- end #339

    # --- #864 IGST refund pre-check: tax returns read back to check export declarations.
    # Empty: the pack declares none yet.
    tax_return_kinds: tuple[TaxReturnKind, ...] = ()

    def tax_return_kind(self, code: str, on: date | None = None) -> TaxReturnKind | None:
        """The tax return kind with this code (in force on `on`, when given)."""
        key = code.strip().upper()
        return next(
            (k for k in self.tax_return_kinds if k.code == key and (on is None or k.in_force(on))),
            None,
        )

    # --- end #864

    # --- #867 tax refund schemes: refunds of unutilised tax credit the pack's law allows.
    # Empty: the pack declares none yet.
    tax_refund_schemes: tuple[TaxRefundScheme, ...] = ()

    def tax_refund_scheme(self, code: str, on: date | None = None) -> TaxRefundScheme | None:
        """The tax refund scheme with this code (in force on `on`, when given)."""
        key = code.strip().upper()
        return next(
            (
                s
                for s in self.tax_refund_schemes
                if s.code == key and (on is None or s.in_force(on))
            ),
            None,
        )

    # --- end #867


# ---------------------------------------------------------------------------------------------
# Helpers for writing tax-id validators

_SEPARATORS = re.compile(r"[\s\-./]+")
# Arabic-Indic and Extended (Persian) Arabic-Indic digits -> ASCII (EG, AE, MA documents).
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹０１２３４５６７８９", "0123456789" * 3)


def normalize_tax_id(raw: str) -> str:
    """Strip spaces, dashes, dots and slashes; ASCII digits; upper-case."""
    return _SEPARATORS.sub("", raw.translate(_DIGITS)).upper()


def check_tax_id(
    raw: str,
    *,
    name: str,
    hint: str,
    pattern: re.Pattern[str],
    checksum: Callable[[str], bool] | None = None,
    checksum_status: ChecksumStatus = ChecksumStatus.VERIFIED,
    bad_prefix: Callable[[str], str | None] | None = None,
    normalize: Callable[[str], str] = normalize_tax_id,
) -> Result[str]:
    """Shared flow: normalise → required → pattern → issued prefix → check digit.

    A checksum failure is an error for VERIFIED algorithms and a warning for UNOFFICIAL ones.
    """
    value = normalize(raw)
    if not value:
        return failed(ValidationCode.REQUIRED, field=name)
    if not pattern.fullmatch(value):
        return failed(ValidationCode.TAX_ID_FORMAT, name=name, hint=hint)
    if bad_prefix is not None:
        prefix = bad_prefix(value)
        if prefix is not None:
            return failed(ValidationCode.TAX_ID_PREFIX, value, name=name, prefix=prefix)
    if checksum is not None and not checksum(value):
        if checksum_status is ChecksumStatus.UNOFFICIAL:
            return passed(value, warning(ValidationCode.TAX_ID_CHECKSUM, name=name))
        return failed(ValidationCode.TAX_ID_CHECKSUM, value, name=name)
    return passed(value)


def first_valid(raw: str, *validators: TaxIdValidator) -> Result[str]:
    """Accept the first validator that passes without warnings; else the most specific outcome:
    a warning-only pass, then a failure past the format stage (prefix/checksum), then the first
    validator's format error."""
    results = [v(raw) for v in validators]
    for r in results:
        if r.ok and not r.warnings:
            return r
    for r in results:
        if r.ok:
            return r
    shallow = {ValidationCode.TAX_ID_FORMAT, ValidationCode.REQUIRED}
    return next((r for r in results if r.code not in shallow), results[0])


# --- #315 scrips: duty-credit scrips (ADR 0377)

# What a scrip's validity is counted from. Only the scrip's creation (India's e-scrips) so far.
SCRIP_VALIDITY_FROM = ("creation",)


@dataclass(frozen=True, slots=True, kw_only=True)
class ScripTerms:
    """How a programme's duty-credit scrips live (ADR 0377): valid `validity_months` from their
    creation, transferable to another trader or not, with the sources that say so. A scrip's
    expiry date defaults to `expires_on(issued_on)`; an unverified term still gives the default
    (a person can change it, with a reason)."""

    validity_months: int
    transferable: bool
    validity_from: str = "creation"
    sources: tuple[str, ...] = ()
    verified: bool = True
    verify: str | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.validity_months <= 120:
            raise ValueError("a scrip is valid between 1 and 120 months")
        if self.validity_from not in SCRIP_VALIDITY_FROM:
            raise ValueError(f"scrip validity runs from one of {SCRIP_VALIDITY_FROM}")
        if not self.sources or not all(s.startswith("https://") for s in self.sources):
            raise ValueError("scrip terms cite their sources as https links")
        if not self.verified and not self.verify:
            raise ValueError("unverified scrip terms say what to verify")

    def expires_on(self, issued_on: date) -> date:
        """The default expiry: `validity_months` after the scrip's creation (a 29 Feb creation
        expires on the 28th in a common year)."""
        return add_months(issued_on, self.validity_months)


# --- #283 realisation requests
# Extension, write-off and reduction requests for unrealised export proceeds (ADR 0375). The pack
# says which kinds its regulator allows, who decides and the limits it publishes. Limits are
# advisory: a request above one is still recorded, with an `above_pack_limit` warning, because
# the bank decides. A pack without a rule for a kind refuses it (never a generic fallback).


class RealisationRequestKind(StrEnum):
    EXTENSION = "extension"  # more time to realise the proceeds
    WRITE_OFF = "write_off"  # nothing more will be realised of an amount
    REDUCTION = "reduction"  # the export value is reduced (claim, discount, short payment)


class RequestLimitMeasure(StrEnum):
    """What a limit is compared with."""

    # Whole months from the latest current deadline to the requested date.
    EXTENSION_MONTHS = "extension_months"
    # The requested amount as a percentage of the invoices' total value.
    PERCENT_OF_EXPORT_VALUE = "percent_of_export_value"
    # Each invoice's value (per invoice / shipping bill), in the limit's currency.
    EXPORT_VALUE = "export_value"
    # The requested amount, in the limit's currency.
    AMOUNT = "amount"


_MONEY_MEASURES = frozenset({RequestLimitMeasure.EXPORT_VALUE, RequestLimitMeasure.AMOUNT})
_HUNDRED = Decimal(100)


@dataclass(frozen=True, slots=True)
class RequestLimit:
    """A limit the regulator publishes for a request kind, effective-dated, with its sources."""

    key: str
    label: str
    measure: RequestLimitMeasure
    value: Decimal
    sources: tuple[str, ...]
    # When the sources were read (the citation's access date).
    accessed_on: date | None = None
    currency: str | None = None  # money measures only
    effective_from: date | None = None  # inclusive
    effective_to: date | None = None  # inclusive
    verified: bool = False
    verify: str | None = None

    def __post_init__(self) -> None:
        if self.value <= 0:
            raise ValueError("a request limit is positive")
        if (self.measure in _MONEY_MEASURES) != (self.currency is not None):
            raise ValueError("money limits carry a currency; other limits don't")
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("a limit can't end before it starts")
        if not self.sources:
            raise ValueError("a request limit cites its sources")

    @property
    def unit(self) -> str:
        if self.measure is RequestLimitMeasure.EXTENSION_MONTHS:
            return "months"
        if self.measure is RequestLimitMeasure.PERCENT_OF_EXPORT_VALUE:
            return "percent"
        assert self.currency is not None
        return self.currency

    def applies(self, on: date) -> bool:
        if self.effective_from is not None and on < self.effective_from:
            return False
        return self.effective_to is None or on <= self.effective_to


@dataclass(frozen=True, slots=True)
class RealisationRequestRule:
    """What the pack's regulator allows for one kind of request."""

    kind: RealisationRequestKind
    authority: str  # who decides, e.g. "Authorised Dealer (AD) bank"
    sources: tuple[str, ...]
    accessed_on: date | None = None
    limits: tuple[RequestLimit, ...] = ()
    required_documents: tuple[str, ...] = ()
    # The letter template the letter ticket renders (a key, not a file).
    letter_template: str | None = None
    notes: tuple[str, ...] = ()
    verified: bool = False
    verify: str | None = None

    def __post_init__(self) -> None:
        if not self.sources:
            raise ValueError("a request rule cites its sources")
        keys = [limit.key for limit in self.limits]
        if len(keys) != len(set(keys)):
            raise ValueError("request limit keys must be unique within a rule")

    def limits_on(self, on: date) -> tuple[RequestLimit, ...]:
        return tuple(limit for limit in self.limits if limit.applies(on))


def request_rule(
    scheme: RealisationScheme | None, kind: RealisationRequestKind
) -> RealisationRequestRule | None:
    """The scheme's rule for `kind`, or None when the pack has none (409 request_not_in_pack)."""
    if scheme is None:
        return None
    return next((r for r in scheme.requests if r.kind is kind), None)


@dataclass(frozen=True, slots=True)
class RequestInvoice:
    """One invoice of a request as the limit checks read it."""

    ref: str
    currency: str
    total: Decimal
    # The invoice's value in the workspace's base currency at its booked rate, when it has one.
    base_currency: str | None = None
    base_total: Decimal | None = None

    def value_in(self, currency: str) -> Decimal | None:
        if currency == self.currency:
            return self.total
        if currency == self.base_currency and self.base_total is not None:
            return self.base_total
        return None


@dataclass(frozen=True, slots=True)
class RequestFacts:
    on: date  # the day the request is checked
    currency: str
    invoices: tuple[RequestInvoice, ...]
    amount: Decimal | None = None
    requested_date: date | None = None
    current_deadline: date | None = None  # the latest deadline the request moves


@dataclass(frozen=True, slots=True)
class RequestFinding:
    """`above_pack_limit` (the request is above the limit) or `limit_not_checked` (the facts
    can't be compared with it, e.g. no rate to the limit's currency)."""

    code: str
    limit: RequestLimit
    actual: Decimal | None = None
    invoice_ref: str | None = None


def _months_later(day: date, months: int) -> date:
    month = day.month - 1 + months
    year = day.year + month // 12
    month = month % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _whole_months(start: date, end: date) -> int:
    """The fewest whole months after `start` that reach `end`."""
    months = (end.year - start.year) * 12 + end.month - start.month
    months = max(months, 0)
    while _months_later(start, months) < end:
        months += 1
    return months


def check_request(rule: RealisationRequestRule, facts: RequestFacts) -> list[RequestFinding]:
    """Compare a request with the rule's limits in force on `facts.on` (advisory only)."""
    out: list[RequestFinding] = []
    for limit in rule.limits_on(facts.on):
        if limit.measure is RequestLimitMeasure.EXTENSION_MONTHS:
            if facts.requested_date is None:
                continue
            if facts.current_deadline is None:
                out.append(RequestFinding("limit_not_checked", limit))
                continue
            months = _whole_months(facts.current_deadline, facts.requested_date)
            if months > limit.value:
                out.append(RequestFinding("above_pack_limit", limit, Decimal(months)))
        elif limit.measure is RequestLimitMeasure.PERCENT_OF_EXPORT_VALUE:
            if facts.amount is None:
                continue
            total = sum((i.total for i in facts.invoices), Decimal(0))
            if total <= 0:
                out.append(RequestFinding("limit_not_checked", limit))
                continue
            percent = facts.amount * _HUNDRED / total
            if percent > limit.value:
                out.append(
                    RequestFinding("above_pack_limit", limit, percent.quantize(Decimal("0.01")))
                )
        elif limit.measure is RequestLimitMeasure.EXPORT_VALUE:
            assert limit.currency is not None
            for invoice in facts.invoices:
                value = invoice.value_in(limit.currency)
                if value is None:
                    out.append(RequestFinding("limit_not_checked", limit, invoice_ref=invoice.ref))
                elif value > limit.value:
                    out.append(
                        RequestFinding("above_pack_limit", limit, value, invoice_ref=invoice.ref)
                    )
        else:  # AMOUNT
            if facts.amount is None:
                continue
            if limit.currency != facts.currency:
                out.append(RequestFinding("limit_not_checked", limit))
            elif facts.amount > limit.value:
                out.append(RequestFinding("above_pack_limit", limit, facts.amount))
    return out


# --- end #283


# --- #241 bank facilities
# The `_global` default: jurisdiction-neutral English names for the core's facility kinds.
GENERIC_FACILITY_LABELS: dict[str, str] = {
    "pre_shipment": "Pre-shipment credit",
    "pre_shipment_fc": "Pre-shipment credit (foreign currency)",
    "bill_discounting": "Bill discounting",
    "bill_negotiation": "Bill negotiation",
    "overdraft": "Overdraft",
    "import_loan": "Import loan",
    "trade_loan": "Trade loan",
}
# --- end #241


# --- #294 returns
# Goods that come back after export usually re-enter free of duty, on conditions (proof of export,
# a time limit, no processing abroad). The pack says which declaration type and relief code apply;
# the core only passes the facts of the return (ADR 0413, hard rule 9).


@dataclass(frozen=True, slots=True, kw_only=True)
class ReimportFacts:
    """What a pack needs to decide a re-import relief. Countries are ISO alpha-2; the export
    declaration is the original shipment's latest live one (None when none was recorded)."""

    importing_country: str
    exported_to: str | None
    export_declaration_number: str | None
    export_declaration_date: date | None
    reimported_on: date
    resolution: str
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class ReimportRelief:
    """A pack's relief for returned goods: its code, the import declaration type (a
    `DeclarationType.code` of the pack) and the conditions a person checks. `within_months`
    bounds the time since the export declaration (None: no limit stated)."""

    code: str
    name: str
    declaration_type: str | None = None
    within_months: int | None = None
    conditions: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.code.strip() or not self.name.strip():
            raise ValueError("a re-import relief has a code and a name")
        if self.within_months is not None and not 1 <= self.within_months <= 240:
            raise ValueError("within_months is between 1 and 240")
        if not self.sources or not all(s.startswith("https://") for s in self.sources):
            raise ValueError("a re-import relief cites its sources as https links")

    def applies(self, facts: ReimportFacts) -> bool:
        if self.within_months is None:
            return True
        exported = facts.export_declaration_date
        return exported is not None and facts.reimported_on <= add_months(
            exported, self.within_months
        )


# --- end #294


def irm_rule_applies(scheme: RealisationScheme, has_remittance_scheme: bool) -> bool:
    """A mapped IRM proves stage index 1 only when the pack has remittances and such a stage."""
    return has_remittance_scheme and len(scheme.stages) >= 2

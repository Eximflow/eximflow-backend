"""Value sets for shipment execution (C2): the parties block, transport documents, VGM, the packing
list and per-buyer document rules (ADRs 0090-0093).

Mirrored by CHECK constraints in migration 0052 (ADR 0006: no Postgres enums). Imports nothing
from the app, like `app.core.constants`.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class FreightTerms(StrEnum):
    """Who pays the main carriage: the seller (prepaid) or the buyer at destination (collect)."""

    PREPAID = "prepaid"
    COLLECT = "collect"


class InsuranceResponsibility(StrEnum):
    """Who arranges cargo insurance for the main carriage."""

    SELLER = "seller"
    BUYER = "buyer"


# Incoterms 2020 D-terms: the seller bears the risk until the goods reach the destination, so cover
# for the main carriage is the seller's concern even where the rule doesn't oblige it (ADR 0090).
RISK_TO_DESTINATION_TERMS: Final = frozenset({"DAP", "DPU", "DDP"})


class TransportDocumentType(StrEnum):
    """`document_types` codes of the transport documents a shipment can carry."""

    BL = "BL"  # bill of lading (sea), incl. sea waybills (`bl_form`)
    AWB = "AWB"  # air waybill
    CMR = "CMR"  # road consignment note
    CIM = "CIM"  # rail consignment note


class TransportDocumentLevel(StrEnum):
    """The carrier's (master) document or the forwarder's (house) one."""

    MASTER = "master"
    HOUSE = "house"


class BlForm(StrEnum):
    """How a bill of lading transfers the goods (BL only)."""

    ORDER = "order"  # negotiable: "to order", transferred by endorsement
    STRAIGHT = "straight"  # named consignee, not negotiable
    SEA_WAYBILL = "sea_waybill"  # non-negotiable receipt, no originals to surrender


class TransportDocumentStatus(StrEnum):
    """Draft received -> draft approved by us -> issued by the carrier -> released (ADR 0090)."""

    DRAFT = "draft"
    DRAFT_APPROVED = "draft_approved"
    ISSUED = "issued"
    RELEASED = "released"


TRANSPORT_DOCUMENT_ORDER: Final[tuple[TransportDocumentStatus, ...]] = tuple(
    TransportDocumentStatus
)


class ReleaseMethod(StrEnum):
    """How the transport document (or the cargo) was released to the buyer or bank."""

    ORIGINALS_COURIERED = "originals_couriered"
    BANK_PRESENTATION = "bank_presentation"
    TELEX_RELEASE = "telex_release"  # originals surrendered at origin
    SEA_WAYBILL = "sea_waybill"  # nothing to surrender
    EXPRESS_RELEASE = "express_release"
    ELECTRONIC = "electronic"  # an electronic BL / air waybill transferred on a platform


class VgmMassUnit(StrEnum):
    """Units a VGM may be declared in (the guidelines don't prescribe one; carriers take both)."""

    KGM = "KGM"
    LBR = "LBR"


class PackingListStatus(StrEnum):
    DRAFT = "draft"
    FINAL = "final"


class Legalisation(StrEnum):
    """How a buyer wants a document legalised (per-buyer rules, PTY-08)."""

    NONE = "none"
    CHAMBER_OF_COMMERCE = "chamber_of_commerce"
    APOSTILLE = "apostille"
    EMBASSY = "embassy"
    CONSULATE = "consulate"
    NOTARY = "notary"


class PackingCheck(StrEnum):
    """Consistency findings of a packing list (ADR 0092). Blocking ones stop `finalize`."""

    NO_PACKAGES = "no_packages"
    LINE_PACKAGES_MISMATCH = "line_packages_mismatch"
    LINE_WEIGHT_MISMATCH = "line_weight_mismatch"
    CONTAINER_CONTENTS_MISMATCH = "container_contents_mismatch"
    PACKAGE_UNALLOCATED = "package_unallocated"
    PACKAGE_NUMBER_GAP = "package_number_gap"
    LINE_QUANTITY_DIFFERS = "line_quantity_differs"
    TOTAL_OVERRIDDEN = "total_overridden"
    GROSS_TOTAL_BELOW_NET = "gross_total_below_net"


BLOCKING_PACKING_CHECKS: Final = frozenset(
    {
        PackingCheck.NO_PACKAGES,
        PackingCheck.GROSS_TOTAL_BELOW_NET,
        PackingCheck.LINE_PACKAGES_MISMATCH,
        PackingCheck.LINE_WEIGHT_MISMATCH,
        PackingCheck.CONTAINER_CONTENTS_MISMATCH,
        PackingCheck.PACKAGE_UNALLOCATED,
    }
)


class DeadlineKind(StrEnum):
    """Items of the shipment summary's next deadlines (SHP-03a)."""

    CUTOFF = "cutoff"
    DOCUMENT_DUE = "document_due"
    SAILING = "sailing"
    ARRIVAL = "arrival"
    INVOICE_DUE = "invoice_due"
    REALISATION_DUE = "realisation_due"
    TASK_DUE = "task_due"

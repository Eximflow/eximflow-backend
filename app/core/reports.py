"""The report catalogue (RPT-01…RPT-09, ADR 0109): what each report shows and accepts.

Pure data plus parsing. A `Report` lists its columns (type, the column holding a money column's
currency or a quantity's unit, who may see it, whether it sums), its filters, its group-by options
and its default sort. The SQL that produces the rows lives in `app/repositories/reports/`, one
source per report, whose selected column names are these keys; the service resolves jurisdiction
labels (shipping bill, e-BRC, programmes) from the workspace's country pack (`resolve`), hides
columns the caller may not see (`Visibility`) and validates `filters`, `group_by` and `sort`
(`parse_request`). Nothing here touches a database.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Final

from app.core import copy
from app.core.access_policy import AccessPolicy, FieldClass, SensitiveResource, field_visible
from app.core.constants import ProductCategory
from app.core.copy.margin_freight_reports import FREIGHT_MODE_LABELS, VARIANCE_DRIVER_LABELS  # #313
from app.core.exceptions import ValidationFailedError
from app.core.permissions import Permission
from app.core.report_constants import (
    REPORT_FILTERS_MAX_BYTES,
    REPORT_PAGE_PREFIX,
    ColumnType,
    FilterType,
    RealisationProgress,
    ReportKey,
    ReportRequirement,
    SalesCompare,
    SalesDimension,
    Sensitivity,
)
from app.core.rules_constants import LCStatus

# ---------------------------------------------------------------- definitions


@dataclass(frozen=True, slots=True)
class Column:
    key: str
    type: ColumnType
    sensitivity: Sensitivity = Sensitivity.NONE
    # COSTS columns: which class of the caller's field policy decides them (ADR 0145).
    field_class: FieldClass | None = None
    summable: bool = False
    sortable: bool = True
    # MONEY: the row column holding the ISO 4217 code, or the workspace's base currency.
    currency_column: str | None = None
    base_currency: bool = False
    # QUANTITY: the row column holding the unit code.
    unit_column: str | None = None
    # ENUM: code -> label.
    options: Mapping[str, str] | None = None
    # REF: the row column holding the record's id, and the record kind (ADR 0075 subject type).
    link_column: str | None = None
    link_type: str | None = None
    # Totals stay blank while any row lacks a value (a base amount without an FX rate, ADR 0103).
    strict_total: bool = False
    # Only where the workspace's pack has this (realisation columns of the export register).
    requires: ReportRequirement | None = None
    # A base-currency column: the foreign-currency column it converts (missing rates are named).
    base_of: str | None = None
    # A figure the source rounds per row: the row column with its unrounded value. Totals add
    # the unrounded values and round once (ADR 0109 §4), so they never drift from the engines
    # owners compare them with (the ageing report).
    exact_column: str | None = None
    label: str = ""

    @property
    def title(self) -> str:
        return self.label or copy.REPORT_COLUMNS[self.key]


@dataclass(frozen=True, slots=True)
class Filter:
    key: str
    type: FilterType
    # The row column compared (default: the key); TEXT searches `columns`.
    column: str | None = None
    columns: tuple[str, ...] = ()
    options: Mapping[str, str] | None = None
    sensitivity: Sensitivity = Sensitivity.NONE
    field_class: FieldClass | None = None
    # A parameter of the report (the FX rate source) rather than a condition on rows.
    parameter: bool = False
    label: str = ""
    # --- #299 sales report: a parameter enum that takes several values (a parameter takes one).
    multiple: bool = False
    # --- end #299

    @property
    def target(self) -> str:
        return self.column or self.key

    @property
    def title(self) -> str:
        return self.label or copy.REPORT_FILTERS[self.key]


@dataclass(frozen=True, slots=True)
class Group:
    key: str
    column: str  # the row column holding the group's key
    label_column: str  # ... and its label
    sensitivity: Sensitivity = Sensitivity.NONE
    field_class: FieldClass | None = None
    label: str = ""

    @property
    def title(self) -> str:
        return self.label or copy.REPORT_GROUPS[self.key]


@dataclass(frozen=True, slots=True)
class Sort:
    column: str
    descending: bool = False

    def __str__(self) -> str:
        return f"-{self.column}" if self.descending else self.column


@dataclass(frozen=True, slots=True)
class Report:
    key: ReportKey
    screen: str
    # Any one of these lets a member open the report.
    permissions: frozenset[Permission]
    columns: tuple[Column, ...]
    filters: tuple[Filter, ...]
    groups: tuple[Group, ...]
    default_sort: Sort
    requires: ReportRequirement | None = None
    title_override: str = ""
    # The record whose costs, margins and suppliers the COSTS columns show (ADR 0145).
    cost_resource: SensitiveResource = SensitiveResource.SALES_ORDER
    # --- #295 lc report: filters applied when the request leaves them out (the LC register hides
    # cancelled LCs unless the status filter names them). Used by `parse_request` only.
    default_filters: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # --- end #295
    # --- #299 sales report: the group-by picks what one row is. The service turns it into the
    # `dimension` parameter filter (the source aggregates by it, `ReportSqlContext.params`), so
    # the engine pages flat rows and an export keeps the choice with its filters.
    group_as_parameter: bool = False
    # --- end #299
    # --- #314 licences report: only where the workspace's pack defines duty-relief (licence)
    # programmes (`PackTerms.licence_programmes`); not a `ReportRequirement` of its own.
    requires_licences: bool = False
    # --- end #314

    @property
    def title(self) -> str:
        return self.title_override or copy.REPORT_TITLES[self.key.value]

    @property
    def description(self) -> str:
        return copy.REPORT_DESCRIPTIONS[self.key.value]

    def column(self, key: str) -> Column | None:
        return next((c for c in self.columns if c.key == key), None)

    def filter(self, key: str) -> Filter | None:
        return next((f for f in self.filters if f.key == key), None)

    def group(self, key: str) -> Group | None:
        return next((g for g in self.groups if g.key == key), None)


# ---------------------------------------------------------------- visibility


@dataclass(frozen=True, slots=True)
class Visibility:
    """What the caller may see: costs, margins and suppliers (the field policy, ADR 0145; a
    margin or supplier flag left out follows `costs`) and receivable amounts (`finance:read`)."""

    costs: bool
    amounts: bool
    margins: bool | None = None
    suppliers: bool | None = None

    def allows(self, sensitivity: Sensitivity, field_class: FieldClass | None = None) -> bool:
        match sensitivity:
            case Sensitivity.COSTS:
                if field_class is FieldClass.MARGIN:
                    return self.costs if self.margins is None else self.margins
                if field_class is FieldClass.SUPPLIER:
                    return self.costs if self.suppliers is None else self.suppliers
                return self.costs
            case Sensitivity.AMOUNTS:
                return self.amounts
            case Sensitivity.NONE:
                return True


def report_visibility(policy: AccessPolicy, report: Report) -> Visibility:
    """A caller's visibility on one report, from their field policy on the record the report's
    COSTS columns come from (ADR 0145)."""
    resource = report.cost_resource
    return Visibility(
        costs=field_visible(policy, FieldClass.COST, resource)
        and (
            report.key != ReportKey.FREIGHT
            or field_visible(policy, FieldClass.COST, SensitiveResource.FREIGHT)
        ),
        amounts=Permission.FINANCE_READ in policy.permissions,
        margins=field_visible(policy, FieldClass.MARGIN, resource),
        suppliers=field_visible(policy, FieldClass.SUPPLIER, resource),
    )


def visible(report: Report, vis: Visibility) -> Report:
    """The report as this caller may see it: hidden columns, filters and groups removed."""
    hidden = {c.key for c in report.columns if not vis.allows(c.sensitivity, c.field_class)}
    return replace(
        report,
        columns=tuple(c for c in report.columns if c.key not in hidden),
        filters=tuple(
            f
            for f in report.filters
            if vis.allows(f.sensitivity, f.field_class) and f.target not in hidden
        ),
        groups=tuple(
            g
            for g in report.groups
            if vis.allows(g.sensitivity, g.field_class) and g.label_column not in hidden
        ),
    )


# ---------------------------------------------------------------- jurisdiction labels


@dataclass(frozen=True, slots=True)
class PackTerms:
    """What the workspace's country pack calls things (built by the service from the pack)."""

    realisation: bool = False
    incentives: bool = False
    # Column key -> label (shipping bill number, port code, FOB value, e-BRC number…).
    labels: Mapping[str, str] = field(default_factory=dict)
    # Incentive programme code -> name.
    programmes: Mapping[str, str] = field(default_factory=dict)
    # --- #314 licences report: the pack's duty-relief programme code -> name (`pack_terms` always
    # fills it). None: terms not built from a pack, where relief programmes follow `incentives`
    # (a relief is a kind of incentive programme) and the catalogue's own options stay.
    licence_programmes: Mapping[str, str] | None = None
    # --- end #314

    def has(self, requirement: ReportRequirement | None) -> bool:
        match requirement:
            case None:
                return True
            case ReportRequirement.REALISATION:
                return self.realisation
            case ReportRequirement.INCENTIVES:
                return self.incentives


def available(report: Report, terms: PackTerms) -> bool:
    # --- #314 licences report
    if report.requires_licences:
        if terms.licence_programmes is None:
            return terms.incentives
        if not terms.licence_programmes:
            return False
    # --- end #314
    return terms.has(report.requires)


def resolve(report: Report, terms: PackTerms) -> Report:
    """Labels and options from the pack; columns the pack has no use for are dropped, with the
    filters and groups on them."""
    dropped = {c.key for c in report.columns if not terms.has(c.requires)}
    columns = tuple(
        replace(
            c,
            label=terms.labels.get(c.key, c.label),
            options=terms.programmes if c.key == "programme" else c.options,
        )
        for c in report.columns
        if c.key not in dropped
    )
    filters = tuple(
        replace(
            f,
            label=terms.labels.get(f.key, f.label),
            options=terms.programmes if f.key == "programme" else f.options,
        )
        for f in report.filters
        if f.target not in dropped
    )
    groups = tuple(g for g in report.groups if g.label_column not in dropped)
    # --- #314 licences report: the `type` options are the pack's licence programmes.
    if report.requires_licences and terms.licence_programmes is not None:
        options = dict(terms.licence_programmes)
        columns = tuple(replace(c, options=options) if c.key == "type" else c for c in columns)
        filters = tuple(replace(f, options=options) if f.key == "type" else f for f in filters)
    # --- end #314
    return replace(report, columns=columns, filters=filters, groups=groups)


# ---------------------------------------------------------------- the reports

_SO_OPEN: Final = {s: copy.ORDER_STATUS_LABELS[s] for s in ("confirmed", "partially_shipped")}
_SHIPMENT_STATUS: Final = dict(copy.TRACK_STATE_LABELS["shipment"])
_DIRECTIONS: Final = dict(copy.REPORT_OPTIONS["trade_direction"])
_MODES: Final = dict(copy.REPORT_OPTIONS["mode"])
_PROVIDERS: Final = dict(copy.REPORT_OPTIONS["provider"])
_STAGES: Final = dict(copy.REPORT_OPTIONS["stage"])
_LEVELS: Final = dict(copy.REPORT_OPTIONS["level"])
_PENDING_DOC: Final = {
    s: copy.REQUIRED_DOC_STATUS_LABELS[s] for s in ("missing", "received", "in_review")
}
_OPEN_CLAIMS: Final = {
    s: copy.INCENTIVE_STATUS_LABELS[s] for s in ("eligible", "blocked", "claimed", "sanctioned")
}
_PROGRESS: Final = {p.value: copy.REPORT_OPTIONS["progress"][p.value] for p in RealisationProgress}
_RATE_SOURCES: Final = dict(copy.REPORT_OPTIONS["rate_source"])

_READ: Final = frozenset({Permission.TRADE_READ})
# Receivables and post-shipment money: trade readers see the rows, finance sees the amounts.
_MONEY_READ: Final = frozenset({Permission.TRADE_READ, Permission.FINANCE_READ})


def _ref(key: str, link_column: str, link_type: str) -> Column:
    return Column(key, ColumnType.REF, link_column=link_column, link_type=link_type)


def _text(key: str, **kw: object) -> Column:
    return Column(key, ColumnType.TEXT, **kw)  # type: ignore[arg-type]


def _money(key: str, currency: str = "currency", **kw: object) -> Column:
    return Column(key, ColumnType.MONEY, currency_column=currency, **kw)  # type: ignore[arg-type]


def _base(key: str, base_of: str, **kw: object) -> Column:
    return Column(
        key,
        ColumnType.MONEY,
        base_currency=True,
        summable=True,
        strict_total=True,
        base_of=base_of,
        exact_column=f"{key}_exact",
        **kw,  # type: ignore[arg-type]
    )


def _qty(key: str) -> Column:
    return Column(key, ColumnType.QUANTITY, unit_column="unit", summable=True)


def _enum(key: str, options: Mapping[str, str], **kw: object) -> Column:
    return Column(key, ColumnType.ENUM, options=options, **kw)  # type: ignore[arg-type]


def _customer_group() -> Group:
    return Group("customer", "customer_id", "customer")


ORDER_BOOK = Report(
    key=ReportKey.ORDER_BOOK,
    screen="RPT-03",
    permissions=_READ,
    columns=(
        _ref("order_ref", "order_id", "sales_order"),
        _text("customer"),
        _text("customer_po"),
        _enum("order_status", _SO_OPEN),
        Column("line_no", ColumnType.INTEGER),
        _text("product"),
        _text("sku"),
        _text("unit"),
        _qty("ordered_qty"),
        _qty("cancelled_qty"),
        _qty("shipped_qty"),
        _qty("balance_qty"),
        _text("unconverted_units", sortable=False),
        _text("currency"),
        _money("unit_price"),
        _money("balance_value", summable=True, exact_column="balance_value_exact"),
        _base("balance_value_base", "balance_value"),
        Column("latest_ship_date", ColumnType.DATE),
        Column("days_late", ColumnType.INTEGER),
        _text("supplier", sensitivity=Sensitivity.COSTS, field_class=FieldClass.SUPPLIER),
        _money("unit_cost", sensitivity=Sensitivity.COSTS, field_class=FieldClass.COST),
        _money(
            "balance_cost",
            sensitivity=Sensitivity.COSTS,
            field_class=FieldClass.COST,
            summable=True,
            exact_column="balance_cost_exact",
        ),
        Column(
            "margin_pct",
            ColumnType.PERCENT,
            sensitivity=Sensitivity.COSTS,
            field_class=FieldClass.MARGIN,
        ),
    ),
    filters=(
        Filter("customer_id", FilterType.PARTY),
        Filter("product_id", FilterType.PRODUCT),
        Filter("currency", FilterType.CURRENCY),
        Filter("order_status", FilterType.ENUM, options=_SO_OPEN),
        Filter("latest_ship_date", FilterType.DATE_RANGE),
        Filter("late_only", FilterType.FLAG, column="is_late"),
        Filter(
            "supplier_id",
            FilterType.PARTY,
            sensitivity=Sensitivity.COSTS,
            field_class=FieldClass.SUPPLIER,
        ),
        Filter("q", FilterType.TEXT, columns=("order_ref", "customer_po", "product", "sku")),
    ),
    groups=(
        _customer_group(),
        Group("product", "product_id", "product"),
        Group("order", "order_id", "order_ref"),
        Group("currency", "currency", "currency"),
        Group("ship_month", "ship_month", "ship_month"),
        Group("order_status", "order_status", "order_status"),
        Group(
            "supplier",
            "supplier_id",
            "supplier",
            sensitivity=Sensitivity.COSTS,
            field_class=FieldClass.SUPPLIER,
        ),
    ),
    default_sort=Sort("latest_ship_date"),
)

_TRACK_ENUMS: Final = {
    "ops_state": dict(copy.TRACK_STATE_LABELS["ops"]),
    "documents_state": dict(copy.TRACK_STATE_LABELS["documents"]),
    "money_state": dict(copy.TRACK_STATE_LABELS["money"]),
    "regulatory_state": dict(copy.TRACK_STATE_LABELS["regulatory"]),
}

SHIPMENT_REGISTER = Report(
    key=ReportKey.SHIPMENT_REGISTER,
    screen="RPT-04",
    permissions=_READ,
    columns=(
        _ref("shipment_ref", "shipment_id", "shipment"),
        _enum("trade_direction", _DIRECTIONS),
        _text("customer"),
        _text("consignee"),
        _ref("order_ref", "order_id", "sales_order"),
        _enum("status", _SHIPMENT_STATUS),
        _enum("phase", dict(copy.PHASE_LABELS)),
        *(_enum(k, v) for k, v in _TRACK_ENUMS.items()),
        _enum("mode", _MODES),
        _text("pol"),
        _text("pod"),
        _text("destination_country"),
        _text("incoterm"),
        Column("etd", ColumnType.DATETIME),
        Column("eta", ColumnType.DATETIME),
        _text("forwarder"),
        _text("carrier"),
        _text("customs_broker"),
        _text("booking_number"),
        _text("vessel"),
        _text("voyage"),
        _text("bl_number"),
        Column("containers", ColumnType.INTEGER, summable=True),
        _enum("risk_level", dict(copy.RISK_LABELS)),
        Column("delay_hours", ColumnType.INTEGER),
        _text("value_currency"),
        _money("value", currency="value_currency", summable=True),
        _text("owner"),
    ),
    filters=(
        Filter("customer_id", FilterType.PARTY),
        Filter("trade_direction", FilterType.ENUM, options=_DIRECTIONS),
        Filter("status", FilterType.ENUM, options=_SHIPMENT_STATUS),
        Filter("phase", FilterType.ENUM, options=dict(copy.PHASE_LABELS)),
        *(Filter(k, FilterType.ENUM, options=v) for k, v in _TRACK_ENUMS.items()),
        Filter("mode", FilterType.ENUM, options=_MODES),
        Filter("pol", FilterType.PORT),
        Filter("pod", FilterType.PORT),
        Filter("destination_country", FilterType.COUNTRY),
        Filter("etd", FilterType.DATE_RANGE),
        Filter("eta", FilterType.DATE_RANGE),
        Filter("risk_level", FilterType.ENUM, options=dict(copy.RISK_LABELS)),
        Filter("owner_id", FilterType.USER),
        Filter(
            "q",
            FilterType.TEXT,
            columns=("shipment_ref", "booking_number", "bl_number", "customer"),
        ),
    ),
    groups=(
        _customer_group(),
        Group("phase", "phase", "phase"),
        Group("status", "status", "status"),
        *(Group(k, k, k) for k in _TRACK_ENUMS),
        Group("pol", "pol", "pol"),
        Group("pod", "pod", "pod"),
        Group("destination_country", "destination_country", "destination_country"),
        Group("etd_month", "etd_month", "etd_month"),
        Group("risk_level", "risk_level", "risk_level"),
        Group("mode", "mode", "mode"),
        Group("forwarder", "forwarder_id", "forwarder"),
        Group("carrier", "carrier_id", "carrier"),
        Group("owner", "owner_id", "owner"),
    ),
    default_sort=Sort("etd"),
)

PENDING_DOCUMENTS = Report(
    key=ReportKey.PENDING_DOCUMENTS,
    screen="RPT-05",
    permissions=_READ,
    columns=(
        _ref("shipment_ref", "shipment_id", "shipment"),
        _text("customer"),
        _text("document"),
        _text("document_type"),
        _enum("provider", _PROVIDERS),
        _enum("stage", _STAGES),
        _enum("level", _LEVELS),
        _enum("status", _PENDING_DOC),
        _text("owner"),
        Column("due_at", ColumnType.DATETIME),
        Column("overdue", ColumnType.BOOLEAN),
        Column("days_to_due", ColumnType.INTEGER),
        Column("etd", ColumnType.DATETIME),
        Column("doc_cutoff", ColumnType.DATETIME),
        _enum("phase", dict(copy.PHASE_LABELS)),
        _text("note", sortable=False),
    ),
    filters=(
        Filter("shipment_id", FilterType.SHIPMENT),
        Filter("customer_id", FilterType.PARTY),
        Filter("owner_id", FilterType.USER),
        Filter("status", FilterType.ENUM, options=_PENDING_DOC),
        Filter("provider", FilterType.ENUM, options=_PROVIDERS),
        Filter("stage", FilterType.ENUM, options=_STAGES),
        Filter("level", FilterType.ENUM, options=_LEVELS),
        Filter("overdue_only", FilterType.FLAG, column="overdue"),
        Filter("due_at", FilterType.DATE_RANGE),
        Filter("etd", FilterType.DATE_RANGE),
        Filter("q", FilterType.TEXT, columns=("shipment_ref", "document", "document_type")),
    ),
    groups=(
        Group("shipment", "shipment_id", "shipment_ref"),
        _customer_group(),
        Group("owner", "owner_id", "owner"),
        Group("provider", "provider", "provider"),
        Group("stage", "stage", "stage"),
        Group("status", "status", "status"),
        Group("document_type", "document_type", "document"),
    ),
    default_sort=Sort("due_at"),
)

_BUCKETS: Final = dict(copy.BUCKET_LABELS)
_AMOUNTS: Final = Sensitivity.AMOUNTS

RECEIVABLES_AGEING = Report(
    key=ReportKey.RECEIVABLES_AGEING,
    screen="RPT-06",
    permissions=_MONEY_READ,
    columns=(
        _ref("invoice_ref", "invoice_id", "invoice"),
        _text("customer"),
        _text("customer_country"),
        _ref("shipment_ref", "shipment_id", "shipment"),
        _text("currency"),
        Column("issue_date", ColumnType.DATE),
        Column("due_date", ColumnType.DATE),
        Column("days_overdue", ColumnType.INTEGER),
        _enum("bucket", _BUCKETS),
        _money("outstanding", sensitivity=_AMOUNTS, summable=True),
        *(
            _money(f"bucket_{b}", sensitivity=_AMOUNTS, summable=True, sortable=False)
            for b in ("current", "1_30", "31_60", "61_90", "90_plus")
        ),
        Column("lc_secured", ColumnType.BOOLEAN),
        _base("outstanding_base", "outstanding", sensitivity=_AMOUNTS),
        Column("base_rate", ColumnType.RATE, sensitivity=_AMOUNTS),
        Column("base_rate_date", ColumnType.DATE, sensitivity=_AMOUNTS),
    ),
    filters=(
        Filter("customer_id", FilterType.PARTY),
        Filter("currency", FilterType.CURRENCY),
        Filter("bucket", FilterType.ENUM, options=_BUCKETS),
        Filter("overdue_only", FilterType.FLAG, column="is_overdue"),
        Filter("due_date", FilterType.DATE_RANGE),
        Filter("lc_secured", FilterType.FLAG),
        Filter("rate_source", FilterType.ENUM, options=_RATE_SOURCES, parameter=True),
        Filter("q", FilterType.TEXT, columns=("invoice_ref", "customer")),
    ),
    groups=(
        _customer_group(),
        Group("currency", "currency", "currency"),
        Group("bucket", "bucket", "bucket"),
        Group("due_month", "due_month", "due_month"),
        Group("customer_country", "customer_country", "customer_country"),
    ),
    default_sort=Sort("due_date"),
)

REALISATION_PENDING = Report(
    key=ReportKey.REALISATION_PENDING,
    screen="RPT-07",
    permissions=_MONEY_READ,
    requires=ReportRequirement.REALISATION,
    columns=(
        _ref("invoice_ref", "invoice_id", "invoice"),
        Column("invoice_date", ColumnType.DATE),
        _text("customer"),
        _ref("shipment_ref", "shipment_id", "shipment"),
        _text("declaration_number"),
        Column("declaration_date", ColumnType.DATE),
        _text("port"),
        _text("currency"),
        _money("invoice_value", sensitivity=_AMOUNTS, summable=True),
        _money("received", sensitivity=_AMOUNTS, summable=True),
        _money("outstanding", sensitivity=_AMOUNTS, summable=True),
        _money("awaiting_certificate", sensitivity=_AMOUNTS, summable=True),
        _base("outstanding_base", "outstanding", sensitivity=_AMOUNTS),
        Column("deadline", ColumnType.DATE),
        Column("days_left", ColumnType.INTEGER),
        Column("overdue", ColumnType.BOOLEAN),
        _enum("progress", _PROGRESS),
    ),
    filters=(
        Filter("customer_id", FilterType.PARTY),
        Filter("shipment_id", FilterType.SHIPMENT),
        Filter("currency", FilterType.CURRENCY),
        Filter("progress", FilterType.ENUM, options=_PROGRESS),
        Filter("overdue_only", FilterType.FLAG, column="overdue"),
        Filter("deadline", FilterType.DATE_RANGE),
        Filter("invoice_date", FilterType.DATE_RANGE),
        Filter(
            "q",
            FilterType.TEXT,
            columns=("invoice_ref", "declaration_number", "customer", "shipment_ref"),
        ),
    ),
    groups=(
        _customer_group(),
        Group("currency", "currency", "currency"),
        Group("progress", "progress", "progress"),
        Group("deadline_month", "deadline_month", "deadline_month"),
        Group("port", "port", "port"),
    ),
    default_sort=Sort("deadline"),
)

INCENTIVES_PENDING = Report(
    key=ReportKey.INCENTIVES_PENDING,
    screen="RPT-08",
    permissions=_MONEY_READ,
    requires=ReportRequirement.INCENTIVES,
    columns=(
        _enum("programme", {}),
        _ref("shipment_ref", "shipment_id", "shipment"),
        _text("customer"),
        _text("declaration_number"),
        Column("declaration_date", ColumnType.DATE),
        _enum("status", _OPEN_CLAIMS),
        Column("blockers", ColumnType.INTEGER),
        _text("blocker", sortable=False),
        _text("currency"),
        _money("expected", sensitivity=_AMOUNTS, summable=True),
        _money("claimed", sensitivity=_AMOUNTS, summable=True),
        _money("received", sensitivity=_AMOUNTS, summable=True),
        _money("pending", sensitivity=_AMOUNTS, summable=True),
        Column("claim_deadline", ColumnType.DATE),
        Column("days_left", ColumnType.INTEGER),
        Column("overdue", ColumnType.BOOLEAN),
        _text("scrip_ref"),
        _text("broker"),
    ),
    filters=(
        Filter("programme", FilterType.ENUM, options={}),
        Filter("status", FilterType.ENUM, options=_OPEN_CLAIMS),
        Filter("customer_id", FilterType.PARTY),
        Filter("shipment_id", FilterType.SHIPMENT),
        Filter("claim_deadline", FilterType.DATE_RANGE),
        Filter("blocked_only", FilterType.FLAG, column="is_blocked"),
        Filter("overdue_only", FilterType.FLAG, column="overdue"),
        Filter("q", FilterType.TEXT, columns=("shipment_ref", "declaration_number", "scrip_ref")),
    ),
    groups=(
        Group("programme", "programme", "programme"),
        Group("status", "status", "status"),
        _customer_group(),
        Group("currency", "currency", "currency"),
        Group("deadline_month", "deadline_month", "deadline_month"),
    ),
    default_sort=Sort("claim_deadline"),
)

EXPORT_REGISTER = Report(
    key=ReportKey.EXPORT_REGISTER,
    screen="RPT-09",
    permissions=_READ,
    columns=(
        _ref("invoice_ref", "invoice_id", "invoice"),
        Column("invoice_date", ColumnType.DATE),
        _text("customer"),
        _text("buyer_country"),
        _ref("shipment_ref", "shipment_id", "shipment"),
        _text("declaration_number"),
        Column("declaration_date", ColumnType.DATE),
        _text("port"),
        Column("cleared_on", ColumnType.DATE),
        _text("pol"),
        _text("pod"),
        _text("destination_country"),
        _text("hs_codes", sortable=False),
        _text("currency"),
        _money("invoice_value", sensitivity=_AMOUNTS, summable=True),
        _text("fob_currency"),
        _money("fob_value", currency="fob_currency", summable=True),
        _text("fob_base_currency"),
        _money("fob_base", currency="fob_base_currency", summable=True),
        Column("fob_rate", ColumnType.RATE),
        _text("bl_number"),
        Column("bl_date", ColumnType.DATE),
        _money(
            "realised",
            sensitivity=_AMOUNTS,
            summable=True,
            requires=ReportRequirement.REALISATION,
        ),
        _enum("realisation", _PROGRESS, requires=ReportRequirement.REALISATION),
        _text("certificate_number", requires=ReportRequirement.REALISATION),
        Column("certificate_date", ColumnType.DATE, requires=ReportRequirement.REALISATION),
    ),
    filters=(
        Filter("customer_id", FilterType.PARTY),
        Filter("invoice_date", FilterType.DATE_RANGE),
        Filter("declaration_date", FilterType.DATE_RANGE),
        Filter("currency", FilterType.CURRENCY),
        Filter("destination_country", FilterType.COUNTRY),
        Filter("port", FilterType.PORT),
        Filter("realisation", FilterType.ENUM, options=_PROGRESS),
        Filter("missing_declaration", FilterType.FLAG),
        Filter(
            "q",
            FilterType.TEXT,
            columns=("invoice_ref", "declaration_number", "bl_number", "customer"),
        ),
    ),
    groups=(
        _customer_group(),
        Group("destination_country", "destination_country", "destination_country"),
        Group("port", "port", "port"),
        Group("currency", "currency", "currency"),
        Group("invoice_month", "invoice_month", "invoice_month"),
        Group("realisation", "realisation", "realisation"),
    ),
    default_sort=Sort("invoice_date"),
)

# --- #295 lc report (ADR 0394)

_LC_STATUS: Final = {s.value: copy.LC_STATUS_LABELS[s.value] for s in LCStatus}

LC_REGISTER = Report(
    key=ReportKey.LC,
    screen="RPT-10",
    permissions=_MONEY_READ,
    columns=(
        Column("lc", ColumnType.REF, link_column="lc_id", link_type="letter_of_credit", label="LC"),
        _text("buyer", label="Applicant"),
        _text("bank", label="Issuing bank"),
        _money("amount", sensitivity=_AMOUNTS, summable=True, label="Amount"),
        _money("utilised", sensitivity=_AMOUNTS, summable=True, label="Drawn"),
        _money("balance", sensitivity=_AMOUNTS, summable=True, label="Balance"),
        _base("balance_base", "balance", sensitivity=_AMOUNTS, label="Balance (base)"),
        Column("latest_shipment", ColumnType.DATE, label="Latest shipment"),
        Column("expiry", ColumnType.DATE, label="Expiry"),
        Column("presentation_days", ColumnType.INTEGER, label="Presentation days"),
        _enum("status", _LC_STATUS),
        _text("currency"),
    ),
    filters=(
        Filter("q", FilterType.TEXT, columns=("lc", "buyer", "bank")),
        Filter("status", FilterType.ENUM, options=_LC_STATUS),
        Filter("expiry", FilterType.DATE_RANGE, label="Expiry"),
        Filter("buyer", FilterType.PARTY, column="buyer_id", label="Applicant"),
        Filter("currency", FilterType.CURRENCY),
    ),
    groups=(
        Group("buyer", "buyer_key", "buyer", label="Applicant"),
        Group("bank", "bank", "bank", label="Issuing bank"),
        Group("currency", "currency_group", "currency"),
        Group("status", "status", "status"),
        Group("expiry_month", "expiry_month", "expiry_month", label="Expiry month"),
    ),
    # The contract says "expiry, then lc"; Sort holds one column, so ties fall back to row_id.
    default_sort=Sort("expiry"),
    default_filters={"status": tuple(s for s in _LC_STATUS if s != LCStatus.CANCELLED.value)},
)

# --- end #295

# --- #299 sales report (ADR 0394)

_COMPARE: Final = dict(copy.SALES_REPORT_COMPARE)
_CATEGORIES: Final = {c.value: copy.PRODUCT_CATEGORY_LABELS[c.value] for c in ProductCategory}
SALES_GROUP_TITLES: Final[dict[str, str]] = {
    SalesDimension.PRODUCT: "Product",
    SalesDimension.CATEGORY: "Category",
    SalesDimension.COUNTRY: "Buyer country",
    SalesDimension.BUYER: "Buyer",
    SalesDimension.SALESPERSON: "Salesperson",
    SalesDimension.MONTH: "Month",
    SalesDimension.QUARTER: "Quarter",
}


def _sales_base(key: str, label: str) -> Column:
    return Column(
        key,
        ColumnType.MONEY,
        sensitivity=Sensitivity.AMOUNTS,
        base_currency=True,
        summable=True,
        strict_total=True,
        exact_column=f"{key}_exact",
        label=label,
    )


SALES = Report(
    key=ReportKey.SALES,
    screen="RPT-11",
    permissions=_MONEY_READ,
    columns=(
        Column("dimension", ColumnType.TEXT, label="Name"),
        Column("orders", ColumnType.INTEGER, label="Orders"),
        # The latest confirmation (local date) in the period.
        Column("last_order", ColumnType.DATE, label="Last order"),
        Column(
            "quantity", ColumnType.QUANTITY, unit_column="unit", summable=True, label="Quantity"
        ),
        Column("unit", ColumnType.TEXT, sortable=False, label="Unit"),
        _sales_base("value_base", "Value (base)"),
        _sales_base("previous_base", "Previous period"),
        Column("change", ColumnType.PERCENT, sensitivity=Sensitivity.AMOUNTS, label="Change"),
        Column("share", ColumnType.PERCENT, sensitivity=Sensitivity.AMOUNTS, label="Share"),
    ),
    filters=(
        Filter("q", FilterType.TEXT, columns=("dimension",)),
        # The period of the rows (a parameter: `last_order` falls inside it).
        Filter(
            "period", FilterType.DATE_RANGE, column="last_order", parameter=True, label="Period"
        ),
        Filter("compare", FilterType.ENUM, options=_COMPARE, parameter=True, label="Compare with"),
        Filter("country", FilterType.COUNTRY, parameter=True, label="Buyer country"),
        Filter(
            "category",
            FilterType.ENUM,
            options=_CATEGORIES,
            parameter=True,
            multiple=True,
            label="Product category",
        ),
        Filter("salesperson", FilterType.USER, parameter=True, label="Salesperson"),
        # What one row is: set from `group_by` by the service (`group_as_parameter`).
        Filter(
            "dimension",
            FilterType.ENUM,
            options={str(d): t for d, t in SALES_GROUP_TITLES.items()},
            parameter=True,
            label="Show by",
        ),
    ),
    groups=tuple(
        Group(d.value, "dimension_key", "dimension", label=SALES_GROUP_TITLES[d])
        for d in SalesDimension
    ),
    default_sort=Sort("value_base", descending=True),
    group_as_parameter=True,
)


@dataclass(frozen=True, slots=True)
class SalesWindows:
    """The period the sales report shows and the one it compares with (both inclusive)."""

    start: date
    end: date
    compare: SalesCompare
    previous_start: date | None = None
    previous_end: date | None = None


def quarter_start(on: date) -> date:
    return date(on.year, 3 * ((on.month - 1) // 3) + 1, 1)


def year_earlier(on: date) -> date:
    """The same date a year earlier; 29 February becomes the 28th (as Postgres' `- 1 year`)."""
    try:
        return on.replace(year=on.year - 1)
    except ValueError:
        return date(on.year - 1, 2, 28)


def sales_windows(
    today: date, period: DateRange | None, compare: SalesCompare = SalesCompare.PREVIOUS_PERIOD
) -> SalesWindows:
    """The current window (default: this quarter to date) and the previous one: as many days
    just before (`previous_period`), the same dates a year earlier (`previous_year`), or none.
    A period without an end runs to today (or its start, when that is later); without a start
    it begins on the first day of its end's quarter."""
    end = period.end if period is not None and period.end is not None else None
    start = period.start if period is not None and period.start is not None else None
    if end is None:
        end = max(today, start) if start is not None else today
    if start is None:
        start = quarter_start(end)
    match compare:
        case SalesCompare.PREVIOUS_PERIOD:
            days = (end - start).days + 1
            prev_end = start - timedelta(days=1)
            return SalesWindows(start, end, compare, prev_end - timedelta(days=days - 1), prev_end)
        case SalesCompare.PREVIOUS_YEAR:
            return SalesWindows(start, end, compare, year_earlier(start), year_earlier(end))
        case SalesCompare.NONE:
            return SalesWindows(start, end, compare)


def sales_month_shift(w: SalesWindows) -> int | None:
    """How many whole months to move a previous-window date so that month and quarter rows show
    it beside the matching month of the current window, or None when months can't line up:
    - `previous_year`: 12, unless the windows overlap (a period longer than a year), where one
      line would belong to two months;
    - `previous_period`: the months between the two starts when both fall on the 1st of a month
      (a whole month or quarter against the one before), otherwise None: day-shifted windows
      cut months unevenly (31 August + 92 days is 1 December);
    - `none`: None."""
    if w.previous_start is None or w.previous_end is None:
        return None
    match w.compare:
        case SalesCompare.PREVIOUS_YEAR:
            return 12 if w.previous_end < w.start else None
        case SalesCompare.PREVIOUS_PERIOD:
            if w.start.day != 1 or w.previous_start.day != 1:
                return None
            return (w.start.year - w.previous_start.year) * 12 + (
                w.start.month - w.previous_start.month
            )
        case SalesCompare.NONE:
            return None


# --- end #299

# --- #313 margin and freight reports (ADR 0394)

# The cost columns follow the caller's cost field policy, margins the margin policy (ADR 0145);
# revenue is an amount (`finance:read`). The figures come from the shipment-costs and margin
# services, so the reports agree with `GET /shipments/{id}/costs` and `/margin`.


def _cost_base(key: str, label: str, *, summable: bool = True) -> Column:
    return Column(
        key,
        ColumnType.MONEY,
        sensitivity=Sensitivity.COSTS,
        field_class=FieldClass.COST,
        base_currency=True,
        summable=summable,
        label=label,
    )


def _percent(key: str, label: str, field_class: FieldClass) -> Column:
    return Column(
        key, ColumnType.PERCENT, sensitivity=Sensitivity.COSTS, field_class=field_class, label=label
    )


_COSTS: Final = Sensitivity.COSTS

MARGIN = Report(
    key=ReportKey.MARGIN,
    screen="RPT-12",
    permissions=_MONEY_READ,
    columns=(
        Column(
            "shipment",
            ColumnType.REF,
            link_column="shipment_id",
            link_type="shipment",
            label="Shipment",
        ),
        Column("buyer", ColumnType.TEXT, label="Buyer"),
        Column(
            "revenue_base",
            ColumnType.MONEY,
            sensitivity=Sensitivity.AMOUNTS,
            base_currency=True,
            summable=True,
            label="Revenue (base)",
        ),
        _cost_base("costed_cost_base", "Costed cost (base)"),
        _percent("costed_margin", "Costed margin %", FieldClass.MARGIN),
        _cost_base("actual_cost_base", "Actual cost (base)"),
        Column(
            "actual_margin",
            ColumnType.PERCENT,
            sensitivity=_COSTS,
            field_class=FieldClass.MARGIN,
            label="Actual margin %",
        ),
        _cost_base("variance_base", "Variance (base)"),
        Column(
            "variance_driver",
            ColumnType.ENUM,
            options=VARIANCE_DRIVER_LABELS,
            sensitivity=_COSTS,
            field_class=FieldClass.COST,
            label="Main driver",
        ),
        Column("etd", ColumnType.DATE, label="ETD"),
    ),
    filters=(
        Filter("q", FilterType.TEXT, columns=("shipment", "buyer")),
        Filter("etd", FilterType.DATE_RANGE, label="ETD"),
        # One buyer: a party filter takes one id (the engine's party filters do).
        Filter("buyer", FilterType.PARTY, column="buyer_id", label="Buyer"),
        Filter(
            "below_costed",
            FilterType.FLAG,
            column="below_costed",
            sensitivity=_COSTS,
            field_class=FieldClass.MARGIN,
            label="Below costed margin",
        ),
    ),
    groups=(
        Group("buyer", "buyer_id", "buyer", label="Buyer"),
        Group("etd_month", "etd_month", "etd_month", label="ETD month"),
        Group(
            "variance_driver",
            "variance_driver",
            "variance_driver",
            sensitivity=_COSTS,
            field_class=FieldClass.COST,
            label="Main driver",
        ),
    ),
    default_sort=Sort("etd", descending=True),
)

FREIGHT = Report(
    key=ReportKey.FREIGHT,
    screen="RPT-13",
    permissions=_MONEY_READ,
    columns=(
        Column(
            "shipment",
            ColumnType.REF,
            link_column="shipment_id",
            link_type="shipment",
            label="Shipment",
        ),
        Column("lane", ColumnType.TEXT, label="Lane"),
        Column("carrier", ColumnType.TEXT, label="Carrier"),
        Column("forwarder", ColumnType.TEXT, label="Forwarder"),
        Column("teu", ColumnType.INTEGER, summable=True, label="TEU"),
        _cost_base("freight_base", "Freight (base)"),
        _cost_base("local_base", "Local charges (base)"),
        _cost_base("per_teu_base", "Cost per TEU (base)", summable=False),
        Column("transit_days", ColumnType.INTEGER, label="Transit days"),
        Column("on_time", ColumnType.BOOLEAN, label="On time"),
        Column("etd", ColumnType.DATE, label="ETD"),
    ),
    filters=(
        Filter("q", FilterType.TEXT, columns=("shipment", "lane", "carrier", "forwarder")),
        Filter("etd", FilterType.DATE_RANGE, label="ETD"),
        Filter("carrier", FilterType.TEXT, columns=("carrier",), label="Carrier"),
        Filter("forwarder", FilterType.TEXT, columns=("forwarder",), label="Forwarder"),
        Filter(
            "mode",
            FilterType.ENUM,
            column="freight_mode",
            options=FREIGHT_MODE_LABELS,
            label="Mode",
        ),
    ),
    groups=(
        Group("lane", "lane", "lane", label="Lane"),
        Group("carrier", "carrier_id", "carrier", label="Carrier"),
        Group("forwarder", "forwarder_id", "forwarder", label="Forwarder"),
        Group("etd_month", "etd_month", "etd_month", label="ETD month"),
    ),
    default_sort=Sort("etd", descending=True),
)

# --- end #313

# --- #314 licences report (ADR 0394)

_LICENCE_STATUS: Final = dict(copy.LICENCE_STATUS_LABELS)


def _licence_programmes() -> dict[str, str]:
    """Every pack's duty-relief programmes: the catalogue's own `type` options. `resolve`
    narrows them to the workspace's pack (hard rule 9: the core names none of them)."""
    from app.packs.base import ProgrammeKind
    from app.packs.registry import list_packs

    return {
        p.code: p.name
        for pack in list_packs()
        for p in pack.incentive_programs
        if p.kind is ProgrammeKind.RELIEF
    }


_LICENCE_TYPES: Final = _licence_programmes()


def _eo_base(key: str, label: str) -> Column:
    """An obligation figure in the base currency (licences are kept in their own currency;
    converted at the report rate, totals blank while a rate is missing)."""
    return Column(
        key,
        ColumnType.MONEY,
        sensitivity=Sensitivity.AMOUNTS,
        base_currency=True,
        summable=True,
        strict_total=True,
        exact_column=f"{key}_exact",
        label=label,
    )


LICENCES = Report(
    key=ReportKey.LICENCES,
    screen="RPT-14",
    permissions=_MONEY_READ,
    requires_licences=True,
    columns=(
        Column(
            "licence",
            ColumnType.REF,
            link_column="licence_id",
            link_type="licence",
            label="Licence",
        ),
        _enum("type", _LICENCE_TYPES, label="Type"),
        Column("issued", ColumnType.DATE, label="Issued"),
        _eo_base("eo_required_base", "Obligation required (base)"),
        _eo_base("eo_fulfilled_base", "Obligation fulfilled (base)"),
        _eo_base("eo_balance_base", "Obligation left (base)"),
        Column("fulfilled", ColumnType.PERCENT, label="Fulfilled"),
        Column("eo_deadline", ColumnType.DATE, label="Obligation deadline"),
        _enum("status", _LICENCE_STATUS, label="Status"),
    ),
    filters=(
        Filter("q", FilterType.TEXT, columns=("licence",)),
        Filter("type", FilterType.ENUM, options=_LICENCE_TYPES, label="Type"),
        Filter("status", FilterType.ENUM, options=_LICENCE_STATUS, label="Status"),
        Filter("eo_deadline", FilterType.DATE_RANGE, label="Obligation deadline"),
    ),
    groups=(
        Group("type", "type", "type", label="Type"),
        Group("status", "status", "status", label="Status"),
    ),
    default_sort=Sort("eo_deadline"),
)

# --- end #314


CATALOGUE: Final[dict[ReportKey, Report]] = {
    r.key: r
    for r in (
        ORDER_BOOK,
        SHIPMENT_REGISTER,
        PENDING_DOCUMENTS,
        RECEIVABLES_AGEING,
        REALISATION_PENDING,
        INCENTIVES_PENDING,
        EXPORT_REGISTER,
        # --- #295 lc report
        LC_REGISTER,
        # --- end #295
        # --- #299 sales report
        SALES,
        # --- end #299
        # --- #313 margin and freight reports
        MARGIN,
        FREIGHT,
        # --- end #313
        # --- #314 licences report
        LICENCES,
        # --- end #314
    )
}


def may_open(report: Report, permissions: frozenset[Permission] | set[Permission]) -> bool:
    return bool(report.permissions & set(permissions))


# ---------------------------------------------------------------- request parsing


@dataclass(frozen=True, slots=True)
class DateRange:
    start: date | None
    end: date | None


type FilterValue = uuid.UUID | str | bool | tuple[str, ...] | DateRange


@dataclass(frozen=True, slots=True)
class ReportRequest:
    """`filters`, `group_by` and `sort` checked against what the caller sees of the report."""

    report: Report
    filters: Mapping[str, FilterValue]
    group: Group | None
    sort: Sort

    def parameter(self, key: str) -> FilterValue | None:
        return self.filters.get(key)

    def filters_json(self) -> dict[str, object]:
        """The filters as stored on an export or a saved view (canonical JSON)."""
        out: dict[str, object] = {}
        for key, value in sorted(self.filters.items()):
            match value:
                case DateRange():
                    out[key] = {
                        k: v.isoformat()
                        for k, v in (("from", value.start), ("to", value.end))
                        if v is not None
                    }
                case tuple():
                    out[key] = list(value)
                case uuid.UUID():
                    out[key] = str(value)
                case _:
                    out[key] = value
        return out


_CODE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\- ]{0,63}$")
_MAX_OPTIONS: Final = 50


def _invalid(key: str, message: str, code: str = "invalid_filter") -> ValidationFailedError:
    return ValidationFailedError(message, details={"field": "filters", "code": code, "filter": key})


def _one(spec: Filter, raw: object) -> FilterValue:
    key = spec.key
    match spec.type:
        case FilterType.PARTY | FilterType.PRODUCT | FilterType.SHIPMENT | FilterType.USER:
            try:
                return uuid.UUID(str(raw))
            except ValueError:
                raise _invalid(key, copy.REPORTS["filter_id"].format(filter=spec.title)) from None
        case FilterType.CURRENCY | FilterType.COUNTRY:
            size = 3 if spec.type is FilterType.CURRENCY else 2
            text = str(raw).strip().upper() if isinstance(raw, str) else ""
            if len(text) != size or not text.isalpha() or not text.isascii():
                raise _invalid(key, copy.REPORTS["filter_code"].format(filter=spec.title))
            return text
        case FilterType.PORT:
            text = str(raw).strip().upper() if isinstance(raw, str) else ""
            if not _CODE.match(text) or len(text) > 16:
                raise _invalid(key, copy.REPORTS["filter_code"].format(filter=spec.title))
            return text
        case FilterType.ENUM:
            values = raw if isinstance(raw, list) else [raw]
            options = spec.options or {}
            # A parameter (the FX rate source) takes one value, unless it says `multiple`.
            most = 1 if spec.parameter and not spec.multiple else _MAX_OPTIONS
            if not values or len(values) > most:
                raise _invalid(key, copy.REPORTS["filter_option"].format(filter=spec.title))
            for v in values:
                if not isinstance(v, str) or v not in options:
                    raise _invalid(key, copy.REPORTS["filter_option"].format(filter=spec.title))
            return tuple(dict.fromkeys(str(v) for v in values))
        case FilterType.FLAG:
            if not isinstance(raw, bool):
                raise _invalid(key, copy.REPORTS["filter_flag"].format(filter=spec.title))
            return raw
        case FilterType.TEXT:
            if not isinstance(raw, str) or len(raw.strip()) > 200:
                raise _invalid(key, copy.REPORTS["filter_text"].format(filter=spec.title))
            return raw.strip()
        case FilterType.DATE_RANGE:
            if not isinstance(raw, dict) or not raw or set(raw) - {"from", "to"}:
                raise _invalid(key, copy.REPORTS["filter_dates"].format(filter=spec.title))
            try:
                start = date.fromisoformat(raw["from"]) if raw.get("from") else None
                end = date.fromisoformat(raw["to"]) if raw.get("to") else None
            except (TypeError, ValueError):
                raise _invalid(
                    key, copy.REPORTS["filter_dates"].format(filter=spec.title)
                ) from None
            if start and end and end < start:
                raise _invalid(key, copy.REPORTS["filter_dates"].format(filter=spec.title))
            return DateRange(start, end)


def parse_filters(report: Report, raw: Mapping[str, object]) -> dict[str, FilterValue]:
    """Typed filters. Unknown keys (including filters the caller may not use) are a 422; empty
    values (`null`, `""`, `[]`, `false` on a flag) mean "no filter" and are dropped."""
    unknown = sorted(k for k in raw if report.filter(k) is None)
    if unknown:
        raise ValidationFailedError(
            copy.REPORTS["unknown_filter"].format(filters=", ".join(unknown)),
            details={"field": "filters", "code": "unknown_filter", "unknown": unknown},
        )
    out: dict[str, FilterValue] = {}
    for key, value in raw.items():
        spec = report.filter(key)
        assert spec is not None
        if value is None or value == "" or value == [] or value == {}:
            continue
        parsed = _one(spec, value)
        if parsed is False or parsed == "":
            continue
        out[key] = parsed
    return out


def decode_filters(raw: str | None) -> dict[str, object]:
    """The `filters` query parameter: a JSON object."""
    if raw is None or not raw.strip():
        return {}
    if len(raw.encode()) > REPORT_FILTERS_MAX_BYTES:
        raise ValidationFailedError(
            copy.REPORTS["filters_too_large"], details={"field": "filters", "code": "too_large"}
        )
    try:
        value = json.loads(raw)
    except ValueError:
        raise ValidationFailedError(
            copy.REPORTS["filters_json"], details={"field": "filters", "code": "not_json"}
        ) from None
    if not isinstance(value, dict):
        raise ValidationFailedError(
            copy.REPORTS["filters_json"], details={"field": "filters", "code": "not_json"}
        )
    return value


def parse_group(report: Report, raw: str | None) -> Group | None:
    if raw is None or raw == "":
        return None
    group = report.group(raw)
    if group is None:
        raise ValidationFailedError(
            copy.REPORTS["unknown_group"].format(group=raw),
            details={
                "field": "group_by",
                "code": "unknown_group",
                "allowed": [g.key for g in report.groups],
            },
        )
    return group


def parse_sort(report: Report, raw: str | None) -> Sort:
    if raw is None or raw == "":
        default = report.default_sort
        # The default sort column may be hidden from this caller: fall back to the first column.
        if report.column(default.column) is not None:
            return default
        return Sort(report.columns[0].key)
    descending = raw.startswith("-")
    key = raw[1:] if descending else raw
    column = report.column(key)
    if column is None or not column.sortable:
        raise ValidationFailedError(
            copy.REPORTS["unknown_sort"].format(sort=raw),
            details={
                "field": "sort",
                "code": "unknown_sort",
                "allowed": [c.key for c in report.columns if c.sortable],
            },
        )
    return Sort(key, descending)


def parse_request(
    report: Report, filters: Mapping[str, object], group_by: str | None, sort: str | None
) -> ReportRequest:
    """`report` must already be resolved for the pack and narrowed to what the caller sees."""
    parsed = parse_filters(report, filters)
    # --- #295 lc report: a report's default filters fill what the request leaves out
    for key, default in report.default_filters.items():
        if key not in parsed and report.filter(key) is not None:
            parsed[key] = default
    # --- end #295
    return ReportRequest(
        report=report,
        filters=parsed,
        group=parse_group(report, group_by),
        sort=parse_sort(report, sort),
    )


def page_of(key: ReportKey) -> str:
    return f"{REPORT_PAGE_PREFIX}{key.value}"


def report_of_page(page: str) -> ReportKey | None:
    if not page.startswith(REPORT_PAGE_PREFIX):
        return None
    try:
        return ReportKey(page.removeprefix(REPORT_PAGE_PREFIX))
    except ValueError:
        return None

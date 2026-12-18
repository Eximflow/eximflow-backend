"""Running a report (ADR 0109): filters, keyset pages, group subtotals and totals, in SQL.

A report's source (`sources.py`) becomes the subquery `r`; the request's filters apply to its
columns. Pages are keyset-paginated over (group key, sort column, row id) with NULLs last in both
directions, so a cursor never skips or repeats a row; the cursor carries a fingerprint of the
query so a link from another sort, grouping or filter is refused (400). Totals and the subtotals
of the groups on the page come from one aggregate query per unit dimension (each money column's
currency column, each quantity's unit column, or none) with `GROUPING SETS`: sums stay exact
`NUMERIC` and are never added across currencies or units. The number of statements per request
is fixed, whatever the number of rows.

Money a source rounds per row (a prorated balance, a base-currency conversion) carries its
unrounded value in a helper column; totals add those and round once, half up, to the currency's
minor unit — the rule of `payments.money.round_money` — so a report total equals the figure the
module's own engine shows (the ageing report) to the minor unit, whatever the number of rows.

Only the columns the caller may see are selected (plus link ids and helper keys): a hidden cost
column never leaves the database.

A member limited to some legal entities (ADR 0130 §3) reads with those entities in the context
(`_scoped`, from the session `tenant_session` opened for them): the source puts an explicit
`entity_id IN (...)` on every entity-scoped table it reads, so rows, pages, totals and exports
come from those entities only. An unrestricted reader's SQL is unchanged.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Date,
    Numeric,
    Select,
    and_,
    case,
    false,
    func,
    or_,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.exceptions import BadRequestError
from app.core.pagination import CursorValue, clamp_limit, decode_cursor, encode_cursor
from app.core.report_constants import ColumnType, FilterType
from app.core.reports import Column, DateRange, ReportRequest
from app.db.entities import entity_scope
from app.models.payments import FxRateRecord
from app.repositories.reports.context import ReportSqlContext, round_minor
from app.repositories.reports.sources import SOURCES

_BAD_CURSOR = "This page link is no longer valid. Reload the report."


@dataclass(frozen=True, slots=True)
class Amount:
    """A sum in one currency or unit (`dim` None for plain numbers). `value` is None when a
    strict column (a base amount) lacks a value on some row: never a partial total."""

    dim: str | None
    value: Decimal | None


@dataclass(slots=True)
class Aggregate:
    count: int = 0
    sums: dict[str, builtins.list[Amount]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GroupAggregate:
    key: object
    label: object
    aggregate: Aggregate


@dataclass(frozen=True, slots=True)
class ReportTotals:
    total: Aggregate
    groups: builtins.list[GroupAggregate]


@dataclass(frozen=True, slots=True)
class ReportPage:
    rows: builtins.list[dict[str, Any]]
    next_cursor: str | None


def _escape_like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@dataclass(frozen=True)
class _Plan:
    request: ReportRequest
    ctx: ReportSqlContext

    @property
    def report_columns(self) -> tuple[Column, ...]:
        return self.request.report.columns

    def selected(self) -> builtins.list[str]:
        """Visible columns, the ids their links need, the dims of money and quantity columns,
        the group key and label."""
        keys: dict[str, None] = {"row_id": None}
        for c in self.report_columns:
            keys[c.key] = None
            for extra in (c.link_column, c.currency_column, c.unit_column):
                if extra:
                    keys[extra] = None
        group = self.request.group
        if group is not None:
            keys[group.column] = None
            keys[group.label_column] = None
        return list(keys)

    def rank_customer_balance(self) -> bool:
        r = self.request
        return (
            r.report.key.value == "order-book"
            and r.group is not None
            and r.group.key == "customer"
            and r.sort.column in {"balance_value", "balance_value_base"}
        )

    def fingerprint(self) -> str:
        r = self.request
        payload = json.dumps(
            [r.report.key.value, r.group.key if r.group else None, str(r.sort), r.filters_json()],
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(payload.encode()).hexdigest()[:16]


class ReportRepository:
    """Report reads (no writes); the session is the request's tenant transaction (RLS)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # ---------------------------------------------------------------- statements

    def _scoped(self, ctx: ReportSqlContext) -> ReportSqlContext:
        """`ctx` with the reader's legal entities (ADR 0130 §3): the session's scope, narrowed
        by one the caller already set; `ctx` itself for an unrestricted reader."""
        scope = entity_scope(self.db.sync_session)
        if scope is None:
            return ctx
        if ctx.entity_scope is not None:
            scope = scope & ctx.entity_scope
        return replace(ctx, entity_scope=scope)

    @staticmethod
    def _source(plan: _Plan) -> Any:
        return SOURCES[plan.request.report.key](plan.ctx).subquery("r")

    @staticmethod
    def _where(plan: _Plan, r: Any) -> builtins.list[ColumnElement[bool]]:
        conds: list[ColumnElement[bool]] = []
        report = plan.request.report
        for key, value in plan.request.filters.items():
            spec = report.filter(key)
            if spec is None or spec.parameter:
                continue
            if spec.type is FilterType.TEXT:
                assert isinstance(value, str)
                pattern = _escape_like(value)
                conds.append(or_(*(r.c[c].ilike(pattern, escape="\\") for c in spec.columns)))
                continue
            col: Any = r.c[spec.target]
            match spec.type:
                case FilterType.FLAG:
                    if value is True:
                        conds.append(col.is_(True))
                case FilterType.ENUM:
                    assert isinstance(value, tuple)
                    conds.append(col.in_(value))
                case FilterType.DATE_RANGE:
                    assert isinstance(value, DateRange)
                    column = report.column(spec.target)
                    target: Any = col
                    if column is not None and column.type is ColumnType.DATETIME:
                        target = func.timezone(plan.ctx.time_zone, col).cast(Date)
                    if value.start is not None:
                        conds.append(target >= value.start)
                    if value.end is not None:
                        conds.append(target <= value.end)
                case _:
                    conds.append(col == value)
        return conds

    @staticmethod
    def _order(plan: _Plan, r: Any) -> builtins.list[tuple[ColumnElement[Any], bool]]:
        keys: list[tuple[ColumnElement[Any], bool]] = []
        if plan.request.group is not None:
            keys.append((r.c[plan.request.group.column], False))
        keys.append((r.c[plan.request.sort.column], plan.request.sort.descending))
        keys.append((r.c.row_id, False))
        return keys

    @staticmethod
    def _after(
        keys: Sequence[tuple[ColumnElement[Any], bool]], last: Sequence[CursorValue]
    ) -> ColumnElement[bool]:
        """Rows after `last` in ORDER BY keys with NULLs last, ascending or descending."""
        branches: list[ColumnElement[bool]] = []
        for i, (expr, desc) in enumerate(keys):
            value = last[i]
            ties = [
                (e.is_(None) if v is None else e == v)
                for (e, _), v in zip(keys[:i], last[:i], strict=True)
            ]
            if value is None:
                continue  # nothing sorts after NULL on this key
            step = or_(expr < value if desc else expr > value, expr.is_(None))
            branches.append(and_(*ties, step))
        return or_(*branches) if branches else false()

    @staticmethod
    def _check_types(
        keys: Sequence[tuple[ColumnElement[Any], bool]], values: Sequence[Any]
    ) -> None:
        for (expr, _), value in zip(keys, values, strict=True):
            if value is None:
                continue
            try:
                expected = expr.type.python_type
            except NotImplementedError:
                continue
            if expected is Decimal and isinstance(value, int) and not isinstance(value, bool):
                continue
            if expected is date and isinstance(value, datetime):
                raise BadRequestError(_BAD_CURSOR)
            if not isinstance(value, expected):
                raise BadRequestError(_BAD_CURSOR)

    # ---------------------------------------------------------------- reads

    async def page(
        self,
        request: ReportRequest,
        ctx: ReportSqlContext,
        *,
        cursor: str | None,
        limit: int | None,
        max_limit: int | None = None,
    ) -> ReportPage:
        plan = _Plan(request, self._scoped(ctx))
        size = (
            clamp_limit(limit) if max_limit is None else max(1, min(limit or max_limit, max_limit))
        )
        r = self._source(plan)
        where = self._where(plan, r)
        selected = plan.selected()
        # Rank customers in one currency, retaining the requested row sort within each
        # customer. Filter before the window and apply the cursor only after it.
        if plan.rank_customer_balance():
            exact = r.c.balance_value_base_exact
            customer = r.c.customer_id
            complete = func.count(exact).over(partition_by=customer) == func.count().over(
                partition_by=customer
            )
            amount = func.sum(exact).over(partition_by=customer)
            subtotal = case((complete, func.round(amount, ctx.base_digits))).cast(Numeric)
            r = select(r, subtotal.label("_subtotal")).where(*where).subquery()
            selected.append("_subtotal")
            where = []
        keys = self._order(plan, r)
        if plan.rank_customer_balance():
            keys.insert(0, (r.c._subtotal, request.sort.descending))
        stmt: Select[Any] = select(*(r.c[k] for k in selected)).where(*where)
        fingerprint = plan.fingerprint()
        if cursor is not None:
            decoded = decode_cursor(cursor, arity=len(keys) + 1)
            if decoded[0] != fingerprint:
                raise BadRequestError(_BAD_CURSOR)
            last = decoded[1:]
            self._check_types(keys, last)
            if not isinstance(last[-1], uuid.UUID):
                raise BadRequestError(_BAD_CURSOR)
            stmt = stmt.where(self._after(keys, last))
        order = [e.desc().nulls_last() if d else e.asc().nulls_last() for e, d in keys]
        result = await self.db.execute(stmt.order_by(*order).limit(size + 1))
        rows = [dict(m) for m in result.mappings().all()]
        ranks = [row.pop("_subtotal", None) for row in rows]
        if len(rows) <= size:
            return ReportPage(rows, None)
        rows = rows[:size]
        last_row = rows[-1]
        values: list[CursorValue] = [fingerprint]
        if plan.rank_customer_balance():
            values.append(ranks[size - 1])
        if request.group is not None:
            values.append(last_row[request.group.column])
        values.append(last_row[request.sort.column])
        values.append(last_row["row_id"])
        return ReportPage(rows, encode_cursor(tuple(values)))

    async def stream(
        self, request: ReportRequest, ctx: ReportSqlContext, *, batch: int, max_rows: int
    ) -> AsyncIterator[builtins.list[dict[str, Any]]]:
        """Every row in report order, page by page (an export walks the report)."""
        cursor: str | None = None
        seen = 0
        while seen < max_rows:
            page = await self.page(
                request, ctx, cursor=cursor, limit=min(batch, max_rows - seen), max_limit=batch
            )
            if page.rows:
                yield page.rows
            seen += len(page.rows)
            if page.next_cursor is None:
                return
            cursor = page.next_cursor

    async def totals(
        self,
        request: ReportRequest,
        ctx: ReportSqlContext,
        *,
        groups: Sequence[object] | None = None,
    ) -> ReportTotals:
        """Totals over every row the filters keep, and the subtotals of `groups` (the group keys
        on the current page; None = every group, as an export needs)."""
        plan = _Plan(request, self._scoped(ctx))
        r = self._source(plan)
        where = self._where(plan, r)
        summed = [c for c in request.report.columns if c.summable]
        dims: dict[str | None, list[Column]] = {}
        for c in summed:
            dims.setdefault(c.currency_column or c.unit_column, []).append(c)
        if not dims:
            dims[None] = []
        group = request.group
        total = Aggregate()
        by_group: dict[object, GroupAggregate] = {}
        first = True
        for dim, cols in dims.items():
            dim_col = r.c[dim] if dim else None
            sel: list[ColumnElement[Any]] = []
            if group is not None:
                g, label = r.c[group.column], r.c[group.label_column]
                sel += [
                    func.grouping(g).label("_total"),
                    g.label("_g"),
                    func.min(label).label("_l"),
                ]
            if dim_col is not None:
                sel.append(dim_col.label("_dim"))
            sel.append(func.count().label("_n"))
            for c in cols:
                # Rounded per row in the source: add the unrounded values, round once below.
                summed = r.c[c.exact_column or c.key]
                sel.append(func.sum(summed).label(f"s_{c.key}"))
                sel.append((func.count() - func.count(summed)).label(f"m_{c.key}"))
            stmt = select(*sel).select_from(r).where(*where)
            if group is not None:
                g = r.c[group.column]
                inner = (g, dim_col) if dim_col is not None else (g,)
                outer = (dim_col,) if dim_col is not None else ()
                stmt = stmt.group_by(func.grouping_sets(tuple_(*inner), tuple_(*outer)))
                if groups is not None:
                    wanted = [v for v in groups if v is not None]
                    keep: list[ColumnElement[bool]] = [func.grouping(g) == 1]
                    if wanted:
                        keep.append(g.in_(wanted))
                    if any(v is None for v in groups):
                        keep.append(g.is_(None))
                    stmt = stmt.having(or_(*keep))
            elif dim_col is not None:
                stmt = stmt.group_by(dim_col)
            for row in (await self.db.execute(stmt)).mappings().all():
                is_total = group is None or row["_total"] == 1
                if is_total:
                    target = total
                else:
                    key = row["_g"]
                    if key not in by_group:
                        by_group[key] = GroupAggregate(key, row["_l"], Aggregate())
                    target = by_group[key].aggregate
                if first:
                    target.count += int(row["_n"])
                for c in cols:
                    value = row[f"s_{c.key}"]
                    missing = int(row[f"m_{c.key}"])
                    if value is None and missing == int(row["_n"]) and not c.strict_total:
                        continue  # nothing to add in this currency
                    amount: Decimal | None = Decimal(value) if value is not None else Decimal(0)
                    if c.strict_total and missing > 0:
                        amount = None
                    dim_value = (
                        row["_dim"]
                        if dim_col is not None
                        else (ctx.base_currency if c.base_currency else None)
                    )
                    if amount is not None and c.exact_column is not None:
                        amount = round_minor(amount, dim_value)
                    target.sums.setdefault(c.key, []).append(Amount(dim_value, amount))
            first = False
        for agg in (total, *(g.aggregate for g in by_group.values())):
            for amounts in agg.sums.values():
                amounts.sort(key=lambda a: (a.dim is None, a.dim or ""))
        ordered = sorted(by_group.values(), key=lambda g: (g.key is None, str(g.key)))
        if plan.rank_customer_balance():

            def rank(g: GroupAggregate) -> tuple[bool, Decimal]:
                amounts = g.aggregate.sums.get("balance_value_base", [])
                value = amounts[0].value if amounts else None
                if value is None:
                    return True, Decimal(0)
                return False, -value if request.sort.descending else value

            ordered.sort(key=rank)
        return ReportTotals(total, ordered)

    async def rates_with(
        self, currency: str, *, on: date, max_age_days: int
    ) -> builtins.list[FxRateRecord]:
        """Live rates between `currency` and any other, recorded in the window before `on`."""
        stmt = select(FxRateRecord).where(
            or_(FxRateRecord.base == currency, FxRateRecord.quote == currency),
            FxRateRecord.rate_date <= on,
            FxRateRecord.rate_date >= on - timedelta(days=max_age_days),
            FxRateRecord.archived_at.is_(None),
        )
        return list((await self.db.execute(stmt)).scalars())

    async def count(self, request: ReportRequest, ctx: ReportSqlContext) -> int:
        plan = _Plan(request, self._scoped(ctx))
        r = self._source(plan)
        stmt = select(func.count()).select_from(r).where(*self._where(plan, r))
        return int((await self.db.execute(stmt)).scalar_one())

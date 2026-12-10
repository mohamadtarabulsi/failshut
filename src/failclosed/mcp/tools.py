"""The built-in tools, and the :class:`ToolSpec` shape for adding your own.

Each tool needs one scope; none takes a tenant argument (the tenant comes from the
verified token, see :func:`failclosed.mcp.tenancy.current_tenant`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Protocol

import structlog
from mcp import types
from pydantic import BaseModel

from failclosed.mcp.market import MarketData, UnknownSymbolError
from failclosed.mcp.params import CheckMaxLossParams, GetQuoteParams, ListPositionsParams
from failclosed.mcp.repository import RowSecurityOffError, TenantBook, UnknownTenantError
from failclosed.mcp.tenancy import current_tenant
from failclosed.rails.bounded_loss import AccountSnapshot, Holding, OrderLeg, Side, check_order

CENT = Decimal("0.01")
READ_ONLY = types.ToolAnnotations(read_only_hint=True, open_world_hint=False)

logger = structlog.get_logger(__name__)


def money_text(amount: Decimal) -> str:
    """Show an amount as a plain decimal string (never ``5E+4``).

    Args:
        amount: The amount.

    Returns:
        Fixed-point text.
    """
    return format(amount, "f")


class TenantBookSource(Protocol):
    """Where a tenant's cash and positions come from.

    :class:`~failclosed.mcp.repository.TenantRepository` reads them from Postgres under
    row-level security. A replacement (a broker API, another database) takes over
    responsibility for returning only the named tenant's book.
    """

    async def book(self, tenant: str) -> TenantBook:
        """Return ``tenant``'s book.

        Raises:
            UnknownTenantError: The tenant has no account.
        """
        ...


class ToolRefusalError(Exception):
    """A tool declined to answer. ``reason`` is a short machine-readable code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        """Create the refusal.

        Args:
            reason: Machine-readable code.
            detail: Human-readable explanation.
        """
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason


@dataclass(frozen=True)
class ToolDeps:
    """What the tools read."""

    market: MarketData
    tenants: TenantBookSource
    max_loss_limit_usd: Decimal


@dataclass(frozen=True)
class ToolOutput:
    """A tool's structured result and a short note for the audit record.

    ``payload`` holds JSON values: strings, numbers, booleans, ``None``, lists and dicts.
    A finite ``Decimal`` is sent as plain decimal text (:func:`money_text`); anything else,
    such as a datetime or a NaN, fails the call as ``internal_error``.
    """

    payload: dict[str, object]
    note: str


Handler = Callable[[BaseModel, ToolDeps], Awaitable[ToolOutput]]


@dataclass(frozen=True)
class ToolSpec:
    """One tool: its schema, the scope it needs, its handler and how it is described.

    ``params`` should forbid extra fields (``model_config = ConfigDict(extra="forbid")``)
    and take no tenant: the handler reads :func:`~failclosed.mcp.tenancy.current_tenant`.
    ``annotations`` default to read-only; a tool that changes anything must say so.
    """

    name: str
    description: str
    scope: str
    params: type[BaseModel]
    handler: Handler
    annotations: types.ToolAnnotations = field(default_factory=READ_ONLY.model_copy)

    def as_tool(self) -> types.Tool:
        """Describe the tool for ``tools/list``.

        Returns:
            The MCP tool definition.
        """
        return types.Tool(
            name=self.name,
            description=self.description,
            input_schema=self.params.model_json_schema(),
            annotations=self.annotations,
        )


def _mark(market: MarketData, symbol: str) -> Decimal:
    try:
        return market.quote(symbol).mid.quantize(CENT)
    except UnknownSymbolError as exc:
        raise ToolRefusalError("no_mark", f"no current mark for held {symbol!r}") from exc


async def _book(deps: ToolDeps) -> tuple[str, Decimal, tuple[tuple[str, int], ...]]:
    tenant = current_tenant()
    try:
        book = await deps.tenants.book(tenant)
    except UnknownTenantError as exc:
        raise ToolRefusalError("unknown_tenant", "no account for this tenant") from exc
    except RowSecurityOffError as exc:
        logger.critical("mcp.row_security_off", error=str(exc))
        raise ToolRefusalError("storage_unavailable", "tenant data could not be read") from exc
    return tenant, book.cash_usd, book.positions


async def get_quote(args: BaseModel, deps: ToolDeps) -> ToolOutput:
    """Quote a served ticker or option.

    Args:
        args: Validated :class:`GetQuoteParams`.
        deps: Tool dependencies.

    Returns:
        Bid, ask, last and as-of time; prices as decimal strings.
    """
    if not isinstance(args, GetQuoteParams):
        raise TypeError("GetQuoteParams expected")
    quote = deps.market.quote(args.symbol)
    payload: dict[str, object] = {
        "symbol": quote.symbol,
        "bid": money_text(quote.bid),
        "ask": money_text(quote.ask),
        "last": money_text(quote.last),
        "asof": quote.asof.isoformat(),
    }
    return ToolOutput(payload, note=quote.symbol)


async def list_positions(args: BaseModel, deps: ToolDeps) -> ToolOutput:
    """List the caller's own positions (tenant from the token, read under RLS).

    Args:
        args: Validated :class:`ListPositionsParams`.
        deps: Tool dependencies.

    Returns:
        Cash and positions with current marks.
    """
    if not isinstance(args, ListPositionsParams):
        raise TypeError("ListPositionsParams expected")
    tenant, cash, positions = await _book(deps)
    rows = [{"symbol": s, "quantity": q, "mark": money_text(_mark(deps.market, s))} for s, q in positions]
    return ToolOutput(
        {"tenant": tenant, "cash_usd": money_text(cash.quantize(CENT)), "positions": rows},
        note=f"{len(rows)} positions",
    )


def _cents_up(amount: Decimal) -> str:
    """Show a loss in whole cents, rounded up: a displayed loss is never smaller than the real one."""
    return str(amount.quantize(CENT, rounding=ROUND_CEILING))


async def check_max_loss(args: BaseModel, deps: ToolDeps) -> ToolOutput:
    """Judge an order against the caller's current position.

    Args:
        args: Validated :class:`CheckMaxLossParams`.
        deps: Tool dependencies.

    Returns:
        The verdict, with the worst-case loss (``"unbounded"`` when there is none).
    """
    if not isinstance(args, CheckMaxLossParams):
        raise TypeError("CheckMaxLossParams expected")
    _, cash, positions = await _book(deps)
    holdings = tuple(Holding(s, q, _mark(deps.market, s)) for s, q in positions)
    legs = [OrderLeg(leg.symbol, Side(leg.side), leg.quantity, Decimal(leg.limit_price)) for leg in args.legs]
    verdict = check_order(
        legs,
        AccountSnapshot(cash, holdings),
        max_loss_limit_usd=deps.max_loss_limit_usd,
        label=args.label.value if args.label else None,
    )
    payload: dict[str, object] = {
        "allowed": verdict.allowed,
        "structure": verdict.structure.value if verdict.structure else None,
        "refusal": verdict.refusal.value if verdict.refusal else None,
        "max_loss_usd": "unbounded" if verdict.max_loss_usd is None else _cents_up(verdict.max_loss_usd),
        "max_loss_limit_usd": str(deps.max_loss_limit_usd.quantize(CENT, rounding=ROUND_FLOOR)),
        "detail": verdict.detail,
        "label_matches": verdict.label_matches,
    }
    outcome = verdict.structure.value if verdict.structure else f"refused:{verdict.refusal}"
    return ToolOutput(payload, note=outcome)


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_quote",
        description="Quote a served ticker or OSI option symbol.",
        scope="quotes:read",
        params=GetQuoteParams,
        handler=get_quote,
    ),
    ToolSpec(
        name="list_positions",
        description="List the caller's own positions and cash. The account comes from the token.",
        scope="positions:read",
        params=ListPositionsParams,
        handler=list_positions,
    ),
    ToolSpec(
        name="check_max_loss",
        description=(
            "Check the position an order would leave on its underlying: the caller's current "
            "holdings plus the order's fills. Refused if that position can lose without limit; "
            "allowed if its worst-case loss at expiry is within the limit, or if the order does "
            "not increase the worst-case loss of the position before it (if that position could "
            "lose without limit, the order must also fit the limit on its own). Judged by fill side "
            "against the caller's current position; the label is never trusted. "
            "Send a butterfly body as one leg of quantity 2."
        ),
        scope="risk:check",
        params=CheckMaxLossParams,
        handler=check_max_loss,
    ),
)

BUILTIN_SCOPES: frozenset[str] = frozenset(spec.scope for spec in TOOLS)
"""The scopes the built-in tools need."""

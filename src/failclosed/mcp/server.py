"""The MCP server: protocol 2025-06-18 over streamable HTTP, fail-closed on every call.

Each ``tools/call`` goes through, in order:

1. protocol pin (the negotiated version must be 2025-06-18);
2. kill switch (anything but CLEAR, or unreadable, refuses every tool);
3. tool lookup and entitlement (the token's scopes);
4. closed-set argument validation;
5. the tool, under a timeout, as the token's tenant;
6. one audit record (JSON log line and Postgres row). If the row cannot be written the
   result is withheld and the call is refused.

``tools/list`` shows only the tools the token is entitled to.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast

import structlog
from mcp import types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError

from failclosed import __version__
from failclosed.core.clock import Clock
from failclosed.core.db import DB_ERRORS
from failclosed.mcp.audit import AuditEntry, Outcome, ToolAudit, args_sha256
from failclosed.mcp.auth import Claims, TokenVerifier
from failclosed.mcp.guard import (
    CLAIMS_STATE_KEY,
    PINNED_PROTOCOL_VERSION,
    ASGIApp,
    GuardMiddleware,
    ProtectedResource,
)
from failclosed.mcp.params import UNIVERSE_CONTEXT_KEY, argument_refusal
from failclosed.mcp.tenancy import tenant_scope
from failclosed.mcp.tools import TOOLS, ToolDeps, ToolRefusalError, ToolSpec, money_text
from failclosed.rails.kill_switch import KillSwitch, KillSwitchEngagedError

logger = structlog.get_logger(__name__)

Ctx = ServerRequestContext[Any, Any]
DEFAULT_INSTRUCTIONS = (
    "Every call is authenticated, scoped to the caller's own account and audited. "
    "Every tool refuses while the operator kill switch is engaged."
)


@dataclass(frozen=True)
class ServerDeps:
    """Everything the server needs."""

    tools: ToolDeps
    kill_switch: KillSwitch
    audit: ToolAudit
    tool_timeout_s: float
    clock: Clock


@dataclass(frozen=True)
class _Result:
    result: types.CallToolResult
    outcome: Outcome
    reason: str


def _claims_of(ctx: Ctx) -> Claims | None:
    scope = getattr(ctx.request, "scope", None)
    state = scope.get("state") if isinstance(scope, dict) else None
    claims = state.get(CLAIMS_STATE_KEY) if isinstance(state, dict) else None
    return claims if isinstance(claims, Claims) else None


def _refused(reason: str, detail: str, outcome: Outcome = "refused") -> _Result:
    payload = {"refused": True, "reason": reason, "detail": detail}
    result = types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload))],
        structured_content=payload,
        is_error=True,
    )
    return _Result(result, outcome, reason)


def _json_value(value: object) -> str:
    """Serialise what JSON has no type for: a finite ``Decimal`` as plain decimal text."""
    if isinstance(value, Decimal) and value.is_finite():
        return money_text(value)
    raise TypeError(f"a tool payload holds {type(value).__name__}, which has no JSON form")


def _ok(payload: dict[str, object], note: str) -> _Result:
    text = json.dumps(payload, default=_json_value, allow_nan=False)
    result = types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        # The structured copy is read back from the text, so the two always agree.
        structured_content=json.loads(text),
        is_error=False,
    )
    return _Result(result, "ok", note)


def _refusal_for(exc: Exception) -> _Result:
    if isinstance(exc, KillSwitchEngagedError):
        return _refused(
            f"kill_switch_{exc.mode.value.lower()}", "the kill switch is engaged: every tool refuses"
        )
    if isinstance(exc, ValidationError):
        return _refused("invalid_arguments", argument_refusal(exc))
    if isinstance(exc, ToolRefusalError):
        return _refused(exc.reason, exc.detail)
    if isinstance(exc, TimeoutError):
        return _refused("timeout", "the tool did not finish in time", outcome="error")
    return _refused("storage_unavailable", "tenant data could not be read", outcome="error")


_REFUSABLE: tuple[type[Exception], ...] = (
    KillSwitchEngagedError,
    ValidationError,
    ToolRefusalError,
    *DB_ERRORS,
)


class _Dispatcher:
    def __init__(self, deps: ServerDeps, tools: Sequence[ToolSpec]) -> None:
        self._deps = deps
        self._tools = {spec.name: spec for spec in tools}

    async def list_tools(
        self, ctx: Ctx, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        claims = _claims_of(ctx)
        if claims is None or ctx.protocol_version != PINNED_PROTOCOL_VERSION:
            return types.ListToolsResult(tools=[])
        entitled = [spec.as_tool() for spec in self._tools.values() if spec.scope in claims.scopes]
        return types.ListToolsResult(tools=entitled)

    async def call_tool(self, ctx: Ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        started = time.monotonic()
        claims = _claims_of(ctx)
        if claims is None:
            return _refused("unauthenticated", "no verified token").result
        arguments: Mapping[str, Any] = params.arguments or {}
        with tenant_scope(claims.tenant):
            try:
                outcome = await self._run(ctx, claims, params.name, arguments)
            except Exception as exc:
                # The class name goes to the audit row and the log, never to the caller:
                # an exception's text can carry internals or data.
                logger.exception("mcp.tool_failed", tool=params.name[:128], error=type(exc).__name__)
                outcome = _refused("internal_error", "the call failed", "error")
                await self._audit(
                    claims, params.name, arguments, _refused(type(exc).__name__, "", "error"), started
                )
                return outcome.result
            if not await self._audit(claims, params.name, arguments, outcome, started):
                return _refused("audit_unavailable", "the call could not be audited, so it is refused").result
        return outcome.result

    async def _run(self, ctx: Ctx, claims: Claims, name: str, arguments: Mapping[str, Any]) -> _Result:
        if ctx.protocol_version != PINNED_PROTOCOL_VERSION:
            return _refused("protocol_not_pinned", f"this server speaks MCP {PINNED_PROTOCOL_VERSION} only")
        try:
            await self._deps.kill_switch.refuse_while_engaged()
            spec = self._tools.get(name)
            if spec is None:
                return _refused("unknown_tool", "no such tool")
            if spec.scope not in claims.scopes:
                return _refused("not_entitled", f"the token lacks the {spec.scope} scope")
            args = spec.params.model_validate(
                dict(arguments), context={UNIVERSE_CONTEXT_KEY: self._deps.tools.market}
            )
            async with asyncio.timeout(self._deps.tool_timeout_s):
                output = await spec.handler(args, self._deps.tools)
            # Read again: a switch engaged while the tool ran must stop its result too.
            await self._deps.kill_switch.refuse_while_engaged()
        except _REFUSABLE as exc:
            return _refusal_for(exc)
        return _ok(output.payload, output.note)

    async def _audit(
        self, claims: Claims, tool: str, arguments: Mapping[str, Any], outcome: _Result, started: float
    ) -> bool:
        entry = AuditEntry(
            request_id=uuid.uuid4().hex,
            tenant=claims.tenant,
            token_id=claims.token_id,
            tool=tool[:128],
            outcome=outcome.outcome,
            reason=outcome.reason[:200],
            args_sha256=args_sha256(arguments),
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            at=self._deps.clock.now(),
        )
        return await self._deps.audit.record(entry)


def build_server(
    deps: ServerDeps,
    tools: Sequence[ToolSpec] = TOOLS,
    *,
    name: str = "failclosed",
    instructions: str = DEFAULT_INSTRUCTIONS,
) -> Server[Any]:
    """Build the MCP server.

    Args:
        deps: Dependencies.
        tools: Tools to serve (the built-in three by default).
        name: Server name reported to clients.
        instructions: Instructions reported to clients.

    Returns:
        The low-level MCP server.

    Raises:
        ValueError: Two tools share a name.
    """
    names = [spec.name for spec in tools]
    if len(names) != len(set(names)):
        raise ValueError("tool names must be unique")
    dispatcher = _Dispatcher(deps, tools)
    return Server(
        name,
        version=__version__,
        instructions=instructions,
        on_list_tools=dispatcher.list_tools,
        on_call_tool=dispatcher.call_tool,
    )


def build_app(
    deps: ServerDeps,
    *,
    verifier: TokenVerifier,
    max_body_bytes: int,
    host: str = "127.0.0.1",
    allowed_hosts: Sequence[str] = ("127.0.0.1:*", "localhost:*"),
    tools: Sequence[ToolSpec] = TOOLS,
    name: str = "failclosed",
    instructions: str = DEFAULT_INSTRUCTIONS,
    resource: ProtectedResource | None = None,
) -> GuardMiddleware:
    """Build the guarded ASGI app (streamable HTTP, stateless, JSON responses).

    Args:
        deps: Server dependencies.
        verifier: Bearer-token verifier.
        max_body_bytes: Request body cap.
        host: Bind host (for the transport's host checks).
        allowed_hosts: ``Host`` header values accepted (DNS-rebinding protection).
        tools: Tools to serve; add your own :class:`~failclosed.mcp.tools.ToolSpec` here.
        name: Server name reported to clients.
        instructions: Instructions reported to clients.
        resource: OAuth protected-resource metadata to publish (RFC 9728), if tokens come
            from an authorization server that MCP clients should discover.

    Returns:
        The ASGI app.
    """
    server = build_server(deps, tools, name=name, instructions=instructions)
    inner = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host=host,
        max_request_body_size=max_body_bytes,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=list(allowed_hosts), allowed_origins=[]
        ),
    )
    return GuardMiddleware(
        cast(ASGIApp, inner), verifier=verifier, max_body_bytes=max_body_bytes, resource=resource
    )

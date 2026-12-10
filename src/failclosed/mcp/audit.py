"""One audit record per tool call: a JSON log line and a Postgres row."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import structlog

from failclosed.core.db import DB_ERRORS, ConnectionSource

logger = structlog.get_logger(__name__)

Outcome = Literal["ok", "refused", "error"]


def args_sha256(arguments: Mapping[str, object] | None) -> str:
    """Digest of the call's arguments (the arguments themselves are not stored).

    Args:
        arguments: Tool arguments as received.

    Returns:
        Hex sha256 of their canonical JSON.
    """
    canonical = json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), default=repr)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuditEntry:
    """What is recorded about one tool call."""

    request_id: str
    tenant: str
    token_id: str
    tool: str
    outcome: Outcome
    reason: str
    args_sha256: str
    duration_ms: int
    at: datetime


class ToolAudit:
    """Writes audit entries."""

    def __init__(self, db: ConnectionSource, *, timeout_s: float) -> None:
        """Create the writer.

        Args:
            db: Connection source.
            timeout_s: Statement timeout.
        """
        self._db = db
        self._timeout = timeout_s

    async def record(self, entry: AuditEntry) -> bool:
        """Write the row, then the log line. Never raises.

        Args:
            entry: The call.

        Returns:
            Whether the row was persisted. The log line is written either way.
        """
        persisted = True
        try:
            async with self._db.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO tool_audit
                        (request_id, tenant_id, token_id, tool, outcome, reason, args_sha256, duration_ms, at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    """,
                    entry.request_id,
                    entry.tenant,
                    entry.token_id,
                    entry.tool,
                    entry.outcome,
                    entry.reason,
                    entry.args_sha256,
                    entry.duration_ms,
                    entry.at,
                    timeout=self._timeout,
                )
        except DB_ERRORS as exc:
            persisted = False
            logger.critical("mcp.audit_write_failed", tool=entry.tool, error=type(exc).__name__)
        # The line says what the caller got: a call whose row was not written is refused.
        logger.info(
            "mcp.tool_call",
            request_id=entry.request_id,
            tenant=entry.tenant,
            tool=entry.tool,
            outcome=entry.outcome if persisted else "refused",
            reason=entry.reason if persisted else "audit_unavailable",
            tool_outcome=entry.outcome,
            duration_ms=entry.duration_ms,
            args_sha256=entry.args_sha256,
            audit_persisted=persisted,
        )
        return persisted

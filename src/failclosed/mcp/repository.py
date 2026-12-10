"""Tenant data, read through row-level security as a role that cannot bypass it.

Queries here deliberately carry no ``WHERE tenant_id = ...``: isolation comes from the
database policy alone, so a missing filter cannot leak another tenant's rows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from failclosed.core.db import ConnectionSource
from failclosed.core.decimal_money import to_non_negative_money
from failclosed.core.settings import DEFAULT_APP_ROLE

APP_ROLE = DEFAULT_APP_ROLE
"""The default app role; ``FAILCLOSED_DB_APP_ROLE`` names another."""

_ROLE = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class UnknownTenantError(LookupError):
    """The verified tenant has no account."""


class RowSecurityOffError(RuntimeError):
    """Row-level security does not apply to the app role: reading would not be isolated.

    A role with BYPASSRLS or SUPERUSER (created by someone else, or altered after the
    migration), or a table with its policy disabled, would see every tenant's rows with
    no error. The read is refused instead.
    """


@dataclass(frozen=True)
class TenantBook:
    """A tenant's cash and positions (signed quantities)."""

    cash_usd: Decimal
    positions: tuple[tuple[str, int], ...]


class TenantRepository:
    """Reads one tenant's book under RLS."""

    def __init__(self, db: ConnectionSource, *, timeout_s: float, app_role: str = APP_ROLE) -> None:
        """Create the repository.

        Args:
            db: Connection source.
            timeout_s: Statement timeout.
            app_role: The role to read as: the one the migrations made
                (``FAILCLOSED_DB_APP_ROLE``, ``failclosed_app`` by default).

        Raises:
            ValueError: ``app_role`` is not a lowercase SQL identifier.
        """
        if not _ROLE.fullmatch(app_role):
            raise ValueError(f"app role {app_role!r} is not a lowercase SQL identifier")
        self._db = db
        self._timeout = timeout_s
        self._role = app_role

    async def book(self, tenant: str) -> TenantBook:
        """Read ``tenant``'s book as the RLS-bound app role.

        Args:
            tenant: The verified tenant.

        Returns:
            Cash and positions.

        Raises:
            UnknownTenantError: No account row is visible for the tenant.
            RowSecurityOffError: Row-level security does not apply to the app role.
        """
        async with self._db.acquire() as conn, conn.transaction():
            await conn.execute(f'SET LOCAL ROLE "{self._role}"', timeout=self._timeout)
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", tenant, timeout=self._timeout)
            isolated = await conn.fetchval(
                "SELECT row_security_active('tenant_accounts') AND row_security_active('tenant_positions')",
                timeout=self._timeout,
            )
            if isolated is not True:
                raise RowSecurityOffError(f"row-level security is not active for {self._role}")
            cash = await conn.fetchval("SELECT cash_usd FROM tenant_accounts", timeout=self._timeout)
            rows = await conn.fetch(
                "SELECT symbol, quantity FROM tenant_positions ORDER BY symbol", timeout=self._timeout
            )
            # SET LOCAL lasts until the outermost transaction ends; undo it explicitly so a
            # caller's enclosing transaction does not keep running as the app role.
            await conn.execute("SELECT set_config('app.tenant_id', '', true)", timeout=self._timeout)
            await conn.execute("RESET ROLE", timeout=self._timeout)
        if cash is None:
            raise UnknownTenantError(tenant)
        return TenantBook(
            cash_usd=to_non_negative_money(Decimal(str(cash))),
            positions=tuple((row["symbol"], int(row["quantity"])) for row in rows),
        )

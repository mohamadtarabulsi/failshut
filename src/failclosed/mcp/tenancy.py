"""The caller's tenant, held in a contextvar and set only from a verified token.

Tools never take a tenant argument. Code that needs the tenant calls :func:`current_tenant`,
which refuses when no verified tenant is in scope.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_TENANT: ContextVar[str | None] = ContextVar("failclosed_tenant", default=None)


class NoTenantError(PermissionError):
    """Tenant-scoped code ran outside a verified tenant scope."""


def current_tenant() -> str:
    """Return the verified tenant for this call.

    Returns:
        The tenant id from the token's ``sub``.

    Raises:
        NoTenantError: No tenant is in scope.
    """
    tenant = _TENANT.get()
    if tenant is None:
        raise NoTenantError("no verified tenant in scope")
    return tenant


@contextmanager
def tenant_scope(tenant: str) -> Iterator[str]:
    """Run a block as ``tenant``.

    Args:
        tenant: A tenant id taken from a verified token.

    Yields:
        The tenant id.
    """
    token = _TENANT.set(tenant)
    try:
        yield tenant
    finally:
        _TENANT.reset(token)

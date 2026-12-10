"""Redis client construction with explicit timeouts on every call."""

from __future__ import annotations

import redis.asyncio as aioredis


def make_redis(
    url: str, *, socket_timeout_s: float, connect_timeout_s: float, max_connections: int = 32
) -> aioredis.Redis:
    """Build an asyncio Redis client whose every command has a timeout.

    The pool is bounded and blocking: under a burst, callers wait (at most
    ``connect_timeout_s``) for a free connection instead of opening unbounded sockets
    or failing at once.

    Args:
        url: ``redis://host:port/db``.
        socket_timeout_s: Read/write timeout per command.
        connect_timeout_s: Connect timeout, also the wait for a free pooled connection.
        max_connections: Pool size.

    Returns:
        A client that returns ``str`` values.
    """
    pool = aioredis.BlockingConnectionPool.from_url(
        url,
        max_connections=max_connections,
        timeout=connect_timeout_s,
        socket_timeout=socket_timeout_s,
        socket_connect_timeout=connect_timeout_s,
        decode_responses=True,
        retry_on_timeout=False,
    )
    return aioredis.Redis.from_pool(pool)

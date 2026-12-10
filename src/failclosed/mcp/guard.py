"""ASGI guard in front of the MCP transport: auth, body cap and protocol pin.

Order, cheapest refusal first:

0. Only HTTP reaches the MCP app (websockets are closed). When the server is configured
   as an OAuth protected resource, ``GET /.well-known/oauth-protected-resource`` serves
   its RFC 9728 metadata without a token, and every ``401`` names that document in
   ``WWW-Authenticate`` so MCP clients can find the authorization server.
1. Verify the bearer token (headers only, no body read): failure is ``401``.
2. ``MCP-Protocol-Version`` other than the pinned version is ``400``.
3. Read the body up to the cap: a larger ``Content-Length`` or a longer stream is ``413``.
4. The body must be one JSON-RPC message (no batches in 2025-06-18). ``initialize`` is
   pinned to the server's version; every later request must carry the version header.
5. The verified claims ride in the ASGI scope to the tool handlers.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import structlog

from failclosed.mcp.auth import AuthError, Claims, TokenVerifier, bearer_token

logger = structlog.get_logger(__name__)

PINNED_PROTOCOL_VERSION = "2025-06-18"
CLAIMS_STATE_KEY = "failclosed.claims"
WELL_KNOWN = "/.well-known/oauth-protected-resource"

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


@dataclass(frozen=True)
class ProtectedResource:
    """This server as an OAuth 2.0 protected resource (RFC 9728), as MCP 2025-06-18 expects.

    Attributes:
        resource: The canonical URL clients use for this server, e.g.
            ``https://mcp.example.com/mcp``. Tokens must be minted for it (their ``aud``).
        authorization_servers: Issuer URLs of the authorization servers that mint tokens.
        scopes_supported: Scopes the tools use, advertised to clients.
    """

    resource: str
    authorization_servers: Sequence[str]
    scopes_supported: Sequence[str] = ()

    def __post_init__(self) -> None:
        """Refuse a resource that is not an absolute http(s) URL, or no authorization server."""
        parts = urlsplit(self.resource)
        if parts.scheme not in {"https", "http"} or not parts.netloc or parts.query or parts.fragment:
            raise ValueError("resource must be an absolute http(s) URL without query or fragment")
        if not self.authorization_servers:
            raise ValueError("at least one authorization server is required")

    @property
    def metadata_path(self) -> str:
        """The well-known path for this resource (the resource's path appended, per RFC 9728)."""
        return WELL_KNOWN + urlsplit(self.resource).path.rstrip("/")

    @property
    def metadata_url(self) -> str:
        """Absolute URL of the metadata document."""
        parts = urlsplit(self.resource)
        return f"{parts.scheme}://{parts.netloc}{self.metadata_path}"

    def document(self) -> dict[str, object]:
        """The metadata document.

        Returns:
            RFC 9728 protected resource metadata.
        """
        return {
            "resource": self.resource,
            "authorization_servers": list(self.authorization_servers),
            "scopes_supported": list(self.scopes_supported),
            "bearer_methods_supported": ["header"],
        }


class _RejectError(Exception):
    def __init__(self, status: int, error: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.error = error
        self.detail = detail


class _ClientGoneError(Exception):
    pass


def _header(scope: Scope, name: bytes) -> str | None:
    values = [v for k, v in scope.get("headers", []) if k.lower() == name]
    if len(values) > 1:
        raise _RejectError(400, "invalid_request", f"duplicate {name.decode()} header")
    return values[0].decode("latin-1") if values else None


async def _read_capped(receive: Receive, declared: str | None, limit: int) -> bytes:
    if declared is not None:
        if not declared.isdigit():
            raise _RejectError(400, "invalid_request", "bad Content-Length")
        if int(declared) > limit:
            raise _RejectError(413, "payload_too_large", f"body over {limit} bytes")
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise _ClientGoneError
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            raise _RejectError(413, "payload_too_large", f"body over {limit} bytes")
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay(body: bytes, receive: Receive) -> Receive:
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


def _challenge(reject: _RejectError, resource: ProtectedResource | None) -> bytes:
    params = ['realm="failclosed"']
    if resource is not None:
        params.append(f'resource_metadata="{resource.metadata_url}"')
    if reject.error != "missing_token":
        # RFC 6750: a request with no token gets no error code, only the challenge.
        params.append('error="invalid_token"')
    return ("Bearer " + ", ".join(params)).encode()


async def _respond(send: Send, reject: _RejectError, resource: ProtectedResource | None = None) -> None:
    headers = [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]
    if reject.status == 401:
        headers.append((b"www-authenticate", _challenge(reject, resource)))
    body = json.dumps({"error": reject.error, "error_description": reject.detail}).encode()
    await send({"type": "http.response.start", "status": reject.status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def _send_json(send: Send, document: dict[str, object]) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json"), (b"cache-control", b"max-age=300")],
        }
    )
    await send({"type": "http.response.body", "body": json.dumps(document).encode()})


async def _close_websocket(receive: Receive, send: Send) -> None:
    message = await receive()
    if message["type"] == "websocket.connect":
        await send({"type": "websocket.close", "code": 1008})


class GuardMiddleware:
    """Wraps the MCP ASGI app."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        verifier: TokenVerifier,
        max_body_bytes: int,
        pinned_version: str = PINNED_PROTOCOL_VERSION,
        resource: ProtectedResource | None = None,
    ) -> None:
        """Wrap ``app``.

        Args:
            app: The MCP transport app.
            verifier: Bearer-token verifier.
            max_body_bytes: Largest request body accepted.
            pinned_version: The only MCP protocol version served.
            resource: OAuth protected-resource metadata to publish, if any.
        """
        self._app = app
        self._verifier = verifier
        self._limit = max_body_bytes
        self._pinned = pinned_version
        self._resource = resource

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Guard one ASGI call."""
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            await _close_websocket(receive, send)
            return
        if self._is_metadata_request(scope):
            await _send_json(send, self._resource.document() if self._resource else {})
            return
        try:
            claims, body = await self._admit(scope, receive)
        except _RejectError as reject:
            logger.warning(
                "mcp.http_rejected", status=reject.status, error=reject.error, path=scope.get("path")
            )
            await _respond(send, reject, self._resource)
            return
        except _ClientGoneError:
            return
        guarded = dict(scope)
        guarded["state"] = {**scope.get("state", {}), CLAIMS_STATE_KEY: claims}
        await self._app(guarded, _replay(body, receive), send)

    def _is_metadata_request(self, scope: Scope) -> bool:
        if self._resource is None or scope.get("method") != "GET":
            return False
        return scope.get("path") in {WELL_KNOWN, self._resource.metadata_path}

    async def _admit(self, scope: Scope, receive: Receive) -> tuple[Claims, bytes]:
        authorization = _header(scope, b"authorization")
        if not authorization:
            raise _RejectError(401, "missing_token", "a bearer token is required")
        try:
            claims = await self._verifier.verify(bearer_token(authorization))
        except AuthError as exc:
            raise _RejectError(401, "invalid_token", str(exc)) from exc
        version = _header(scope, b"mcp-protocol-version")
        if version is not None and version != self._pinned:
            raise _RejectError(
                400, "unsupported_protocol_version", f"this server speaks MCP {self._pinned} only"
            )
        if scope.get("method") != "POST":
            return claims, b""
        body = await _read_capped(receive, _header(scope, b"content-length"), self._limit)
        return claims, self._pin(body, version)

    def _pin(self, body: bytes, version: str | None) -> bytes:
        try:
            message = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise _RejectError(400, "parse_error", "body is not JSON") from exc
        if not isinstance(message, dict):
            raise _RejectError(400, "invalid_request", "one JSON-RPC message per request (no batches)")
        if message.get("method") != "initialize":
            if version is None:
                raise _RejectError(400, "invalid_request", "MCP-Protocol-Version header is required")
            return body
        params = message.get("params")
        if not isinstance(params, dict):
            raise _RejectError(400, "invalid_request", "initialize needs params")
        if params.get("protocolVersion") == self._pinned:
            return body
        # Offer only the pinned version; a client that cannot speak it will disconnect.
        params["protocolVersion"] = self._pinned
        return json.dumps(message).encode()

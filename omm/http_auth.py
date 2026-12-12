"""Optional static bearer-token guard for the Streamable HTTP MCP endpoint."""
from __future__ import annotations

import hmac
import json
from contextvars import ContextVar

request_role = ContextVar("omm_request_role", default=None)


class BearerTokenMiddleware:
    def __init__(self, app, token: str, admin_token: str = ""):
        self.app = app
        self.token = token.encode("utf-8")
        self.admin_token = admin_token.encode("utf-8")
        if admin_token and (len(admin_token) < 32 or len(token) < 32 or admin_token == token):
            raise ValueError("Tokens MCP e ADM precisam ser diferentes e ter pelo menos 32 caracteres.")

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") not in {"/mcp", "/mcp/"}:
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        supplied = headers.get(b"authorization", b"")
        prefix = b"Bearer "
        candidate = supplied[len(prefix):] if supplied[:len(prefix)].lower() == prefix.lower() else b""
        role = None
        if candidate and self.admin_token and hmac.compare_digest(candidate, self.admin_token):
            role = "admin"
        elif candidate and hmac.compare_digest(candidate, self.token):
            role = "agent" if self.admin_token else "admin"
        if role:
            from .usage_context import from_headers, REQUEST_USAGE_KEY
            scope = dict(scope, **{REQUEST_USAGE_KEY: from_headers(headers)})
            marker = request_role.set(role)
            try:
                await self.app(scope, receive, send)
            finally:
                request_role.reset(marker)
            return
        body = json.dumps({"error": "Autenticação necessária."}, ensure_ascii=False).encode("utf-8")
        await send({"type": "http.response.start", "status": 401, "headers": [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"www-authenticate", b'Bearer realm="OMM"'),
            (b"cache-control", b"no-store"),
        ]})
        await send({"type": "http.response.body", "body": body})

"""Bearer-token middleware for the protected MCP endpoint."""
from __future__ import annotations

import json

from runfuel.auth import oauth
from runfuel.identity import reset_principal, set_principal


class OAuthBearerMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if not (path == "/mcp" or path.startswith("/mcp/")):
            await self.app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        raw = headers.get(b"authorization", b"").decode("latin1")
        scheme, _, token = raw.partition(" ")
        principal = None
        if scheme.lower() == "bearer" and token:
            try:
                principal = await oauth.get_access_principal(token)
            except Exception:
                principal = None
        if not principal:
            body = json.dumps({"error": "unauthorized", "message": "A valid RunFuel OAuth access token is required."}).encode()
            metadata = f'{oauth.BASE_URL}/.well-known/oauth-protected-resource'
            await send({
                "type": "http.response.start", "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"cache-control", b"no-store"),
                    (b"www-authenticate", f'Bearer resource_metadata="{metadata}"'.encode()),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        token = set_principal(principal)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_principal(token)

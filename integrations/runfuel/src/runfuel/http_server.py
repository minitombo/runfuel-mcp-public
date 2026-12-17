"""OAuth-protected Streamable HTTP RunFuel MCP application."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from runfuel.auth import oauth
from runfuel.auth.middleware import OAuthBearerMiddleware
from runfuel.server import mcp
from runfuel.providers.myfitnesspal.cookie_auth import connect_page as mfp_cookie_connect_page, connect_submit as mfp_cookie_connect_submit


async def health(_request):
    return JSONResponse({"ok": True, "service": "runfuel-mcp"})


mcp_http = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(_app):
    async with mcp.session_manager.run():
        yield


inner = Starlette(
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", oauth.metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", oauth.protected_resource, methods=["GET"]),
        Route("/mcp/.well-known/oauth-protected-resource", oauth.protected_resource, methods=["GET"]),
        Route("/register", oauth.register, methods=["POST"]),
        Route("/authorize", oauth.authorize, methods=["GET"]),
        Route("/login", oauth.login, methods=["POST"]),
        Route("/mfp/cookie/connect", mfp_cookie_connect_page, methods=["GET"]),
        Route("/mfp/cookie/connect", mfp_cookie_connect_submit, methods=["POST"]),
        Route("/token", oauth.token, methods=["POST"]),
        Mount("/mcp", app=mcp_http),
    ],
    lifespan=lifespan,
)
app = OAuthBearerMiddleware(inner)


def main() -> None:
    import uvicorn
    uvicorn.run(
        "runfuel.http_server:app",
        host=os.getenv("RUNFUEL_HOST", "0.0.0.0"),
        port=int(os.getenv("RUNFUEL_PORT", "8000")),
        factory=False,
    )


if __name__ == "__main__":
    main()

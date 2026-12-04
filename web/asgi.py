"""ASGI app: Streamable HTTP MCP at /mcp, and the existing Flask UI everywhere else."""
from __future__ import annotations

from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.middleware.wsgi import WSGIMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from clipper.mcp_jobs import bearer_matches
from clipper.mcp_server import build_mcp, transport_security

_app: Starlette | None = None


class BearerGate:
    """Optional bearer check in front of the MCP app. Open when mcp_auth_required() is false."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http":
            headers = {
                key.decode("latin1").lower(): value.decode("latin1")
                for key, value in scope.get("headers") or []
            }
            if not bearer_matches(headers.get("authorization")):
                response = JSONResponse(
                    {"error": "Unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_asgi() -> Starlette:
    """Build the combined app once. The lifespan starts the clip worker and the MCP session manager."""
    global _app
    if _app is not None:
        return _app

    # Imported lazily so importing this module during web.server startup cannot cycle.
    from web.server import app as flask_app
    from web.server import get_clip_service, start_worker, stop_worker

    mcp = build_mcp(get_clip_service)
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=transport_security(),
    )
    mcp_routes = []
    for route in mcp_app.routes:
        if isinstance(route, Route):
            methods = list(route.methods) if route.methods else None
            mcp_routes.append(Route(
                route.path, endpoint=BearerGate(route.app), methods=methods, name=route.name,
            ))
        else:
            mcp_routes.append(route)

    @asynccontextmanager
    async def lifespan(_starlette: Starlette):
        # The consumer has to start here. main() runs as __main__, and a worker
        # thread created there never sees jobs queued by this imported app.
        start_worker()
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            stop_worker()

    _app = Starlette(
        routes=[
            *mcp_routes,
            Mount("/", app=WSGIMiddleware(flask_app)),
        ],
        lifespan=lifespan,
    )
    return _app

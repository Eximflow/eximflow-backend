"""Each worker should build nested route dependencies before serving traffic."""

from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute, iter_route_contexts

from tests.core.production_config import valid


async def test_nested_routes_are_ready_before_first_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main

    async def no_collections(*_: Any, **__: Any) -> None:
        pass

    monkeypatch.setattr(main, "get_settings", lambda: valid())
    monkeypatch.setattr(main, "ensure_vector_collections", no_collections)
    compiled: list[str] = []

    def record_route(route: APIRoute) -> str:
        compiled.append(route.path)
        return route.name

    router = APIRouter()

    @router.get("/stream")
    async def stream() -> None:
        pytest.fail("Startup must never call the endpoint")

    api = APIRouter()
    api.include_router(router)
    app = FastAPI(generate_unique_id_function=record_route)
    app.include_router(api, prefix="/api/v1")
    async with main.lifespan(app):
        assert compiled == ["/api/v1/stream"]
        assert any(ctx.path == "/api/v1/stream" for ctx in iter_route_contexts(app.routes))
        assert compiled == ["/api/v1/stream"]

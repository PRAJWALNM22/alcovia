from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request

from app.store import DataStore
from app.tools import TOOL_HANDLERS, TOOL_SCHEMAS, ToolError, authorize_caller


def _err(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def create_app(store: DataStore | None = None) -> FastAPI:
    app = FastAPI(title="Alcovia Assistant Tool Service")
    data_store = store or DataStore()

    @app.get("/tools")
    def get_tools() -> dict[str, Any]:
        return {"tools": TOOL_SCHEMAS}

    @app.post("/reset")
    def reset_state() -> dict[str, Any]:
        data_store.reset(clear_log=True)
        return {"ok": True, "data": {"reset": True}}

    @app.post("/tools/{tool_name}")
    async def call_tool(tool_name: str, request: Request) -> dict[str, Any]:
        handler = TOOL_HANDLERS.get(tool_name)
        if handler is None:
            return _err("not_found", f"Unknown tool '{tool_name}'.")

        try:
            body = await request.json()
        except Exception:
            return _err("invalid_request", "Request body must be valid JSON.")

        if not isinstance(body, dict):
            return _err("invalid_request", "Request body must be a JSON object.")

        args = body.get("args", {})
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _err("invalid_request", "'args' must be a JSON object.")

        try:
            cid, role = authorize_caller(data_store, body.get("caller_id"), body.get("role"))
            data = handler(data_store, cid, role, args)
            return {"ok": True, "data": data}
        except ToolError as exc:
            return _err(exc.code, exc.message)

    return app


app = create_app()

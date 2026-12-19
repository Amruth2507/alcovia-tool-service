"""FastAPI HTTP service exposing Alcovia assistant tools."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from app.auth import resolve_caller
from app.errors import ToolError, error_response, ok_response
from app.store import DataStore
from app.tools import TOOL_HANDLERS, build_tool_definitions, validate_args

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = Path(os.environ.get("ALCOVIA_DATA_DIR", str(BASE_DIR / "data")))


def _resolve_default_log_path() -> Path:
    explicit = os.environ.get("ALCOVIA_ACTIONS_LOG")
    if explicit:
        return Path(explicit)
    # Vercel serverless functions have a read-only filesystem outside /tmp.
    if os.environ.get("VERCEL"):
        return Path("/tmp/actions_log.jsonl")
    return BASE_DIR / "actions_log.jsonl"


DEFAULT_LOG_PATH = _resolve_default_log_path()
UI_HTML_PATH = Path(__file__).resolve().parent / "ui.html"

logger = logging.getLogger("alcovia.tools")


def create_app(
    data_dir: Path = DEFAULT_DATA_DIR,
    actions_log_path: Path = DEFAULT_LOG_PATH,
    *,
    replay_log: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI application with an isolated DataStore."""
    store = DataStore(
        data_dir=data_dir,
        actions_log_path=actions_log_path,
        replay_log=replay_log,
    )
    app = FastAPI(title="Alcovia Assistant Tool Service", version="1.0.0")
    app.state.store = store

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def get_ui() -> HTMLResponse:
        return HTMLResponse(content=UI_HTML_PATH.read_text(encoding="utf-8"))

    @app.get("/tools")
    def get_tools() -> dict[str, Any]:
        with store.lock:
            return {"tools": build_tool_definitions(store)}

    @app.post("/reset")
    def reset_state() -> dict[str, Any]:
        store.reset()
        return ok_response({"reset": True})

    @app.post("/tools/{tool_name}")
    async def call_tool(tool_name: str, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return JSONResponse(
                content=error_response("invalid_request", "Request body must be valid JSON.")
            )

        if not isinstance(body, dict):
            return JSONResponse(
                content=error_response("invalid_request", "Request body must be a JSON object.")
            )

        handler = TOOL_HANDLERS.get(tool_name)
        if handler is None:
            return JSONResponse(
                content=error_response("not_found", f"Unknown tool '{tool_name}'.")
            )

        args = body.get("args", {})
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return JSONResponse(
                content=error_response("invalid_request", "Field 'args' must be a JSON object.")
            )

        def _execute_locked() -> dict[str, Any]:
            # Serialized execution under store.lock prevents write skew and mid-reset torn reads.
            with store.lock:
                ctx = resolve_caller(body.get("caller_id"), body.get("role"), store)
                validate_args(tool_name, args)
                return handler(ctx, args, store)

        try:
            # Offload blocking lock + fsync WAL I/O off the asyncio event loop thread.
            data = await run_in_threadpool(_execute_locked)
            return JSONResponse(content=ok_response(data))
        except ToolError as exc:
            return JSONResponse(content=error_response(exc.code, exc.message))
        except Exception:  # pragma: no cover - defensive: never break the envelope
            logger.exception("Unhandled error in tool %s", tool_name)
            return JSONResponse(
                content=error_response(
                    "invalid_request",
                    "The tool failed unexpectedly and made no changes. Do not retry with the same arguments; tell the user it could not be completed.",
                )
            )

    return app


app = create_app()

"""Operational events. Callers pass identifiers and metadata, never payloads."""
import hashlib
import json
import logging
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders

LOG = logging.getLogger("uvicorn.error.juscad")
_file_log = logging.Logger("juscad.events.file", level=logging.INFO)
_file_log.addHandler(logging.NullHandler())


@contextmanager
def backend_log():
    folder = os.getenv("JUSCAD_LOG_DIR")
    if folder:
        directory = Path(folder)
    elif sys.platform == "darwin":
        directory = Path.home() / "Library" / "Logs" / "JusCAD"
    elif sys.platform == "win32":
        directory = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "JusCAD"
    else:
        directory = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "JusCAD"
    try:
        directory.mkdir(mode=0o700, exist_ok=True, parents=True)
        handler = RotatingFileHandler(directory / f"backend-{os.getpid()}.jsonl", maxBytes=2_000_000,
                                      backupCount=2, encoding="utf-8")
    except OSError as exc:
        LOG.warning("Backend file logging unavailable (%s)", type(exc).__name__)
        yield
        return
    _file_log.addHandler(handler)
    try:
        yield
    finally:
        _file_log.removeHandler(handler)
        handler.close()


def source_id():
    root = Path(__file__).parent
    digest = hashlib.sha256()
    try:
        for path in sorted([*root.glob("*.py"), *root.glob("prompts/*.md"), *root.glob("references/*.md")]):
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    except OSError:
        return None
    return digest.hexdigest()


def model_evidence(inputs):
    """Fingerprint fresh tool outputs at the provider boundary, including recovery errors."""
    records = []
    for item in reversed(inputs):
        if not isinstance(item, dict) or item.get("type") != "function_call_output":
            break
        output = item["output"]
        data = (output if isinstance(output, str) else json.dumps(output, separators=(",", ":"))).encode("utf-8")
        records.append({"call_id": item["call_id"], "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest()})
    return records[::-1]


BACKEND_BUILD = source_id()


def event(name, **metadata):
    level = logging.ERROR if name in {"trace.write_failed", "database.failed", "http.exception"} else logging.INFO
    line = json.dumps({"time": datetime.now(timezone.utc).isoformat(), "event": name,
                       **metadata}, ensure_ascii=True, separators=(",", ":"))
    LOG.log(level, line)
    _file_log.log(level, line)


class HttpDiagnostics:
    """Correlate Pilot requests, including validation errors and streaming responses."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        supplied = Headers(scope=scope).get("x-request-id", "")
        request_id = supplied if re.fullmatch(r"[a-f0-9]{32}", supplied) else uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        started = monotonic()
        status = None
        finished = False

        async def send_traced(message):
            nonlocal status, finished
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["x-request-id"] = request_id
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                finished = True

        try:
            await self.app(scope, receive, send_traced)
        except Exception as exc:
            event("http.exception", request_id=request_id, error_type=type(exc).__name__)
            raise
        finally:
            route = getattr(scope.get("route"), "path", None)
            # Ignore successful discovery polling. Use route templates to omit user-supplied paths.
            if route not in ("/adapters", "/conversations", "/conversations/sidebar") or status != 200 or not finished:
                ids = {key: value for key, value in scope.get("path_params", {}).items()
                       if key in ("run_id", "call_id", "conversation_id", "session_id")
                       and isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value)}
                event("http.request", request_id=request_id, method=scope["method"], route=route,
                      status=status, finished=finished, duration_ms=round((monotonic() - started) * 1000), **ids)

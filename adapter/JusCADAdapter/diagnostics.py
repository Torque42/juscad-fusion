"""Small rotating local diagnostic log for the Fusion process."""
import hashlib
import json
import logging
import os
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path


LOG = logging.getLogger(__name__)
_current_call = ContextVar("fusion_tool_call", default=None)


@contextmanager
def tool_context(call, tool):
    token = _current_call.set((call, tool))
    try:
        yield
    finally:
        _current_call.reset(token)


def source_id():
    digest = hashlib.sha256()
    try:
        for path in sorted(Path(__file__).parent.glob("*.py")):
            digest.update(path.name.encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    except OSError:
        return None
    return digest.hexdigest()


ADAPTER_BUILD = source_id()


def open_log():
    """Install on the add-in namespace only, and release the handler on unload."""
    logger = logging.getLogger(__package__)
    old_level = logger.level
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Logs"
    else:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    try:
        folder = base / "JusCAD"
        folder.mkdir(mode=0o700, exist_ok=True, parents=True)
        handler = RotatingFileHandler(folder / f"adapter-{os.getpid()}.log", maxBytes=2_000_000,
                                      backupCount=2, encoding="utf-8")
    except OSError as exc:
        LOG.warning("Adapter file logging unavailable (%s)", type(exc).__name__)
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger, handler, old_level


def close_log(state):
    if state:
        logger, handler, old_level = state
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(old_level)


def event(name, **metadata):
    if context := _current_call.get():
        metadata.setdefault("tool_call_id", context[0])
        metadata.setdefault("tool", context[1])
    LOG.info(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "event": name,
                         **metadata}, ensure_ascii=True, separators=(",", ":")))

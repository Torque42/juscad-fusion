"""Autodesk Fusion entry points and main-thread document access."""

import json
import os
import platform
import traceback
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import adsk.core
import adsk.fusion

from .transport import Adapter


_instance = None


def backend_url():
    config = Path(__file__).with_name("config.json")
    url = os.getenv("JUSCAD_BACKEND_URL")
    if url is None and config.exists():
        url = json.loads(config.read_text(encoding="utf-8"))["backend_url"]
    url = url or "ws://127.0.0.1:47831"
    endpoint = urlsplit(url)
    local = endpoint.hostname in ("localhost", "127.0.0.1", "::1")
    if not endpoint.hostname or not (endpoint.scheme == "wss" or (local and endpoint.scheme == "ws")):
        raise ValueError("Use wss:// for a remote backend or ws:// for localhost.")
    return url


class DocumentChanged(adsk.core.DocumentEventHandler):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def notify(self, args):
        try:
            self.owner.publish_documents()
        except Exception:
            self.owner.app.log(traceback.format_exc())


class Execute(adsk.core.CustomEventHandler):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def notify(self, args):
        owner = self.owner
        if owner.client is None:
            return
        try:
            doc = owner.active_design_document()
            result = {"result": {"name": doc.name if doc else None}}
        except Exception:
            owner.app.log(traceback.format_exc())
            result = {"error": "fusion_read_failed"}
        owner.client.finished(args.additionalInfo, result)


class FusionAdapter:
    def __init__(self, app):
        self.app = app
        self.event_id = "JusCADAdapterExecute"
        self.custom_event = None
        self.handlers = []
        self.open_documents = []
        self.client = None

    def active_design_document(self):
        doc = self.app.activeDocument
        return adsk.fusion.FusionDocument.cast(doc) if doc and doc.isValid else None

    def snapshot(self):
        active = self.active_design_document()
        current = []
        documents = []
        active_id = None
        for item in self.app.documents:
            doc = adsk.fusion.FusionDocument.cast(item)
            if not doc or not doc.isValid or not doc.isVisible:
                continue
            doc_id = next((key for old, key in self.open_documents if old.isValid and old == doc), None)
            if doc_id is None:
                doc_id = uuid.uuid4().hex
            current.append((doc, doc_id))
            documents.append({"id": doc_id, "name": doc.name})
            if active and doc == active:
                active_id = doc_id
        self.open_documents = current
        return {"active_document_id": active_id, "documents": documents}

    def publish_documents(self):
        if self.client:
            self.client.documents_changed(self.snapshot())

    def subscribe(self, event, handler):
        if not event.add(handler):
            raise RuntimeError("Fusion event registration failed")
        self.handlers.append((event, handler))

    def start(self):
        url = backend_url()
        self.custom_event = self.app.registerCustomEvent(self.event_id)
        self.subscribe(self.custom_event, Execute(self))
        for event in (self.app.documentActivated, self.app.documentOpened,
                      self.app.documentClosed, self.app.documentSaved):
            self.subscribe(event, DocumentChanged(self))
        self.client = Adapter(url, platform.node() or "Fusion", self.snapshot(), self.wake)
        self.client.start()

    def wake(self, call):
        # On Fusion 2706.1.17 for macOS this returns False even when notify runs.
        # The handler's completion is the authoritative result.
        self.app.fireCustomEvent(self.event_id, call)

    def stop(self):
        if self.client:
            self.client.stop()
            self.client = None
        for event, handler in reversed(self.handlers):
            event.remove(handler)
        self.handlers.clear()
        if self.custom_event:
            self.app.unregisterCustomEvent(self.event_id)
            self.custom_event = None


def run(context):
    global _instance
    if _instance is not None:
        return
    app = adsk.core.Application.get()
    _instance = FusionAdapter(app)
    try:
        _instance.start()
    except Exception:
        app.log(traceback.format_exc())
        stop(context)
        raise


def stop(context):
    global _instance
    if _instance is not None:
        _instance.stop()
        _instance = None

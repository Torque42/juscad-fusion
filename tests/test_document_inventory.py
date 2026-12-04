"""Exercise the real Fusion handler with controlled document changes between dispatch and execution."""

import importlib
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


class DesignDocument:
    def __init__(self, name, *, visible=True):
        self.name = name
        self.isValid = True
        self.isVisible = visible

    @staticmethod
    def cast(item):
        return item if isinstance(item, DesignDocument) else None


class FusionInventoryTests(unittest.TestCase):
    def setUp(self):
        core = SimpleNamespace(DocumentEventHandler=object, CustomEventHandler=object)
        fusion = SimpleNamespace(FusionDocument=DesignDocument)
        adsk = SimpleNamespace(core=core, fusion=fusion)
        with patch.dict(sys.modules, {"adsk": adsk, "adsk.core": core, "adsk.fusion": fusion}):
            module = importlib.import_module("adapter.JusCADAdapter.JusCADAdapter")
        self.app = SimpleNamespace(activeDocument=None, documents=[], fireCustomEvent=Mock())
        self.adapter = module.FusionAdapter(self.app)
        self.adapter.client = Mock()
        self.handler = module.Execute(self.adapter)

    def test_filters_hidden_invalid_and_non_design_documents(self):
        read = lambda: self.adapter.read_tool("list_open_documents")
        self.assertEqual(read(), {"documents": [], "active_document_id": None})
        visible = DesignDocument("Üntitled | 歯車")
        invalid = DesignDocument("Closed")
        invalid.isValid = False
        drawing = SimpleNamespace(isValid=True)
        self.app.documents = [drawing, invalid, DesignDocument("Hidden", visible=False), visible]
        self.app.activeDocument = drawing
        result = read()
        self.assertIsNone(result["active_document_id"])
        item, = result["documents"]
        self.assertEqual(item["name"], visible.name)
        self.app.activeDocument = visible
        visible.name = "Renamed"
        self.assertEqual(read(), {"documents": [{**item, "name": "Renamed"}], "active_document_id": item["document_id"]})
        visible.isValid = False
        reopened = DesignDocument("Renamed")
        self.app.documents = [reopened]
        self.app.activeDocument = reopened
        self.assertNotEqual(read()["active_document_id"], item["document_id"])

    def test_selection_and_active_doc_are_unchanged_and_each_call_reads_at_execution(self):
        first, second = DesignDocument("Same"), DesignDocument("Same")
        self.app.documents = [first, second]
        self.app.activeDocument = first
        selection = object()
        self.app.userInterface = SimpleNamespace(activeSelections=selection)
        initial = self.adapter.read_tool("list_open_documents")
        self.adapter.wake("new-call", "list_open_documents")
        _, payload = self.app.fireCustomEvent.call_args.args
        self.assertEqual(json.loads(payload), ["new-call", "list_open_documents", None, {}])
        self.app.activeDocument = second
        self.handler.notify(SimpleNamespace(additionalInfo=payload))
        call, outcome = self.adapter.client.finished.call_args.args
        self.assertEqual(call, "new-call")
        result = outcome["result"]
        self.assertEqual(result["documents"], initial["documents"])
        self.assertNotEqual(result["active_document_id"], initial["active_document_id"])
        self.assertEqual(result["active_document_id"], result["documents"][1]["document_id"])
        self.assertIs(self.app.activeDocument, second)
        self.assertIs(self.app.userInterface.activeSelections, selection)

    def test_selection_uses_the_design_and_picks_at_execution(self):
        empty = {"document_id": None, "document_name": None, "items": [], "total": 0, "omitted": 0}
        self.assertEqual(self.adapter.read_tool("get_selection"), empty)
        first, second = DesignDocument("Same"), DesignDocument("Same")
        self.app.documents = [first, second]
        self.app.activeDocument = first
        self.app.userInterface = SimpleNamespace(activeSelections=SimpleNamespace(count=0))
        before = self.adapter.read_tool("get_selection")
        self.assertEqual(before["document_name"], "Same")
        self.assertIsNotNone(before["document_id"])
        self.assertEqual(before["total"], 0)
        self.adapter.wake("call", "get_selection")
        payload = self.app.fireCustomEvent.call_args.args[1]
        self.app.activeDocument = second
        picked = SimpleNamespace(objectType="adsk::fusion::BRepFace", entityToken="proxy-token")
        self.app.userInterface.activeSelections = SimpleNamespace(count=1, item=lambda i: SimpleNamespace(entity=picked))
        self.handler.notify(SimpleNamespace(additionalInfo=payload))
        result = self.adapter.client.finished.call_args.args[1]["result"]
        self.assertNotEqual(result["document_id"], before["document_id"])
        self.assertEqual(result["document_name"], second.name)
        self.assertEqual(result["items"], [{"type": picked.objectType, "label": None,
                         "ref": {"document_id": result["document_id"], "entity_token": "proxy-token"}}])

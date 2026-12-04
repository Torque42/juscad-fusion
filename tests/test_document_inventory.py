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
        fusion = SimpleNamespace(FusionDocument=DesignDocument, ParameterValueTypes=SimpleNamespace(NumericParameterValueType=0),
                                 ModelParameter=SimpleNamespace(cast=lambda p: p if hasattr(p, "createdBy") else None))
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

    def test_parameter_pages_skip_text_preserve_values_and_use_target_document(self):
        first, second = DesignDocument("Same"), DesignDocument("Same")
        rows = [SimpleNamespace(name=f"p{i}", expression="10 mm", unit="mm", value=1, valueType=0,
                                dependencyParameters=SimpleNamespace(count=0))
                for i in range(101)]
        rows[0].dependencyParameters = SimpleNamespace(count=2, item=[rows[1], rows[100]].__getitem__)
        rows[0].expression = "(p1 + p100) / 2"
        rows[5].dependencyParameters = SimpleNamespace(count=1, item=Mock(side_effect=RuntimeError))
        rows.insert(100, SimpleNamespace(valueType=1))
        rows.append(SimpleNamespace(valueType=1))
        rows[-2].createdBy = SimpleNamespace(parentSketch=SimpleNamespace(name="Pitch sketch"))
        manager = SimpleNamespace(convert=lambda value, src, dst: value * 10)
        first.design = SimpleNamespace(unitsManager=manager, allParameters=SimpleNamespace(count=len(rows), item=rows.__getitem__))
        self.app.documents = [first, second]
        self.app.activeDocument = second
        target = self.adapter.snapshot()["documents"][0]["id"]
        def read(offset):
            return self.adapter.read_tool("list_parameters", target, {"offset": offset})
        page = read(0)
        self.assertEqual(len(page["parameters"]), 100)
        self.assertEqual(page["next_offset"], 101)
        self.assertEqual(page["parameters"][0]["value"], 10)
        self.assertEqual(page["parameters"][0]["depends_on"], ["p1", "p100"])
        self.assertIsNone(page["parameters"][5]["depends_on"])
        rows[-2].name = "renamed_input"
        self.assertEqual(read(0)["parameters"][0]["depends_on"], ["p1", "renamed_input"])
        rows[-2].value = -0.1
        last = read(page["next_offset"])
        self.assertIsNone(last["next_offset"])
        self.assertEqual(last["parameters"], [{"name": "renamed_input", "depends_on": [], "value": -1, "unit": "mm",
                                               "expression": "10 mm", "owning_feature": "Pitch sketch"}])
        self.assertIsNone(page["parameters"][0]["owning_feature"])
        self.assertEqual(read(999)["parameters"], [])
        self.assertIs(self.app.activeDocument, second)

    def test_nested_formula_preserves_fusion_reported_upstream_parameters(self):
        def parameter(name, expression, value, *upstream):
            return SimpleNamespace(name=name, expression=expression, value=value, valueType=0, unit="mm",
                                   dependencyParameters=SimpleNamespace(count=len(upstream), item=upstream.__getitem__))

        thickness = parameter("plate_thickness", "4 mm", 0.4)
        width = parameter("gear_width", "plate_thickness * 2", 0.8, thickness)
        doubled = parameter("doubled_width", "gear_width * 2", 1.6, width, thickness)
        parameters = [thickness, width, doubled]
        doc = DesignDocument("Gear")
        doc.design = SimpleNamespace(allParameters=SimpleNamespace(count=len(parameters), item=parameters.__getitem__),
                                     unitsManager=SimpleNamespace(convert=lambda value, src, dst: value * 10))
        self.app.documents = [doc]
        self.app.activeDocument = doc
        target = self.adapter.snapshot()["active_document_id"]
        page = self.adapter.read_tool("list_parameters", target, {"offset": 0})
        rows = {row["name"]: row for row in page["parameters"]}
        self.assertEqual(rows["doubled_width"]["expression"], "gear_width * 2")
        self.assertCountEqual(rows["doubled_width"]["depends_on"], ["gear_width", "plate_thickness"])
        self.assertEqual(rows["gear_width"]["expression"], "plate_thickness * 2")
        self.assertEqual(rows["gear_width"]["depends_on"], ["plate_thickness"])
        self.assertEqual(rows["plate_thickness"]["depends_on"], [])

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

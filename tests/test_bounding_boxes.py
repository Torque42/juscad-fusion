import unittest
from types import SimpleNamespace as Obj

from adapter.JusCADAdapter.bounding_boxes import get_bounding_boxes, PAGE_SIZE, valid_box_arguments
from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.result_budget import json_size, MAX_BYTES


class BoundingBoxTests(unittest.TestCase):
    def setUp(self):
        self.root = Obj(bRepBodies=[], allOccurrences=[])
        self.entities = {}
        self.design = Obj(rootComponent=self.root, findEntityByToken=lambda token: self.entities.get(token, []))
        self.doc = Obj(name="Assembly", design=self.design)

    def body(self, token, *, label=None, visible=True, maximum=2):
        body = Obj(objectType="BRepBody", name=label or token, entityToken=token, isVisible=visible,
                   assemblyContext=None, parentComponent=self.root,
                   preciseBoundingBox=Obj(minPoint=Obj(x=0, y=0, z=0), maxPoint=Obj(x=maximum, y=1, z=0)))
        self.root.bRepBodies.append(body)
        self.entities[token] = [body]
        return body

    def read(self, offset=0, tokens=None):
        return get_bounding_boxes(self.doc, "a", tokens, offset)

    def test_scan_pages_visible_bodies_and_reads_hidden_by_reference(self):
        self.body("hidden", visible=False, maximum=3)
        for i in range(PAGE_SIZE + 3):
            self.body(str(i))
        first = self.read()
        self.assertEqual(first["scope"], "visible_bodies")
        self.assertEqual(first["next_offset"], PAGE_SIZE)
        self.assertEqual([row["label"] for row in first["items"]], [str(i) for i in range(PAGE_SIZE)])
        last = self.read(first["next_offset"])
        self.assertEqual([row["label"] for row in last["items"]], [str(i) for i in range(PAGE_SIZE, PAGE_SIZE + 3)])
        self.assertIsNone(last["next_offset"])
        self.assertEqual(self.read(PAGE_SIZE + 3)["items"], [])
        result = self.read(tokens=["hidden", "stale"])
        self.assertEqual(result["items"][0]["bounds"], {"min": [0, 0, 0], "max": [30, 10, 0]})
        self.assertEqual(result["items"][1]["error"], "entity_stale")

    def test_byte_budget_advances_past_a_single_oversized_row(self):
        self.body("a", label="軸" * MAX_BYTES)
        self.body("b")
        page = self.read()
        first = page["items"][0]
        self.assertTrue(first["metadata_omitted"])
        self.assertIsNone(first["ref"])
        self.assertEqual(first["bounds"]["max"], [20, 10, 0])
        self.assertLessEqual(json_size(page), MAX_BYTES)
        self.assertEqual(page["items"][1]["label"], "b")

    def test_bad_bounds_report_an_item_error_and_broken_inventory_fails(self):
        self.body("bad", maximum=-1)
        self.body("good")
        page = self.read()
        self.assertEqual([r["error"] for r in page["items"]], ["bounding_box_unavailable", None])
        self.root.allOccurrences = [Obj(isVisible=True, bRepBodies=None)]
        with self.assertRaisesRegex(InspectionError, "bounding_box_inventory_unavailable"):
            self.read()
        self.assertFalse(valid_box_arguments({"tokens": [], "offset": 0}))
        self.assertFalse(valid_box_arguments({"tokens": None, "offset": True}))

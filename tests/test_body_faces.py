import unittest
from types import SimpleNamespace as Obj

from adapter.JusCADAdapter.body_faces import PAGE_SIZE, list_body_faces, valid_face_arguments
from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


class FaceCollection:
    def __init__(self, rows):
        self.rows = rows
        self.count = len(rows)
        self.reads = []

    def item(self, index):
        self.reads.append(index)
        return self.rows[index]


class BodyFaceTests(unittest.TestCase):
    def setUp(self):
        self.root = Obj()
        self.entities = {}
        self.design = Obj(rootComponent=self.root, findEntityByToken=lambda token: self.entities.get(token, []))
        self.doc = Obj(design=self.design)

    def face(self, token, *, placement=None, area=2, x=1):
        face = Obj(entityToken=token, assemblyContext=placement, area=area, centroid=Obj(x=x, y=2, z=3),
                   geometry=Obj(objectType="adsk::core::Cylinder"))
        self.entities[token] = [face]
        return face

    def body(self, faces, placement=None):
        body = Obj(objectType="adsk::fusion::BRepBody", assemblyContext=placement,
                   parentComponent=self.root, faces=FaceCollection(faces))
        self.entities["body"] = [body]
        return body

    def read(self, offset=0):
        return list_body_faces(self.doc, "doc", "body", offset)

    def test_ordered_pages_skip_earlier_reads_and_empty_tail(self):
        body = self.body([self.face(f"face-{i}") for i in range(PAGE_SIZE + 2)])
        page = self.read()
        self.assertEqual(page["next_offset"], PAGE_SIZE)
        self.assertEqual(page["total"], PAGE_SIZE + 2)
        body.faces.reads.clear()
        tail = self.read(page["next_offset"])
        self.assertEqual(body.faces.reads, [PAGE_SIZE, PAGE_SIZE + 1])
        self.assertEqual(tail["items"][0], {"ref": {"document_id": "doc", "entity_token": f"face-{PAGE_SIZE}"},
                                          "surface_type": "Cylinder", "area_mm2": 200, "centroid_mm": [10, 20, 30]})
        self.assertIsNone(tail["next_offset"])
        self.assertEqual(self.read(PAGE_SIZE + 10)["items"], [])
        self.body([])
        self.assertEqual(self.read()["total"], 0)

    def test_body_placement_is_retained_for_native_faces(self):
        placement = Obj(sourceComponent=self.root)
        native = self.face("native")
        proxy = self.face("placed", placement=placement, x=12)
        native.nativeObject = None
        native.createForAssemblyContext = lambda context: proxy if context is placement else None
        self.body([native], placement)
        row = self.read()["items"][0]
        self.assertEqual(row["ref"]["entity_token"], "placed")
        self.assertEqual(row["centroid_mm"], [120, 20, 30])
        self.entities["placed"] = [proxy, native]
        self.assertIsNone(self.read()["items"][0]["ref"])
        native.createForAssemblyContext = lambda context: None
        row = self.read()["items"][0]
        self.assertEqual(row, {"ref": None, "surface_type": "Cylinder", "area_mm2": 200, "centroid_mm": None})
        native.createForAssemblyContext = lambda context: proxy
        del native.geometry
        del native.area
        row = self.read()["items"][0]
        self.assertEqual((row["surface_type"], row["area_mm2"]), ("Cylinder", 200))

    def test_incomplete_and_large_row_does_not_block_next_page(self):
        self.body([self.face("large-" + "面" * MAX_BYTES, x=float("inf")), self.face("good"), None])
        first = self.read()
        self.assertLessEqual(json_size(first), MAX_BYTES)
        self.assertEqual(first["items"][0], {"ref": None, "centroid_mm": None, "area_mm2": 200, "surface_type": "Cylinder"})
        self.assertEqual(first["items"][1]["ref"]["entity_token"], "good")
        self.assertEqual(first["items"][2], dict.fromkeys(("ref", "centroid_mm", "area_mm2", "surface_type")))
        self.body([self.face("face-" + str(i) + "面" * 400) for i in range(PAGE_SIZE)])
        first = self.read()
        self.assertLessEqual(json_size(first), MAX_BYTES)
        self.assertLess(first["next_offset"], PAGE_SIZE)
        following = self.read(first["next_offset"])
        self.assertTrue(following["items"][0]["ref"]["entity_token"].startswith(f"face-{first['next_offset']}"))

    def test_wrong_kind_stale_and_invalid_offsets(self):
        with self.assertRaisesRegex(InspectionError, "entity_stale"):
            self.read()
        self.entities["body"] = [Obj(objectType="Occurrence")]
        with self.assertRaisesRegex(InspectionError, "expected_body"):
            self.read()
        self.assertTrue(valid_face_arguments({"entity_token": "body", "offset": 0}))
        for offset in (True, -1, 2**53, 0.5):
            self.assertFalse(valid_face_arguments({"entity_token": "body", "offset": offset}))

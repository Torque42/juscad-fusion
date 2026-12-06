import unittest
from types import SimpleNamespace as Obj

from adapter.JusCADAdapter.body_edges import list_body_edges
from adapter.JusCADAdapter.body_faces import list_body_faces
from adapter.JusCADAdapter.body_topology import PAGE_SIZE, list_body_vertices, valid_topology_arguments
from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


class EntityCollection:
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
                   parentComponent=self.root, faces=EntityCollection(faces))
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
        self.assertTrue(valid_topology_arguments({"entity_token": "body", "offset": 0}))
        for offset in (True, -1, 2**53, 0.5):
            self.assertFalse(valid_topology_arguments({"entity_token": "body", "offset": offset}))


class BodyEdgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Obj()
        self.entities = {}
        self.design = Obj(rootComponent=self.root, findEntityByToken=lambda token: self.entities.get(token, []))
        self.doc = Obj(design=self.design)

    def body(self, edges, placement=None):
        body = Obj(objectType="BRepBody", assemblyContext=placement, parentComponent=self.root,
                   edges=EntityCollection(edges))
        self.entities["body"] = [body]
        return body

    def edge(self, token, *, kind="Circle3D", placement=None, x=1, z=2):
        start = Obj(x=x + 1, y=0, z=z)
        geometry = Obj(objectType=f"adsk::core::{kind}", radius=1, center=Obj(x=x, y=0, z=z))
        edge = Obj(assemblyContext=placement, entityToken=token, length=6.25, geometry=geometry,
                   startVertex=None, endVertex=None, evaluator=Obj(getEndPoints=lambda: (True, start, start)))
        self.entities[token] = [edge]
        return edge

    def read(self, offset=0):
        return list_body_edges(self.doc, "doc", "body", offset)

    def test_closed_circle_falls_back_to_edge_evaluator_and_exposes_center(self):
        a, b = self.edge("bottom", z=0), self.edge("top", z=2)
        self.body([a, b])
        page = self.read()
        self.assertEqual(page["items"][1], {"ref": {"document_id": "doc", "entity_token": "top"},
                                          "curve_type": "Circle3D", "length_mm": 62.5,
                                          "start_mm": [20, 0, 20], "end_mm": [20, 0, 20],
                                          "center_mm": [10, 0, 20], "radius_mm": 10})
        self.assertEqual(page["items"][0]["center_mm"], [10, 0, 0])

    def test_arc_uses_available_vertices_and_does_not_guess_missing_endpoint(self):
        edge = self.edge("arc", kind="Arc3D")
        edge.startVertex = Obj(geometry=Obj(x=1, y=2, z=3))
        edge.evaluator = None
        self.body([edge])
        item = self.read()["items"][0]
        self.assertEqual(item["start_mm"], [10, 20, 30])
        self.assertIsNone(item["end_mm"])
        self.assertEqual(item["center_mm"], [10, 0, 20])

    def test_placement_controls_ref_center_and_endpoints(self):
        placement = Obj(sourceComponent=self.root)
        native = self.edge("native")
        placed = self.edge("placed", placement=placement, x=11)
        native.nativeObject = None
        native.createForAssemblyContext = lambda context: placed
        self.body([native], placement)
        row = self.read()["items"][0]
        self.assertEqual(row["ref"]["entity_token"], "placed")
        self.assertEqual(row["center_mm"], [110, 0, 20])
        self.assertEqual(row["start_mm"], [120, 0, 20])
        placed.assemblyContext = Obj(sourceComponent=self.root, name="wrong placement")
        row = self.read()["items"][0]
        self.assertEqual(row["curve_type"], "Circle3D")
        self.assertEqual(row["radius_mm"], 10)
        self.assertTrue(all(row[key] is None for key in ("ref", "center_mm", "start_mm", "end_mm")))

    def test_edge_pages_remain_bounded_and_preserve_non_circular_rows(self):
        self.body([self.edge(f"edge-{i}" + "面" * 400, kind="Line3D") for i in range(PAGE_SIZE)])
        first = self.read()
        self.assertLessEqual(json_size(first), MAX_BYTES)
        self.assertLess(first["next_offset"], PAGE_SIZE)
        self.assertIsNone(first["items"][0]["center_mm"])
        self.assertIsNone(first["items"][0]["radius_mm"])
        following = self.read(first["next_offset"])
        self.assertTrue(following["items"][0]["ref"]["entity_token"].startswith(f"edge-{first['next_offset']}"))
        self.assertEqual(self.read(PAGE_SIZE + 1)["items"], [])

    def test_native_edge_supplies_only_invariant_shape_when_proxy_geometry_is_unavailable(self):
        placement = Obj(sourceComponent=self.root)
        native = self.edge("native", kind="Arc3D")
        native.createForAssemblyContext = lambda target: None
        source = Obj(nativeObject=native, assemblyContext=Obj(name="wrong occurrence"))
        self.body([source], placement)
        row = self.read()["items"][0]
        self.assertEqual((row["curve_type"], row["length_mm"], row["radius_mm"]), ("Arc3D", 62.5, 10))
        self.assertTrue(all(row[key] is None for key in ("ref", "center_mm", "start_mm", "end_mm")))

        source.assemblyContext = placement
        source.entityToken = "placed"
        self.entities["placed"] = [source]
        row = self.read()["items"][0]
        self.assertEqual(row["ref"]["entity_token"], "placed")
        self.assertEqual((row["curve_type"], row["length_mm"], row["radius_mm"]), ("Arc3D", 62.5, 10))
        self.assertTrue(all(row[key] is None for key in ("center_mm", "start_mm", "end_mm")))


class BodyVertexTests(unittest.TestCase):
    def setUp(self):
        self.root = Obj()
        self.entities = {}
        self.design = Obj(rootComponent=self.root, findEntityByToken=lambda token: self.entities.get(token, []))
        self.doc = Obj(design=self.design)

    def vertex(self, token, *, x=1, placement=None):
        vertex = Obj(entityToken=token, geometry=Obj(x=x, y=2, z=3), assemblyContext=placement)
        self.entities[token] = [vertex]
        return vertex

    def body(self, vertices, placement=None):
        body = Obj(objectType="BRepBody", assemblyContext=placement, parentComponent=self.root,
                   vertices=EntityCollection(vertices))
        self.entities["body"] = [body]
        return body

    def read(self, offset=0):
        return list_body_vertices(self.doc, "doc", "body", offset)

    def test_vertex_pages_preserve_order_and_do_not_read_earlier_vertices(self):
        body = self.body([self.vertex(f"vertex-{i}", x=i) for i in range(PAGE_SIZE + 1)])
        first = self.read()
        self.assertEqual((first["total"], first["next_offset"]), (PAGE_SIZE + 1, PAGE_SIZE))
        body.vertices.reads.clear()
        last = self.read(first["next_offset"])
        self.assertEqual(body.vertices.reads, [PAGE_SIZE])
        self.assertEqual(last["items"], [{"ref": {"document_id": "doc", "entity_token": f"vertex-{PAGE_SIZE}"},
                                         "position_mm": [10 * PAGE_SIZE, 20, 30]}])
        self.assertIsNone(last["next_offset"])

    def test_placement_controls_coordinates_and_reference_independently(self):
        placement = Obj(sourceComponent=self.root)
        native = self.vertex("native")
        placed = self.vertex("placed", x=7, placement=placement)
        native.nativeObject = None
        native.createForAssemblyContext = lambda context: placed
        self.body([native], placement)
        self.assertEqual(self.read()["items"][0], {"ref": {"document_id": "doc", "entity_token": "placed"},
                                                   "position_mm": [70, 20, 30]})
        self.entities["placed"].append(native)
        self.assertEqual(self.read()["items"][0], {"ref": None, "position_mm": [70, 20, 30]})
        self.entities["placed"] = [placed]
        placed.geometry.x = float("inf")
        self.assertEqual(self.read()["items"][0], {"ref": {"document_id": "doc", "entity_token": "placed"},
                                                   "position_mm": None})
        placed.assemblyContext = Obj(name="different placement")
        self.assertEqual(self.read()["items"][0], {"ref": None, "position_mm": None})

    def test_oversized_ref_preserves_coordinates_and_later_vertices(self):
        self.body([self.vertex("面" * MAX_BYTES), None, self.vertex("end", x=2)])
        page = self.read()
        self.assertLessEqual(json_size(page), MAX_BYTES)
        self.assertEqual(page["items"], [{"ref": None, "position_mm": [10, 20, 30]},
                                         {"ref": None, "position_mm": None},
                                         {"ref": {"document_id": "doc", "entity_token": "end"},
                                          "position_mm": [20, 20, 30]}])

    def test_root_body_with_inconsistent_vertex_context_does_not_expose_the_proxy(self):
        self.body([self.vertex("wrong", x=150, placement=Obj(name="unrelated occurrence")),
                   self.vertex("root", x=1)])
        first, second = self.read()["items"]
        self.assertEqual(first, {"ref": None, "position_mm": None})
        self.assertEqual(second, {"ref": {"document_id": "doc", "entity_token": "root"},
                                  "position_mm": [10, 20, 30]})

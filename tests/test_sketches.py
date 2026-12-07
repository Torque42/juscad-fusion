import sys
import unittest
from types import SimpleNamespace as Object
from unittest.mock import patch

from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size
from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.sketches import list_sketch_entities, list_sketches


class Collection:
    def __init__(self, *items):
        self.items = items
        self.count = len(items)

    def item(self, index):
        value = self.items[index]
        if isinstance(value, Exception):
            raise value
        return value


class NativePoint(Object):
    __eq__ = object.__eq__


def sketch(name, *, curves=0, texts=0, points=None, deferred=False, constrained=False, health=0, message=None):
    origin = object()
    return Object(name=name, sketchCurves=Object(count=curves), sketchTexts=Object(count=texts),
                  originPoint=origin, sketchPoints=Collection(*(points if points is not None else (origin,))),
                  isFullyConstrained=constrained, isComputeDeferred=deferred, healthState=health,
                  errorOrWarningMessage=message)


class SketchInventoryTests(unittest.TestCase):
    def setUp(self):
        fusion = Object(DesignTypes=Object(DirectDesignType=0), FeatureHealthStates=Object(
            HealthyFeatureHealthState=0, WarningFeatureHealthState=1, ErrorFeatureHealthState=2,
            SuppressedFeatureHealthState=3, RolledBackFeatureHealthState=4))
        stub = patch.dict(sys.modules, {"adsk": Object(fusion=fusion), "adsk.fusion": fusion})
        stub.start()
        self.addCleanup(stub.stop)

    def design(self, *sketches, direct=False):
        design = Object(designType=0 if direct else 1, timeline=Object(markerPosition=2, count=2))
        local = Object(name="Bracket", parentDesign=design, sketches=Collection(*sketches))
        linked = Object(name="Linked", parentDesign=object(), sketches=Collection(sketch("Linked sketch", curves=1)))
        design.allComponents = Collection(local, linked)
        return Object(name="Assembly", design=design)

    def test_distinguishes_native_constraint_health_and_missing_evidence(self):
        doc = self.design(sketch("Origin only", constrained=True), sketch("Point", points=(object(),)),
                          sketch("Text", texts=1), sketch("Solved", curves=1, constrained=True),
                          sketch("Deferred", curves=1, deferred=True), sketch("Inactive", health=4),
                          sketch("Warning", curves=1, health=1, message="Projected edge needs repair"),
                          sketch("Broken", curves=1, health=2, message="Missing reference"),
                          sketch("Unreadable flag", curves=1, constrained=0), RuntimeError("STALE"))
        doc.design.allComponents = Collection(*doc.design.allComponents.items, RuntimeError("STALE"))
        result = list_sketches(doc, "all", 0, "a")
        expected = {"Origin only": "empty", "Point": "underconstrained", "Text": "underconstrained",
                    "Solved": "fully_constrained", "Deferred": "deferred", "Inactive": "inactive",
                    "Warning": "underconstrained", "Broken": "unverified", "Unreadable flag": "unverified"}
        self.assertEqual({row["name"]: row["constraint_status"] for row in result["entries"]}, expected)
        self.assertEqual((result["total"], result["unreadable_components"], result["unreadable_sketches"]), (9, 1, 1))
        filtered = list_sketches(doc, "underconstrained", 2, "a")
        self.assertEqual(filtered["counts"], result["counts"])
        self.assertEqual(filtered["entries"], [dict(name="Warning", component_name="Bracket", health="warning",
                                                    constraint_status="underconstrained",
                                                    message="Projected edge needs repair", metadata_truncated=False)])

    def test_direct_design_reports_constraints_without_timeline_health(self):
        doc = self.design(sketch("Direct sketch", curves=1, health=None), direct=True)
        result = list_sketches(doc, "all", 0, "a")
        row, = result["entries"]
        self.assertEqual((row["constraint_status"], row["health"]), ("underconstrained", "no_timeline"))
        self.assertEqual(result["timeline_status"], "no_timeline")
        self.assertEqual(list_sketches(doc, "underconstrained", 1, "a")["timeline_status"], "no_timeline")

    def test_rolled_back_and_unreadable_timeline_coverage_are_explicit(self):
        doc = self.design()
        self.assertEqual(list_sketches(doc, "all", 0, "a")["timeline_status"], "at_end")
        doc.design.timeline.markerPosition = 1
        self.assertEqual(list_sketches(doc, "all", 0, "a")["timeline_status"], "rolled_back")
        doc.design.timeline = None
        self.assertEqual(list_sketches(doc, "all", 0, "a")["timeline_status"], "unavailable")

    def test_unicode_diagnostics_leave_room_for_a_lossless_continuation(self):
        doc = self.design(*(sketch(str(i), curves=1, health=1, message="𤭢" * 700) for i in range(123)))
        offset = 0
        names = []
        while offset is not None:
            result = list_sketches(doc, "all", offset, "a")
            self.assertLessEqual(json_size(result), MAX_BYTES)
            self.assertEqual(result["total"], 123)
            self.assertTrue(all(row["metadata_truncated"] and len(row["message"]) == 512 for row in result["entries"]))
            names.extend(row["name"] for row in result["entries"])
            offset = result["next_offset"]
            if offset is not None:
                self.assertGreater(len(result["entries"]), 0)
                self.assertEqual(offset, len(names))
        self.assertEqual(names, list(map(str, range(123))))

    def entity_design(self, *, deferred=False, extra_points=0):
        s = sketch("Layout", deferred=deferred)
        flags = dict(isFixed=False, isLinked=False, isReference=False, isFullyConstrained=False)
        start = NativePoint(objectType="adsk::fusion::SketchPoint", geometry=Object(x=1, y=2, z=0), **flags)
        end = NativePoint(objectType="adsk::fusion::SketchPoint", geometry=Object(x=3, y=2, z=0), **flags)
        line = Object(objectType="adsk::fusion::SketchLine", startSketchPoint=start, endSketchPoint=end,
                      isConstruction=True, **(flags | {"isFixed": True, "isFullyConstrained": True}))
        s.sketchCurves = Collection(line)
        s.sketchPoints = Collection(s.originPoint, start, end, *(start for _ in range(extra_points)))
        s.objectType = "adsk::fusion::Sketch"
        s.entityToken = "layout"
        doc = self.design(s)
        s.parentComponent = doc.design.allComponents.item(0)
        doc.design.findEntityByToken = lambda token: {"layout": [s], "line": [line]}.get(token, [])
        return doc, s

    def test_entity_page_keeps_curve_and_point_states_independent_and_excludes_origin(self):
        doc, _ = self.entity_design()
        legacy_row, = list_sketches(doc, "all", 0, "a")["entries"]
        self.assertNotIn("ref", legacy_row)
        row, = list_sketches(doc, "all", 0, "a", include_refs=True)["entries"]
        result = list_sketch_entities(doc, "a", row["ref"]["entity_token"], "all", 0)
        curve, first, second = result["entries"]
        self.assertEqual((curve["kind"], curve["constraint_status"], curve["construction"], curve["start_mm"]),
                         ("curve", "fully_constrained", True, [10, 20, 0]))
        self.assertEqual([r["constraint_status"] for r in (first, second)], ["underconstrained"] * 2)
        self.assertEqual([r["index"] for r in (first, second)], [1, 2])
        self.assertEqual(list_sketch_entities(doc, "a", "layout", "underconstrained", 1)["entries"], [second])
        with self.assertRaisesRegex(InspectionError, "expected_sketch"):
            list_sketch_entities(doc, "a", "line", "all", 0)

    def test_deferred_constraint_flags_are_unverified(self):
        doc, sketch_item = self.entity_design(deferred=True)
        result = list_sketch_entities(doc, "a", "layout", "all", 0)
        self.assertEqual(result["sketch"]["constraint_status"], "deferred")
        self.assertIs(result["compute_deferred"], True)
        self.assertEqual(result["counts"], {"unverified": 3, "fully_constrained": 0, "underconstrained": 0})
        self.assertEqual(list_sketch_entities(doc, "a", "layout", "underconstrained", 0)["entries"], [])
        del sketch_item.originPoint
        result = list_sketch_entities(doc, "a", "layout", "all", 0)
        self.assertEqual(result["unavailable_collections"], ["point"])
        self.assertEqual(result["total"], 1)
        sketch_item.healthState = 4
        result = list_sketch_entities(doc, "a", "layout", "all", 0)
        self.assertEqual(result["sketch"]["constraint_status"], "inactive")
        self.assertIs(result["compute_deferred"], True)

    def test_entity_continuation_crosses_geometry_kinds_without_losing_rows(self):
        doc, _ = self.entity_design(extra_points=100)
        first = list_sketch_entities(doc, "a", "layout", "all", 0)
        second = list_sketch_entities(doc, "a", "layout", "all", first["next_offset"])
        self.assertLessEqual(json_size(first), MAX_BYTES)
        self.assertEqual(first["total"], 103)
        self.assertEqual(second["counts"], first["counts"])
        self.assertIsNone(second["next_offset"])
        entries = first["entries"] + second["entries"]
        self.assertEqual([(r["kind"], r["index"]) for r in entries],
                         [("curve", 0)] + [("point", i) for i in range(1, 103)])

    def test_relationships_distinguish_curve_point_and_reference_dimensions(self):
        doc, sketch_item = self.entity_design()
        line = sketch_item.sketchCurves.item(0)
        start = line.startSketchPoint
        lookalike = NativePoint(**vars(start))
        lookalike.connectedEntities = None
        sketch_item.sketchPoints = Collection(sketch_item.originPoint, lookalike, start, line.endSketchPoint)
        line.geometricConstraints = Collection(Object(objectType="adsk::fusion::HorizontalConstraint"))
        line.sketchDimensions = Collection()
        start.connectedEntities = Collection(line, Object())
        start.sketchDimensions = Collection(
            Object(objectType="adsk::fusion::SketchLinearDimension", isDriving=True, value=2,
                   parameter=Object(name="d1", expression="width")),
            Object(objectType="adsk::fusion::SketchAngularDimension", isDriving=False, value=1.5707963267948966,
                   parameter=None))
        plain = list_sketch_entities(doc, "a", "layout", "all", 0)
        self.assertNotIn("relationships", plain["entries"][0])
        page = list_sketch_entities(doc, "a", "layout", "all", 0, include_relationships=True)
        curve, separate, point, _ = page["entries"]
        attachments = curve["relationships"]
        self.assertEqual(attachments["constraints"], {"total": 1, "items": ["HorizontalConstraint"]})
        self.assertEqual(attachments["dimensions"], {"total": 0, "items": []})
        endpoint = attachments["points"][0]
        self.assertEqual((endpoint["role"], endpoint["point_index"], endpoint["shared"]), ("start", point["index"], True))
        self.assertNotEqual(endpoint["point_index"], separate["index"])
        self.assertIsNone(separate["relationships"]["shared"])
        self.assertEqual(endpoint["dimensions"], point["relationships"]["dimensions"])
        self.assertEqual([(entry["driving"], entry["value"], entry["unit"], entry["parameter_name"])
                          for entry in endpoint["dimensions"]["items"]], [(True, 20, "mm", "d1"), (False, 90, "deg", None)])

    def test_relationship_lists_are_bounded_with_native_totals_preserved(self):
        doc, sketch_item = self.entity_design(extra_points=120)
        start = sketch_item.sketchCurves.item(0).startSketchPoint
        start.sketchDimensions = Collection(*(Object(objectType="adsk::fusion::SketchLinearDimension", isDriving=True,
            value=2, parameter=Object(name=f"d{i}", expression="齒" * (160 if i else 161))) for i in range(40)))
        first = list_sketch_entities(doc, "a", "layout", "all", 0, include_relationships=True)
        second = list_sketch_entities(doc, "a", "layout", "all", first["next_offset"], include_relationships=True)
        self.assertTrue(second["entries"])
        self.assertLessEqual(json_size(first), MAX_BYTES)
        dims = first["entries"][0]["relationships"]["points"][0]["dimensions"]
        self.assertEqual(dims["total"], 40)
        self.assertLess(len(dims["items"]), 40)
        self.assertTrue(dims["items"][0]["metadata_omitted"])
        self.assertIsNone(dims["items"][0]["expression"])

    def test_point_only_pages_skip_the_curve_point_identity_index(self):
        doc, _ = self.entity_design(extra_points=120)
        with patch("adapter.JusCADAdapter.sketches._point_key", side_effect=AssertionError("unused point index")):
            page = list_sketch_entities(doc, "a", "layout", "all", 101, include_relationships=True)
        self.assertEqual(len(page["entries"]), 22)
        self.assertTrue(all(row["kind"] == "point" and "relationships" in row for row in page["entries"]))

import sys
import unittest
from types import SimpleNamespace as Object
from unittest.mock import patch

from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size
from adapter.JusCADAdapter.sketches import list_sketches


class Collection:
    def __init__(self, *items):
        self.items = items
        self.count = len(items)

    def item(self, index):
        value = self.items[index]
        if isinstance(value, Exception):
            raise value
        return value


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
        result = list_sketches(doc, "all", 0)
        expected = {"Origin only": "empty", "Point": "underconstrained", "Text": "underconstrained",
                    "Solved": "fully_constrained", "Deferred": "deferred", "Inactive": "inactive",
                    "Warning": "underconstrained", "Broken": "unverified", "Unreadable flag": "unverified"}
        self.assertEqual({row["name"]: row["constraint_status"] for row in result["entries"]}, expected)
        self.assertEqual((result["total"], result["unreadable_components"], result["unreadable_sketches"]), (9, 1, 1))
        filtered = list_sketches(doc, "underconstrained", 2)
        self.assertEqual(filtered["counts"], result["counts"])
        self.assertEqual(filtered["entries"], [dict(name="Warning", component_name="Bracket", health="warning",
                                                    constraint_status="underconstrained",
                                                    message="Projected edge needs repair", metadata_truncated=False)])

    def test_direct_design_reports_constraints_without_timeline_health(self):
        doc = self.design(sketch("Direct sketch", curves=1, health=None), direct=True)
        result = list_sketches(doc, "all", 0)
        row, = result["entries"]
        self.assertEqual((row["constraint_status"], row["health"]), ("underconstrained", "no_timeline"))
        self.assertEqual(result["timeline_status"], "no_timeline")
        self.assertEqual(list_sketches(doc, "underconstrained", 1)["timeline_status"], "no_timeline")

    def test_rolled_back_and_unreadable_timeline_coverage_are_explicit(self):
        doc = self.design()
        self.assertEqual(list_sketches(doc, "all", 0)["timeline_status"], "at_end")
        doc.design.timeline.markerPosition = 1
        self.assertEqual(list_sketches(doc, "all", 0)["timeline_status"], "rolled_back")
        doc.design.timeline = None
        self.assertEqual(list_sketches(doc, "all", 0)["timeline_status"], "unavailable")

    def test_unicode_diagnostics_leave_room_for_a_lossless_continuation(self):
        doc = self.design(*(sketch(str(i), curves=1, health=1, message="𤭢" * 700) for i in range(123)))
        offset = 0
        names = []
        while offset is not None:
            result = list_sketches(doc, "all", offset)
            self.assertLessEqual(json_size(result), MAX_BYTES)
            self.assertEqual(result["total"], 123)
            self.assertTrue(all(row["metadata_truncated"] and len(row["message"]) == 512 for row in result["entries"]))
            names.extend(row["name"] for row in result["entries"])
            offset = result["next_offset"]
            if offset is not None:
                self.assertGreater(len(result["entries"]), 0)
                self.assertEqual(offset, len(names))
        self.assertEqual(names, list(map(str, range(123))))

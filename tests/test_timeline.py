import sys
import unittest
from types import SimpleNamespace as Object
from unittest.mock import patch

from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size
from adapter.JusCADAdapter.timeline import list_timeline


class Collection:
    def __init__(self, items):
        self.items = items
        self.count = len(items)

    def item(self, index):
        value = self.items[index]
        if isinstance(value, Exception):
            raise value
        return value


def feature(name, state, message=None):
    return Object(name=name, isGroup=False, healthState=state, errorOrWarningMessage=message,
                  entity=Object(objectType="adsk::fusion::Sketch"))


class TimelineTests(unittest.TestCase):
    def setUp(self):
        fusion = Object(
            DesignTypes=Object(DirectDesignType=0), TimelineGroup=Object(cast=lambda obj: obj),
            FeatureHealthStates=Object(HealthyFeatureHealthState=0, WarningFeatureHealthState=1,
                                       ErrorFeatureHealthState=2, SuppressedFeatureHealthState=3,
                                       RolledBackFeatureHealthState=4),
        )
        stub = patch.dict(sys.modules, {"adsk": Object(fusion=fusion), "adsk.fusion": fusion})
        stub.start()
        self.addCleanup(stub.stop)

    def test_filter_precedes_paging_in_native_order_across_collapsed_group(self):
        children = Collection([feature(str(i), 1, "Warning") for i in range(100)])
        children.isGroup = True
        doc = Object(name="Design", design=Object(designType=1, timeline=Collection([
            feature("Sketch", 0), children, feature("Cut", 2, "No profile"),
        ])))
        first = list_timeline(doc, "issues", 0)
        self.assertEqual((first["total"], first["warnings"], first["errors"]), (102, 100, 1))
        self.assertEqual(first["next_offset"], 100)
        self.assertEqual([(row["index"], row["group_index"]) for row in first["entries"]],
                         [(1, i) for i in range(100)])
        second = list_timeline(doc, "issues", first["next_offset"])
        self.assertEqual(second["entries"], [{"index": 2, "group_index": None, "name": "Cut",
                                             "type": "adsk::fusion::Sketch", "health": "error", "message": "No profile"}])
        self.assertIsNone(second["next_offset"])

    def test_empty_direct_and_unreadable_history_are_distinct(self):
        for design_type, timeline, expected in [(0, None, ("no_timeline", 0)),
                                                (1, None, ("unreadable", None)),
                                                (1, Collection([]), ("available", 0))]:
            with self.subTest(expected=expected):
                doc = Object(name="Design", design=Object(designType=design_type, timeline=timeline))
                result = list_timeline(doc, "all", 0)
                self.assertEqual((result["timeline_status"], result["total"]), expected)

    def test_collapsed_group_issues_offer_exact_feature_refs_on_opt_in(self):
        child = feature("Extrusion", 1, "Missing profile")
        child.entity = Object(objectType="adsk::fusion::ExtrudeFeature", entityToken="extrusion")
        group = Collection([feature("Sketch", 0), child])
        group.isGroup = True
        doc = Object(name="Design", design=Object(designType=1, timeline=Collection([group]),
                                                  findEntityByToken=lambda token: [child.entity] if token == "extrusion" else []))
        legacy, = list_timeline(doc, "issues", 0)["entries"]
        self.assertNotIn("ref", legacy)
        row, = list_timeline(doc, "issues", 0, ref_document_id="design")["entries"]
        self.assertEqual((row["index"], row["group_index"], row["ref"]),
                         (0, 1, {"document_id": "design", "entity_token": "extrusion"}))
        child.entity.objectType = "adsk::fusion::FilletFeature"
        previous, = list_timeline(doc, "issues", 0, ref_document_id="design")["entries"]
        self.assertNotIn("ref", previous)
        fillet, = list_timeline(doc, "issues", 0, ref_document_id="design",
                               feature_ref_types=("adsk::fusion::FilletFeature",))["entries"]
        self.assertEqual(fillet["ref"], row["ref"])

    def test_unknown_health_and_unreadable_group_are_reported(self):
        doc = Object(name="Design", design=Object(designType=1, timeline=Collection([
            Object(isGroup=True), RuntimeError("STALE"), feature("Snapshot", 5),
            feature("Suppressed", 3), feature("Rolled back", 4),
        ])))
        result = list_timeline(doc, "all", 0)
        self.assertEqual((result["unreadable_groups"], result["unknown_health"]), (1, 2))
        self.assertEqual([(row["index"], row["health"]) for row in result["entries"]],
                         [(1, "unknown"), (2, "unknown"), (3, "suppressed"), (4, "rolled_back")])
        issues = list_timeline(doc, "issues", 0)
        self.assertEqual((issues["unreadable_groups"], issues["unknown_health"], issues["entries"]), (1, 2, []))

    def test_large_unicode_message_fits_with_continuation_and_native_name(self):
        doc = Object(name="Design", design=Object(designType=1, timeline=Collection([
            feature("Relief", 1, "齒" * 20000), feature("Pad", 2, "No profile"),
        ])))
        first = list_timeline(doc, "issues", 0)
        self.assertLessEqual(json_size(first), MAX_BYTES)
        row = first["entries"][0]
        self.assertTrue(row["truncated"])
        self.assertEqual(row["name"], "Relief")
        if first["next_offset"] is not None:
            first = list_timeline(doc, "issues", first["next_offset"])
        self.assertEqual(first["entries"][-1]["name"], "Pad")
        self.assertIsNone(first["next_offset"])

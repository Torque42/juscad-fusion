import json
import math
import re
import sys
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from adapter.JusCADAdapter import motion
from adapter.JusCADAdapter import diagnostics
from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.result_budget import json_size, MAX_BYTES


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.value = Obj(slideValue=0.5)
        self.limits = Obj(isMinimumValueEnabled=True, minimumValue=-1, isMaximumValueEnabled=True, maximumValue=2)
        self.args = {"unit": "mm", "start": 0, "end": 15, "step": 6}
        self.doc = Obj(design=Obj(rootComponent=Obj(allOccurrences=[])))
        driver = patch.object(motion, "driver", return_value=(self.value, "slideValue", 10, self.limits))
        driver.start()
        self.addCleanup(driver.stop)
        patcher = patch.object(motion, "check_interference", side_effect=self.overlap)
        self.read = patcher.start()
        self.addCleanup(patcher.stop)

    def overlap(self, *args):
        pairs = []
        if self.value.slideValue >= 1:
            pairs = [{"first": {"body": "A", "path": None}, "second": {"body": "B", "path": "Part:1"},
                      "volume_mm3": self.value.slideValue}]
        return {"complete": True, "issues": [], "pairs": pairs, "omitted_pairs": 0, "omitted_issues": 0}

    def add_placement(self, path, *, x=lambda: 0, y_direction=lambda: 1):
        transform = Obj(asArray=lambda: [1, 0, 0, x(), 0, y_direction(), 0, 0, 0, 0, 1, 0, 0, 0, 0, 1])
        self.doc.design.rootComponent.allOccurrences.append(Obj(fullPathName=path, transform2=transform))

    def ordered(self, *positions):
        return motion.check_motion(self.doc, {"unit": "mm", "positions": list(positions)})

    def test_samples_restore_and_compare_to_original(self):
        with self.assertLogs(diagnostics.LOG, level="INFO") as log, diagnostics.tool_context("sample-call", "check_motion"):
            r = motion.check_motion(self.doc, self.args)
        events = [json.loads(record.getMessage()) for record in log.records]
        self.assertTrue(all(e["tool_call_id"] == "sample-call" for e in events))
        self.assertEqual([e["event"] for e in events], ["motion.baseline", "motion.restore", "motion.restoration_checked"])
        self.assertTrue(events[-1]["restored"])
        self.assertEqual([s["position"] for s in r["samples"]], [0, 6, 12, 15])
        self.assertEqual(r["baseline"]["position"], 5)
        self.assertEqual([len(s["pairs"]) for s in r["samples"]], [0, 0, 1, 1])
        self.assertTrue(r["restored"])
        self.assertEqual(self.value.slideValue, 0.5)
        self.assertEqual(motion.positions(2, -2, 3), [2, -1, -2])
        self.assertEqual(motion.positions(1, 1, 10), [1])

    def test_ranges_rejected_before_movement(self):
        for edit in ({"step": 0}, {"end": 21}, {"start": -11}, {"end": 101, "step": 1},
                     {"start": float("nan")}, {"step": True}):
            with self.subTest(edit=edit), self.assertRaises(InspectionError):
                motion.check_motion(self.doc, self.args | edit)
        self.assertEqual(self.value.slideValue, .5)
        self.read.assert_not_called()

    def test_finite_range_span_overflow_is_rejected(self):
        for step in (1, 10**308):
            with self.subTest(step=step), self.assertRaises(ValueError):
                motion.positions(-(10**308), 10**308, step)

    def test_ordered_samples_compare_placed_transforms_between_achieved_poses(self):
        self.add_placement("Frame:1")
        self.add_placement("Frame:1+Rack:1", x=lambda: self.value.slideValue)
        # A second placement changes orientation without a translation.
        self.add_placement("Frame:2+Rack:1", y_direction=lambda: -1 if self.value.slideValue > .5 else 1)
        result = self.ordered(5, 5, 12, 12, 7, 5)
        paths = ["Frame:1+Rack:1", "Frame:2+Rack:1"]
        self.assertEqual([s["position"] for s in result["samples"]], [5, 5, 12, 12, 7, 5])
        self.assertEqual([s["moved_placements"] for s in result["samples"]], [[], [], paths, [], paths[:1], paths])
        self.assertFalse(any(s["no_movement"] for s in result["samples"]))
        self.assertEqual([len(s["pairs"]) for s in result["samples"]], [0, 0, 1, 1, 0, 0])
        self.assertEqual(self.read.call_count, 5)
        self.assertTrue(result["restored"])
        self.assertEqual(self.value.slideValue, .5)

    def test_unchanged_placements_are_flagged_only_on_a_position_change(self):
        self.add_placement("Grounded:1")
        result = self.ordered(5, 8, 8, 5, 5)
        self.assertEqual([s["no_movement"] for s in result["samples"]], [False, True, False, True, False])
        for sample in result["samples"]:
            self.assertEqual((sample["moved_placements"], sample["omitted_moved_placements"]), ([], 0))

    def test_small_setpoint_changes_and_repeats_use_requested_positions(self):
        class RoundedSlider:
            slide_value = .5

            @property
            def slideValue(self):
                return self.slide_value

            @slideValue.setter
            def slideValue(self, value):
                self.slide_value = 1.000000075 if value == 1 else value

        driver = (RoundedSlider(), "slideValue", 10, self.limits)
        self.add_placement("Grounded:1")
        with patch.object(motion, "driver", return_value=driver):
            result = self.ordered(5.0000001, 5.0000001, 10, 10, 10.0000015, 10.0000015)
        self.assertAlmostEqual(result["samples"][2]["position"], 10.00000075, places=10)
        self.assertAlmostEqual(result["samples"][3]["position"], 10.00000075, places=10)
        self.assertEqual([s["no_movement"] for s in result["samples"]], [True, False, True, False, True, False])
        self.assertTrue(result["restored"])

    def test_only_the_first_setpoint_allows_starting_conversion_roundoff(self):
        near_start = math.nextafter(5, math.inf)
        self.add_placement("Grounded:1")
        result = self.ordered(near_start, 5)
        self.assertEqual([s["no_movement"] for s in result["samples"]], [False, True])

    def test_ordered_input_is_checked_before_any_geometry_read(self):
        for samples in ([], [True], [float("nan")], [float("inf")], [10**1000], [5] * 102, [5, 21, 5], [5, -11]):
            with self.subTest(samples=samples[:2]), self.assertRaises(InspectionError):
                self.ordered(*samples)
        with self.assertRaisesRegex(InspectionError, "ordered list"):
            motion.check_motion(self.doc, self.args | {"positions": [5]})
        self.assertEqual(self.value.slideValue, .5)
        self.read.assert_not_called()

    def test_failed_transform_read_restores_and_keeps_preceding_samples(self):
        def position():
            if self.value.slideValue == 1.2:
                raise RuntimeError("placement unavailable")
            return self.value.slideValue

        self.add_placement("Frame:1+Rack:1", x=position)
        result = self.ordered(7, 12, 7)
        self.assertTrue(result["restored"])
        self.assertEqual(result["failed_position"], 12)
        self.assertEqual(result["error"], "placement unavailable")
        sample, = result["samples"]
        self.assertEqual(sample["moved_placements"], ["Frame:1+Rack:1"])
        self.assertEqual(self.read.call_count, 2)

    def test_restoration_requires_root_placements_to_match(self):
        changed = False

        def position():
            nonlocal changed
            changed |= self.value.slideValue != .5
            return self.value.slideValue + int(changed)

        self.add_placement("Rack:1", x=position)
        result = self.ordered(7)
        self.assertFalse(result["restored"])
        self.assertEqual(self.value.slideValue, .5)

    def test_movement_omissions_are_scoped_to_the_sample_and_do_not_create_warnings(self):
        for index in range(100):
            self.add_placement(f"Frame:1+{'齒' * 100}{index}:1", x=lambda: self.value.slideValue)
        result = self.ordered(*([6, 5] * 50 + [5]))
        self.assertEqual(len(result["samples"]), 101)
        self.assertLessEqual(json_size(result), MAX_BYTES)
        for sample in result["samples"][:-1]:
            self.assertEqual(len(sample["moved_placements"]) + sample["omitted_moved_placements"], 100)
            self.assertFalse(sample["no_movement"])
        self.assertEqual(result["samples"][-1]["omitted_moved_placements"], 0)

    def test_collision_issues_and_moved_paths_share_detail_budget_across_samples(self):
        for index in range(150):
            self.add_placement(f"Frame:1+{'齒' * 100}{index}:1", x=lambda: self.value.slideValue)
        overlap = {"complete": False, "issues": ["Partial geometry"], "omitted_issues": 0, "omitted_pairs": 0,
                   "pairs": [{"first": {"body": "A", "path": None},
                              "second": {"body": "B", "path": "Frame:1"}, "volume_mm3": 1}]}
        self.read.side_effect = None
        self.read.return_value = overlap
        result = self.ordered(6, 5)
        self.assertLessEqual(json_size(result), MAX_BYTES)
        for row in [result["baseline"], *result["samples"]]:
            self.assertEqual(row["pairs"], overlap["pairs"])
            self.assertEqual(row["issues"], overlap["issues"])
        for sample in result["samples"]:
            self.assertTrue(sample["moved_placements"])
            self.assertGreater(sample["omitted_moved_placements"], 0)
            self.assertEqual(len(sample["moved_placements"]) + sample["omitted_moved_placements"], 150)

    def test_failed_read_retains_completed_samples_and_restores(self):
        def fail(doc, tokens):
            if self.value.slideValue > 1:
                raise RuntimeError("geometry unavailable")
            return self.overlap()
        self.read.side_effect = fail
        r = motion.check_motion(self.doc, self.args)
        self.assertTrue(r["restored"])
        self.assertEqual(r["failed_position"], 12)
        self.assertEqual(r["error"], "geometry unavailable")
        self.assertEqual(len(r["samples"]), 2)

    def test_unreached_position_is_never_measured_and_failed_restore_is_reported(self):
        class Clamped:
            def __init__(self):
                self.stored = .5
            @property
            def slideValue(self):
                return self.stored
            @slideValue.setter
            def slideValue(self, value):
                self.stored = 0
        with patch.object(motion, "driver", return_value=(Clamped(), "slideValue", 10, self.limits)):
            r = motion.check_motion(self.doc, self.args)
        self.assertFalse(r["restored"])
        self.assertEqual(r["failed_position"], 6)
        self.assertEqual(self.read.call_count, 2)

    def test_limits_on_evidence_never_erase_sample_coverage(self):
        overlap = self.overlap()
        overlap.update(complete=False, issues=["partial"], pairs=[{"first":{"body":"齒"*100,"path":None},
                        "second":{"body":"B","path":None}, "volume_mm3": 1}] * 70, omitted_pairs=4)
        self.read.side_effect = None
        self.read.return_value = overlap
        r = motion.check_motion(self.doc, self.args | {"start": 5, "end": 15, "step": .1})
        self.assertTrue(r["restored"])
        self.assertEqual(len(r["samples"]), 101)
        self.assertLessEqual(json_size(r), MAX_BYTES)
        for s in [r["baseline"], *r["samples"]]:
            self.assertFalse(s["complete"])
            self.assertEqual(len(s["pairs"]) + s["omitted_pairs"], 74)
            self.assertEqual(len(s["issues"]) + s["omitted_issues"], 1)


class PlacementTests(unittest.TestCase):
    def setUp(self):
        class Slider:
            jointType = 1
            slideLimits = Obj(isMinimumValueEnabled=False, isMaximumValueEnabled=False)

            def __init__(self):
                self.value = .5
                self.writes = []

            @property
            def slideValue(self):
                return self.value

            @slideValue.setter
            def slideValue(self, value):
                self.writes.append(value)
                self.value = value

        self.slider = Slider()
        fusion = Obj(JointTypes=Obj(SliderJointType=1, RevoluteJointType=2),
                     SliderJointMotion=Obj(cast=lambda value: value), RevoluteJointMotion=None)
        modules = patch.dict(sys.modules, {"adsk": Obj(fusion=fusion), "adsk.fusion": fusion})
        modules.start()
        self.addCleanup(modules.stop)
        interference = patch.object(motion, "check_interference", return_value={
            "pairs": [], "issues": [], "complete": True, "omitted_pairs": 0, "omitted_issues": 0})
        self.measure = interference.start()
        self.addCleanup(interference.stop)
        self.root = Obj(allOccurrences=[], allOccurrencesByComponent=Mock())
        self.owner = Obj()
        self.joint = Obj(objectType="adsk::fusion::AsBuiltJoint", isSuppressed=False, isLocked=False,
                         assemblyContext=None, parentComponent=self.owner, jointMotion=self.slider)
        self.resolve = Mock(return_value=[self.joint])
        self.doc = Obj(design=Obj(rootComponent=self.root, findEntityByToken=self.resolve))

    def set_placements(self, *paths):
        placements = [Obj(fullPathName=path, component=self.owner) for path in paths]
        self.root.allOccurrencesByComponent.return_value = Obj(count=len(placements), item=placements.__getitem__)
        return placements

    def sweep(self, placement):
        self.joint.assemblyContext = placement
        return motion.check_motion(self.doc, {"entity_token": "slider", "unit": "mm",
                                             "assembly_path": placement.fullPathName if placement else None,
                                             "start": 0, "end": 10, "step": 5})

    def assert_refused_before_motion(self, placement, reason):
        with patch.object(motion, "poses") as get_poses:
            with self.assertRaisesRegex(InspectionError, r"^Sweep did not start: .*" + reason):
                self.sweep(placement)
            get_poses.assert_not_called()
        self.assertEqual(self.slider.slideValue, .5)
        self.assertEqual(self.slider.writes, [])
        self.measure.assert_not_called()

    def test_refuses_all_repeated_as_built_placements(self):
        for paths in (("Slide:1", "Slide:2"),
                      ("Frame:1+Slide:1", "Frame:2+Slide:1")):
            for placement in self.set_placements(*paths):
                with self.subTest(placement=placement.fullPathName):
                    self.assert_refused_before_motion(
                        placement, re.escape(placement.fullPathName) + r".*Fusion may move a different copy")
        self.assertEqual(self.root.allOccurrencesByComponent.call_count, 4)
        self.root.allOccurrencesByComponent.assert_called_with(self.owner)

    def test_refuses_when_fusion_cannot_verify_the_unique_placement(self):
        path = "Frame:1+Slide:1"
        placement, = self.set_placements(path)
        reason = r"could not verify a unique placement.*" + re.escape(path)
        for unusable in (None, Obj(count=0), Obj(count=True), Obj(count=1),
                         Obj(count=1, item=lambda _: Obj(fullPathName="Frame:2+Slide:1"))):
            with self.subTest(unusable=unusable):
                self.root.allOccurrencesByComponent.return_value = unusable
                self.assert_refused_before_motion(placement, reason)
        self.root.allOccurrencesByComponent.side_effect = RuntimeError("SDK query failed")
        self.assert_refused_before_motion(placement, reason)

    def test_refuses_native_nested_definition_without_placed_joint_reference(self):
        self.assert_refused_before_motion(
            None, re.escape("Fusion could not verify a placement for this as-built joint. "
                            "Read list_joints again and use a placed joint reference.") + "$")

    def test_allows_unique_nested_as_built_joint(self):
        placement, = self.set_placements("Frame:1+Slide:1")
        self.assert_succeeds_and_restores(placement)
        self.root.allOccurrencesByComponent.assert_called_once_with(self.owner)

    def test_allows_as_built_joint_at_the_root(self):
        self.joint.parentComponent = self.root
        self.assert_succeeds_and_restores(None)
        self.root.allOccurrencesByComponent.assert_not_called()

    def test_allows_standard_joint_even_in_a_repeated_component(self):
        self.joint.objectType = "adsk::fusion::Joint"
        _, placement = self.set_placements("Frame:1+Slide:1", "Frame:2+Slide:1")
        self.assert_succeeds_and_restores(placement)
        self.root.allOccurrencesByComponent.assert_not_called()

    def assert_succeeds_and_restores(self, placement):
        result = self.sweep(placement)
        self.assertTrue(result["restored"])
        self.assertIsNone(result["error"])
        self.assertEqual([sample["position"] for sample in result["samples"]], [0, 5, 10])
        self.assertEqual(self.slider.writes, [0, .5, 1, .5])
        self.measure.assert_called()
        self.resolve.assert_called_once_with("slider")

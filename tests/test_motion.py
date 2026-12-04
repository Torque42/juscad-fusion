import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from adapter.JusCADAdapter import motion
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

    def test_samples_restore_and_compare_to_original(self):
        r = motion.check_motion(self.doc, self.args)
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

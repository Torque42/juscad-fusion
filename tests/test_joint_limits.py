import math
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from adapter.JusCADAdapter import joint_limits as edits
from adapter.JusCADAdapter.inspection import InspectionError


class LimitTests(unittest.TestCase):
    def setUp(self):
        self.limits = Obj(minimumValue=-1., maximumValue=3., restValue=.2,
                          isMinimumValueEnabled=True, isMaximumValueEnabled=False, isRestValueEnabled=True)
        self.motion = Obj(slideValue=1.2)
        self.doc = Obj(design=Obj(rootComponent=Obj(allOccurrences=[])))
        self.joint = Obj(assemblyContext=None)
        self.enter = patch.object(edits, "resolve_entity", return_value=self.joint)
        self.enter.start()
        self.addCleanup(self.enter.stop)
        drv = patch.object(edits, "driver", return_value=(self.motion, "slideValue", 10, self.limits))
        drv.start()
        self.addCleanup(drv.stop)
        self.args = {"entity_token":"joint", "assembly_path":None, "unit":"mm", "expected":{"minimum":-10,"maximum":None},
                     "minimum":"keep", "maximum":18}

    def test_edit_and_remove_preserve_other_settings(self):
        r = edits.set_joint_limits(self.doc, self.args)
        self.assertEqual((r["status"], r["after"], r["position"]), ("applied", {"minimum":-10, "maximum":18}, 12))
        r = edits.set_joint_limits(self.doc, self.args | {"expected":r["after"], "maximum":"remove"})
        self.assertEqual(r["after"], self.args["expected"])
        self.assertEqual((self.limits.maximumValue, self.limits.restValue, self.motion.slideValue), (1.8, .2, 1.2))

    def test_rejections_do_not_write(self):
        for change in ({"maximum":8}, {"minimum":20, "maximum":10}, {"maximum":float("nan")},
                       {"expected":{"maximum":2,"minimum":-10}}, {"maximum":True}, {"maximum":"keep"}):
            with self.subTest(change=change), patch.object(edits, "apply") as apply, self.assertRaises(InspectionError):
                try:
                    edits.set_joint_limits(self.doc, self.args | change)
                finally:
                    apply.assert_not_called()

    def test_fusion_resetting_position_after_a_limit_write(self):
        write = edits.apply

        def apply_and_reset(limits, state, fields):
            write(limits, state, fields)
            self.motion.slideValue = 0

        with patch.object(edits, "apply", side_effect=apply_and_reset):
            result = edits.set_joint_limits(self.doc, self.args)
        self.assertEqual(result["status"], "applied")
        self.assertAlmostEqual(self.motion.slideValue, 1.2)

    def test_coupled_hinge_flags_restore_single_bound_and_allow_explicit_range(self):
        class CoupledLimits:
            minimumValue = maximumValue = restValue = 0.
            isRestValueEnabled = False
            enabled = False

            @property
            def isMinimumValueEnabled(self):
                return self.enabled

            @isMinimumValueEnabled.setter
            def isMinimumValueEnabled(self, value):
                self.enabled = value

            isMaximumValueEnabled = isMinimumValueEnabled

        limits = CoupledLimits()
        args = self.args | {"unit": "deg", "expected": {"minimum": None, "maximum": None}, "maximum": 60}
        with patch.object(edits, "driver", return_value=(Obj(rotationValue=0.), "rotationValue", 180 / math.pi, limits)):
            original = edits.snapshot(limits)
            result = edits.set_joint_limits(self.doc, args)
            self.assertEqual(result["status"], "restored")
            self.assertIn("opposite hinge bound", result["reason"])
            self.assertEqual(edits.snapshot(limits), original)
            result = edits.set_joint_limits(self.doc, args | {"minimum": -15})
            self.assertEqual(result["status"], "applied")
            self.assertAlmostEqual(result["after"]["minimum"], -15)
            self.assertAlmostEqual(result["after"]["maximum"], 60)

    def test_partial_failure_restores_disabled_value_and_flags(self):
        original = edits.snapshot(self.limits)
        real = edits.apply
        def partial(limits, state, fields):
            if fields == edits.FIELDS:
                return real(limits, state, fields)
            limits.maximumValue = 1.8
            limits.isMaximumValueEnabled = True
            raise RuntimeError("write failed")
        with patch.object(edits, "apply", side_effect=partial):
            r = edits.set_joint_limits(self.doc, self.args)
        self.assertEqual(r["status"], "restored")
        self.assertEqual(edits.snapshot(self.limits), original)

    def test_pose_mismatch_requires_inspection_even_if_limits_restore(self):
        with patch.object(edits, "poses", side_effect=[{"A":[0]}, {"A":[1]}, {"A":[1]}]):
            r = edits.set_joint_limits(self.doc, self.args)
        self.assertEqual((r["status"],r["after"]), ("inspection_required", None))

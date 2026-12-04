"""Adapter behavior for numeric edits and interrupted warning decisions."""

import importlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch


class Parameter:
    name = "width"
    isValid = True
    valueType = 0
    unit = ""
    expression = "pitch * 2"

    @property
    def value(self):
        return {"pitch * 2": 8, "7": 7, "5": 5}[self.expression]


class ParameterEditTests(unittest.TestCase):
    def setUp(self):
        fusion = SimpleNamespace(FeatureHealthStates=SimpleNamespace(WarningFeatureHealthState=1, ErrorFeatureHealthState=2),
                                 ParameterValueTypes=SimpleNamespace(NumericParameterValueType=0))
        adsk = SimpleNamespace(fusion=fusion)
        with patch.dict(sys.modules, {"adsk": adsk, "adsk.fusion": fusion}):
            self.edits = importlib.import_module("adapter.JusCADAdapter.parameter_edits")
        patcher = patch.object(self.edits, "adsk", adsk)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.parameter = Parameter()
        self.feature = SimpleNamespace(name="Cut", healthState=0, errorOrWarningMessage="")
        self.design = SimpleNamespace(allParameters=SimpleNamespace(itemByName=lambda n: self.parameter),
                                      timeline=[self.feature], unitsManager=None, computeAll=lambda: True)
        self.doc = SimpleNamespace(design=self.design)

    def apply(self, compute):
        self.design.computeAll = compute
        return self.edits.start_edit(self.doc, {"name": "width", "expected_expression": "pitch * 2", "expression": "7"})

    def test_unchanged_warning_allows_edit(self):
        self.feature.healthState = 1
        self.feature.errorOrWarningMessage = "Existing warning"
        result, pending = self.apply(lambda: True)
        self.assertEqual(result["status"], "applied")
        self.assertIsNone(pending)

    def test_warning_worsening_to_error_restores_previous_warning_and_formula(self):
        self.feature.healthState = 1
        def rebuild():
            self.feature.healthState = 2 if self.parameter.expression == "7" else 1
            return True
        result, pending = self.apply(rebuild)
        self.assertIsNone(pending)
        self.assertEqual(result["issues"][0]["severity"], "error")
        self.assertEqual(result["status"], "restored")
        self.assertEqual(result["current"]["expression"], "pitch * 2")

    def test_failed_compute_attempts_verified_restoration(self):
        outcomes = iter([False, True])
        result, _ = self.apply(lambda: next(outcomes))
        self.assertEqual(result["status"], "restored")
        result, _ = self.apply(lambda: False)
        self.assertEqual(result["status"], "restoration_failed")

    def test_restoration_requires_recovered_feature_health(self):
        def rebuild():
            self.feature.healthState = 2
            self.feature.errorOrWarningMessage = "Missing profile"
            return True
        result, _ = self.apply(rebuild)
        self.assertEqual(result["status"], "restoration_failed")
        self.assertIn("Cut", result["restoration_error"])

    def test_keep_restore_and_cancel_preserve_intervening_expression(self):
        for action in ("keep", "restore", "cancel"):
            with self.subTest(action=action):
                self.parameter.expression = "pitch * 2"
                self.feature.healthState = 0
                def rebuild():
                    self.feature.healthState = 1
                    return True
                result, edit = self.apply(rebuild)
                self.assertEqual(result["status"], "warning_pending")
                self.parameter.expression = "5"
                result = edit.resolve(action, "SelectCommand")
                self.assertEqual(result["status"], "parameter_changed")
                self.assertEqual(self.parameter.expression, "5")

    def test_active_command_defers_restoration(self):
        def rebuild():
            self.feature.healthState = int(self.parameter.expression == "7")
            return True
        _, edit = self.apply(rebuild)
        result = edit.resolve("cancel", "SketchLine")
        self.assertEqual(result["reason"], "fusion_command_active")
        self.assertEqual(self.parameter.expression, "7")
        self.assertEqual(edit.resolve("cancel", "SelectCommand")["status"], "restored")

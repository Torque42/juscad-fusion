import unittest
from types import SimpleNamespace as Obj

from adapter.JusCADAdapter.component_visibility import set_component_visibility, valid_arguments
from adapter.JusCADAdapter.inspection import InspectionError


class Occurrence:
    def __init__(self, path):
        self.fullPathName = path
        self.isValid = True
        self.light = True
        self.context_visible = True
        self.reported_visible = None
        self.writes = 0
        self.after_write = None

    @property
    def isVisible(self):
        if self.reported_visible is not None:
            return self.reported_visible
        return self.light and self.context_visible

    @property
    def isLightBulbOn(self):
        return self.light

    @isLightBulbOn.setter
    def isLightBulbOn(self, value):
        self.writes += 1
        self.light = value
        if self.after_write is not None:
            self.after_write()


class VisibilityTests(unittest.TestCase):
    def setUp(self):
        self.first = Occurrence("Cover:1")
        self.second = Occurrence("Cover:2")
        self.nested = Occurrence("Cover:1+Screw:1")
        self.placements = [self.first, self.second]
        self.entities = {"target": [self.first], "nested": [self.nested], "ambiguous": self.placements}
        self.doc = Obj(isActive=True, design=Obj(rootComponent=Obj(occurrences=self.placements),
                                               findEntityByToken=lambda key: self.entities.get(key, [])))
        self.ui = Obj(activeCommand="SelectCommand")

    def set_visibility(self, visible, token="target"):
        return set_component_visibility(self.doc, self.ui, {"entity_token": token, "visible": visible})

    def test_hide_show_and_noop_preserve_other_placement(self):
        self.assertEqual(self.set_visibility(False), {"status": "changed", "occurrence_path": "Cover:1",
                                                      "light_bulb_on": False, "visible": False})
        self.assertEqual(self.set_visibility(False)["status"], "already_set")
        self.assertEqual(self.set_visibility(True)["status"], "changed")
        self.assertTrue(self.first.isVisible)
        self.assertTrue(self.second.isVisible)
        self.assertEqual((self.first.writes, self.second.writes), (2, 0))

    def test_effective_visibility_is_separate_from_light_bulb(self):
        self.first.light = self.first.context_visible = False
        result = self.set_visibility(True)
        self.assertTrue(result["light_bulb_on"])
        self.assertFalse(result["visible"])
        self.assertEqual(result["status"], "changed")

    def test_stale_nested_ambiguous_or_wrong_context_does_not_write(self):
        for token in ("nested", "ambiguous", "stale"):
            with self.subTest(token=token), self.assertRaisesRegex(InspectionError, "did not start"):
                self.set_visibility(False, token)
        self.doc.isActive = False
        with self.assertRaisesRegex(InspectionError, "activate the target design"):
            self.set_visibility(False)
        self.doc.isActive = True
        self.ui.activeCommand = "Extrude"
        with self.assertRaisesRegex(InspectionError, "finish the current Fusion command"):
            self.set_visibility(False)
        self.assertEqual(self.first.writes, 0)

    def test_never_confirms_change_when_target_or_sibling_readback_differs(self):
        self.first.after_write = lambda: setattr(self.first, "light", True)
        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
            self.set_visibility(False)
        self.first.after_write = lambda: setattr(self.second, "light", False)
        with self.assertRaisesRegex(RuntimeError, "other component placements"):
            self.set_visibility(False)

    def test_rejects_an_effectively_visible_placement_with_the_light_off(self):
        self.first.light = False
        self.first.reported_visible = True
        with self.assertRaisesRegex(InspectionError, "inconsistent component visibility"):
            self.set_visibility(False)
        self.assertEqual(self.first.writes, 0)
        self.first.light = True
        with self.assertRaisesRegex(ValueError, "inconsistent component visibility"):
            self.set_visibility(False)

    def test_same_path_replacement_cannot_verify_the_original_write(self):
        replacement = Occurrence(self.first.fullPathName)
        replacement.light = False

        def replace():
            self.first.isValid = False
            self.placements[0] = replacement
            self.entities["target"] = [replacement]

        self.first.after_write = replace
        with self.assertRaisesRegex(RuntimeError, "original component placement"):
            self.set_visibility(False)

    def test_wire_arguments_require_exact_keys_and_boolean(self):
        args = {"entity_token": "target", "visible": False}
        self.assertTrue(valid_arguments(args))
        for invalid in ({}, args | {"visible": 0}, args | {"visible": None},
                        args | {"entity_token": " "}, args | {"extra": 1}):
            with self.subTest(invalid=invalid):
                self.assertFalse(valid_arguments(invalid))

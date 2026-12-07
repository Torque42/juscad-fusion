import unittest
from types import SimpleNamespace as Obj

from adapter.JusCADAdapter.component_isolation import set_component_isolation, valid_arguments
from adapter.JusCADAdapter.inspection import InspectionError


class Placement:
    def __init__(self, name, token, *, visible=True):
        self.fullPathName = name
        self.entityToken = token
        self.isValid = True
        self.isVisible = visible
        self.isolated = False
        self.writes = []
        self.on_write = None

    @property
    def isIsolated(self):
        return self.isolated

    @isIsolated.setter
    def isIsolated(self, value):
        self.isolated = value
        self.writes.append(value)
        if self.on_write:
            self.on_write()


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.first = Placement("Cover:1", "first")
        self.nested = Placement("Cover:1+Fastener:1", "nested")
        self.hidden = Placement("Cover:2", "hidden", visible=False)
        self.placements = [self.first, self.nested, self.hidden]
        self.entities = {o.entityToken: [o] for o in self.placements}
        self.doc = Obj(isActive=True, design=Obj(rootComponent=Obj(allOccurrences=self.placements),
                                               findEntityByToken=lambda token: self.entities.get(token, [])))
        self.ui = Obj(activeCommand="SelectCommand")

    def apply(self, token=None):
        return set_component_isolation(self.doc, self.ui, {"entity_token": token})

    def test_enter_exact_nested_occurrence_and_exit_without_selection(self):
        self.assertEqual(self.apply(), {"status": "not_isolated", "occurrence_path": None})
        self.assertEqual(self.apply("nested"), {"status": "isolated", "occurrence_path": self.nested.fullPathName})
        self.assertEqual(self.apply("nested")["status"], "already_isolated")
        self.assertEqual(self.apply(), {"status": "exited", "occurrence_path": self.nested.fullPathName})
        self.assertEqual(self.nested.writes, [True, False])
        self.assertEqual(self.first.writes + self.hidden.writes, [])
        self.assertFalse(self.hidden.isVisible)

    def test_manual_isolation_requires_exit_before_isolating_another_placement(self):
        self.first.isolated = True
        with self.assertRaisesRegex(InspectionError, "Cover:1 is already isolated"):
            self.apply("nested")
        self.assertEqual(self.nested.writes, [])
        self.assertEqual(self.apply(), {"status": "exited", "occurrence_path": "Cover:1"})
        self.assertEqual(self.first.writes, [False])

    def test_hidden_ambiguity_and_wrong_context_never_write(self):
        for token, error in (("hidden", "Show the placement"), ("stale", "entity_stale")):
            with self.subTest(token=token), self.assertRaisesRegex(InspectionError, error):
                self.apply(token)
        self.doc.isActive = False
        with self.assertRaisesRegex(InspectionError, "activate the target"):
            self.apply("first")
        self.doc.isActive = True
        self.ui.activeCommand = "Extrude"
        with self.assertRaisesRegex(InspectionError, "finish the current Fusion command"):
            self.apply("first")
        self.assertFalse(any(occ.writes for occ in self.placements))

    def test_multiple_native_isolations_or_unreadable_state_do_not_write(self):
        self.first.isolated = self.nested.isolated = True
        with self.assertRaisesRegex(InspectionError, "multiple isolated placements"):
            self.apply()
        self.nested.isolated = None
        with self.assertRaisesRegex(InspectionError, "complete isolation state"):
            self.apply()
        self.assertFalse(any(occ.writes for occ in self.placements))

    def test_unverified_native_readback_cannot_report_success(self):
        self.first.on_write = lambda: setattr(self.first, "isolated", False)
        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
            self.apply("first")

        self.first.isolated = True
        self.first.on_write = lambda: setattr(self.nested, "isolated", True)
        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
            self.apply()

    def test_adapter_arguments_distinguish_clear_from_missing_reference(self):
        self.assertTrue(valid_arguments({"entity_token": None}))
        self.assertTrue(valid_arguments({"entity_token": "first"}))
        for invalid in ({}, {"entity_token": False}, {"entity_token": " "},
                        {"entity_token": None, "other": "key"}):
            with self.subTest(invalid=invalid):
                self.assertFalse(valid_arguments(invalid))

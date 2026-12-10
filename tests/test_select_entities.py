import unittest
from types import SimpleNamespace as Obj

from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.select_entities import ActivationRequired, select_entities, selection_document


class Picks:
    def __init__(self, values):
        self.values = values
        self.refuse = set()
        self.clears = 0
        self.on_add = lambda: None
        self.on_remove = lambda: None

    @property
    def count(self):
        return len(self.values)

    def item(self, index):
        return Obj(entity=self.values[index])

    def clear(self):
        self.clears += 1
        self.values.clear()
        return True

    def add(self, entity):
        if entity.name in self.refuse:
            return False
        self.values.append(entity)
        self.on_add()
        return True

    def removeByEntity(self, entity):
        if entity not in self.values:
            return False
        self.values.remove(entity)
        self.on_remove()
        return True


class SelectionEditTests(unittest.TestCase):
    def setUp(self):
        self.by_id = {k: Obj(name=k, entityToken=k, objectType="Occurrence") for k in "abcd"}
        self.picks = Picks([self.by_id["a"], self.by_id["b"]])
        self.doc = Obj(isActive=True, name="assy",
                       design=Obj(findEntityByToken=lambda k: [self.by_id[k]] if k in self.by_id else []))
        self.ui = Obj(activeCommand="SelectCommand", activeSelections=self.picks)

    def select(self, *tokens, append=False):
        return select_entities(self.doc, "assy", self.ui, tokens, append=append)

    def test_selection_document_waits_for_confirmation_and_verifies_activation(self):
        self.doc.isActive = False
        calls = []
        self.doc.activate = lambda: calls.append("activate")
        resolve = lambda: self.doc
        with self.assertRaisesRegex(ActivationRequired, "target_inactive"):
            selection_document(resolve, self.ui, activate=False)
        self.assertEqual(calls, [])
        self.ui.activeCommand = "Extrude"
        with self.assertRaisesRegex(ActivationRequired, "fusion_command_active"):
            selection_document(resolve, self.ui, activate=True)
        self.assertEqual(calls, [])
        self.ui.activeCommand = "SelectCommand"
        with self.assertRaisesRegex(ActivationRequired, "activation_failed"):
            selection_document(resolve, self.ui, activate=True)
        self.assertEqual(calls, ["activate"])
        self.doc.activate = lambda: setattr(self.doc, "isActive", True)
        self.assertIs(selection_document(resolve, self.ui, activate=True), self.doc)
        self.assertIs(selection_document(resolve, self.ui, activate=False), self.doc)

    def test_append_preserves_existing_order_and_skips_existing_entities(self):
        self.select(append=True)
        result = self.select("b", "d", "c", append=True)
        self.assertEqual(result["status"], "applied")
        self.assertEqual([item["label"] for item in result["items"]], ["a", "b", "d", "c"])
        self.assertEqual(self.picks.clears, 0)

    def test_append_resolves_all_targets_and_restores_on_partial_failure(self):
        with self.assertRaises(InspectionError):
            self.select("c", "missing", append=True)
        self.assertEqual(self.picks.values, [self.by_id["a"], self.by_id["b"]])
        self.assertEqual(self.picks.clears, 0)
        self.picks.refuse.update(("d", "a"))
        result = self.select("c", "d", append=True)
        self.assertEqual(result["status"], "restored")
        self.assertEqual([item["label"] for item in result["items"]], ["a", "b"])
        self.assertEqual(self.picks.clears, 0)

    def test_append_stops_if_fusion_changes_context(self):
        self.picks.on_add = lambda: setattr(self.doc, "isActive", False)
        with self.assertRaisesRegex(InspectionError, "context changed"):
            self.select("c", "d", append=True)
        self.assertEqual(self.picks.values, [self.by_id[k] for k in "abc"])
        self.assertEqual(self.picks.clears, 0)

    def test_append_rollback_preserves_original_entities_after_reorder(self):
        fifth = Obj(name="e", entityToken="e", objectType="Occurrence")
        self.by_id["e"] = fifth
        self.picks.refuse.add("e")
        self.picks.on_remove = self.picks.values.reverse
        result = self.select("c", "d", "e", append=True)
        self.assertIn(result["status"], ("restored", "partially_restored"))
        self.assertCountEqual(self.picks.values, [self.by_id["a"], self.by_id["b"]])
        self.assertEqual(self.picks.clears, 0)

    def test_partial_failure_restores_previous_order_and_reports_actuals(self):
        self.picks.refuse.add("d")
        result = self.select("c", "d")
        self.assertEqual(result["status"], "restored")
        self.assertEqual([item["label"] for item in result["items"]], ["a", "b"])

    def test_restore_continues_after_one_old_item_is_refused(self):
        self.picks.refuse.update(("d", "a"))
        result = self.select("c", "d")
        self.assertEqual(result["status"], "partially_restored")
        self.assertEqual([item["label"] for item in result["items"]], ["b"])

    def test_stale_duplicate_or_nonordinary_selection_never_clears(self):
        for refs in [("c", "missing"), ("c", "c")]:
            with self.assertRaises(InspectionError):
                self.select(*refs)
        self.ui.activeCommand = "Extrude"
        with self.assertRaises(InspectionError):
            self.select()
        self.assertEqual(self.picks.clears, 0)

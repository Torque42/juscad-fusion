import unittest
from types import SimpleNamespace as Obj

from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.select_entities import select_entities


class Picks:
    def __init__(self, values):
        self.values = values
        self.refuse = set()
        self.clears = 0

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
        return True


class SelectionEditTests(unittest.TestCase):
    def setUp(self):
        self.by_id = {k: Obj(name=k, entityToken=k, objectType="Occurrence") for k in "abcd"}
        self.picks = Picks([self.by_id["a"], self.by_id["b"]])
        self.doc = Obj(isActive=True, name="assy",
                       design=Obj(findEntityByToken=lambda k: [self.by_id[k]] if k in self.by_id else []))
        self.ui = Obj(activeCommand="SelectCommand", activeSelections=self.picks)

    def select(self, *tokens):
        return select_entities(self.doc, "assy", self.ui, tokens)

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

"""Ordered selection snapshots and the exact UTF-8 result boundary."""

import unittest
from types import SimpleNamespace

from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size
from adapter.JusCADAdapter.selection import read_selection


def select(*entities):
    picks = SimpleNamespace(count=len(entities), item=lambda i: SimpleNamespace(entity=entities[i]))
    return read_selection("a", "齒輪", picks)


class SelectionTests(unittest.TestCase):
    def test_mixed_order_optional_fields_and_proxy_tokens(self):
        class Transient:
            objectType = "adsk::fusion::BRepFace"

            @property
            def entityToken(self):
                raise RuntimeError("transient")

        occ = SimpleNamespace(objectType="Occurrence", fullPathName="Assy:1+Gear:2", name="Gear:2",
                              entityToken="placed", nativeObject=SimpleNamespace(entityToken="wrong"))
        body = SimpleNamespace(objectType="BRepBody", name="歯車", entityToken=None)
        items = select(occ, Transient(), body)["items"]
        self.assertEqual(items, [
            {"type": "Occurrence", "label": occ.fullPathName, "ref": {"document_id": "a", "entity_token": "placed"}},
            {"type": "adsk::fusion::BRepFace", "label": None, "ref": None},
            {"type": "BRepBody", "label": body.name, "ref": None},
        ])

    def test_boundary_includes_whole_entries_and_preserves_prefix(self):
        entity = SimpleNamespace(objectType="T", entityToken="é", name='齒"')
        entity.name += "x" * (MAX_BYTES - json_size(select(entity)))
        self.assertEqual(json_size(select(entity)), MAX_BYTES)
        entity.name += "x"
        oversized = select(entity, SimpleNamespace(objectType="Fits"))
        self.assertEqual((oversized["items"], oversized["total"], oversized["omitted"]), ([], 2, 2))
        self.assertLess(json_size(oversized), MAX_BYTES)

    def test_large_selection_counts_without_reading_omitted_tail(self):
        visited = []
        def item(index):
            visited.append(index)
            entity = SimpleNamespace(objectType="Body", name=str(index), entityToken="é" * 500)
            return SimpleNamespace(entity=entity)
        result = read_selection("d", "Design", SimpleNamespace(count=25000, item=item))
        included = len(result["items"])
        self.assertGreater(included, 0)
        self.assertEqual(result["omitted"], 25000 - included)
        self.assertEqual(visited, list(range(included + 1)))
        self.assertEqual([entry["label"] for entry in result["items"]], list(map(str, range(included))))
        self.assertLessEqual(json_size(result), MAX_BYTES)

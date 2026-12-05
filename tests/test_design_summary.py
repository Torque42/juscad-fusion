"""Assembly identity, wire references and UTF-8 boundaries without a running Fusion install."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from adapter.JusCADAdapter.design_summary import design_summary


class Collection(list):
    @property
    def count(self):
        return len(self)


class Component:
    def __init__(self, name, key):
        self.name = name
        self.id = key
        self.occurrences = Collection()
        self.bRepBodies = Collection()


def occurrence(component, path, children=()):
    return SimpleNamespace(component=component, fullPathName=path, entityToken="occ:" + path,
                           childOccurrences=Collection(children), bRepBodies=Collection())


def document():
    root = Component("Root", "root")
    design = SimpleNamespace(rootComponent=root, unitsManager=SimpleNamespace(defaultLengthUnits="in"))
    return SimpleNamespace(name="Gear", design=design)


def size(result):
    return len(json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode())


class SummaryTests(unittest.TestCase):
    def test_nested_identity_and_colliding_linked_ids(self):
        doc = document()
        bolt = Component("Bolt", "copied-id")
        other = Component("Bolt", "copied-id")
        parent = Component("Lid", "lid")
        nested = occurrence(bolt, "Lid:1+Bolt:1")
        doc.design.rootComponent.occurrences.extend([
            occurrence(bolt, "Bolt:1"), occurrence(other, "Bolt (copy):1"),
            occurrence(bolt, "Bolt:2"), occurrence(parent, "Lid:1", [nested])])
        nested.bRepBodies.append(SimpleNamespace(name="Sheet", entityToken="sheet proxy", isSolid=False))
        doc.design.rootComponent.bRepBodies.append(SimpleNamespace(name="Root body", entityToken="root", isSolid=True))
        result = design_summary(doc, "a")
        self.assertEqual(result["length_unit"], "in")
        self.assertEqual([(g["parent_path"], g["component_name"], g["count"]) for g in result["groups"]],
                         [(None, "Bolt", 2), (None, "Bolt", 1), (None, "Lid", 1), ("Lid:1", "Bolt", 1)])
        self.assertEqual(result["bodies"], [
            {"name": "Root body", "parent_path": None, "kind": "solid", "ref": {"document_id": "a", "entity_token": "root"}},
            {"name": "Sheet", "parent_path": nested.fullPathName, "kind": "surface",
             "ref": {"document_id": "a", "entity_token": "sheet proxy"}}])

    def test_exact_utf8_wire_boundary(self):
        doc = document()
        part = Component("⚙️", "part")
        occ = occurrence(part, "歯車:1")
        doc.design.rootComponent.occurrences.append(occ)
        baseline_token = 'α"\\\n'
        occ.entityToken = baseline_token
        remaining = 32768 - size(design_summary(doc, "doc"))
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                occ.entityToken = baseline_token + "x" * (remaining + delta)
                result = design_summary(doc, "doc")
                self.assertLessEqual(size(result), 32768)
                self.assertEqual(result["omitted_groups"], 0)
                self.assertEqual(result["omitted_placements"], int(delta > 0))
                if delta <= 0:
                    self.assertEqual(size(result), 32768 + delta)
                    self.assertEqual(result["groups"][0]["placements"][0]["ref"]["entity_token"], occ.entityToken)
                else:
                    self.assertEqual(result["groups"][0]["placements"], [])

    def test_large_inventory_counts_every_omission(self):
        doc = document()
        root = doc.design.rootComponent
        for i in range(600):
            part = Component("長い名前" * 12, str(i))
            for j in range(2):
                root.occurrences.append(occurrence(part, f"part{i}:{j}"))
            root.bRepBodies.append(SimpleNamespace(name="Root body", entityToken="b" * 40, isSolid=True))
        result = design_summary(doc, "a")
        self.assertLessEqual(size(result), 32768)
        self.assertGreater(result["omitted_groups"], 0)
        self.assertEqual(len(result["groups"]) + result["omitted_groups"], 600)
        self.assertTrue(all(g["count"] == 2 for g in result["groups"]))
        self.assertEqual(sum(len(g["placements"]) for g in result["groups"]) + result["omitted_placements"], 1200)
        self.assertEqual(len(result["bodies"]) + result["omitted_bodies"], 600)

    def test_single_group_with_many_placements_retains_exact_count(self):
        doc = document()
        part = Component("Bolt", "bolt")
        doc.design.rootComponent.occurrences.extend(occurrence(part, f"Bolt:{i}") for i in range(800))
        result = design_summary(doc, "doc")
        group, = result["groups"]
        kept = len(group["placements"])
        self.assertGreater(kept, 20)
        self.assertLess(kept, 800)
        self.assertEqual(group["count"], 800)
        self.assertEqual(result["omitted_placements"], 800 - kept)
        self.assertEqual(group["placements"][-1]["path"], f"Bolt:{kept-1}")
        self.assertLessEqual(size(result), 32768)


    def test_many_suppression_records_do_not_crowd_out_live_placements_and_bodies(self):
        doc = document()
        root = doc.design.rootComponent
        part = Component("Bolt", "bolt")
        root.occurrences.append(occurrence(part, "Bolt:1"))
        root.bRepBodies.append(SimpleNamespace(name="Root body", entityToken="root", isSolid=True))
        removed = [{"path": f"Suppressed component name {i}", "ref": {"document_id": "a", "suppression_id": f"{i:032x}"}}
                   for i in range(500)]
        with patch("adapter.JusCADAdapter.design_summary.suppressed_occurrences", return_value=(removed, 0)):
            result = design_summary(doc, "a")
        self.assertEqual(result["groups"][0]["placements"][0]["ref"]["entity_token"], "occ:Bolt:1")
        self.assertEqual(result["bodies"][0]["ref"]["entity_token"], "root")
        self.assertGreater(result["omitted_suppressed_occurrences"], 0)
        self.assertEqual(len(result["suppressed_occurrences"]) + result["omitted_suppressed_occurrences"], 500)
        self.assertLessEqual(size(result), 32768)

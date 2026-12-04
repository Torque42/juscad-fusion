import math
import unittest
from types import SimpleNamespace as Obj

from adapter.JusCADAdapter.duplicate_placements import check_duplicate_placements
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


class Occurrences:
    def __init__(self, items):
        self.items = items
        self.count = len(items)

    def item(self, index):
        item = self.items[index]
        if isinstance(item, Exception):
            raise item
        return item


def xyz(values):
    return Obj(**dict(zip("xyz", values)))


def occurrence(path, component, *, position=(0, 0, 0), angle=0, revision=None, row=None, children=0,
               hidden=False, token=None, parent=None):
    c, s = math.cos(angle), math.sin(angle)
    return Obj(fullPathName=path, entityToken=token or f"token:{path}", component=component, isValid=True,
               childOccurrences=Obj(count=children), isReferencedComponent=revision is not None,
               documentReference=Obj(dataFile=Obj(versionId=revision)), isVisible=not hidden,
               isConfiguration=row is not None, configurationRow=row, assemblyContext=parent,
               transform2=Obj(getAsCoordinateSystem=lambda: tuple(map(xyz, [position, (c, s, 0), (-s, c, 0), (0, 0, 1)]))))


class Component:
    def __init__(self, key, name):
        self.id = key
        self.name = name


class DuplicatePlacementsTests(unittest.TestCase):
    def check(self, *occurrences, resolve=None):
        tokens = {o.entityToken: o for o in occurrences if not isinstance(o, Exception)}
        design = Obj(rootComponent=Obj(allOccurrences=Occurrences(occurrences)),
                     findEntityByToken=resolve or (lambda token: [tokens[token]]))
        return check_duplicate_placements(Obj(name="Drive", design=design), "drive")

    def test_nested_hidden_same_pose_ignores_same_names_rotations_and_close_parts(self):
        pin = Component("pin", "Pin")
        subassembly = Component("housing", "Housing")
        occurrences = [
            occurrence("Pin:1", pin, position=(9, 3, 0)),
            occurrence("Housing:1", subassembly, children=1),
            occurrence("Housing:2", subassembly, children=1),
            occurrence("Housing:1+Pin:1", pin, position=(9.0 + 4e-13, 3, 0), angle=2e-12, hidden=True),
            occurrence("Housing:2+Pin:1", pin, position=(9, 3, 0), angle=2 * math.pi),
            occurrence("Pin:2", pin, position=(9.0 + 2e-9, 3, 0)),
            occurrence("Pin:3", pin, position=(9, 3, 0), angle=math.pi),
            occurrence("Pin:4", Component("pin", "Pin"), position=(9, 3, 0)),
        ]
        result = self.check(*occurrences)
        self.assertTrue(result["complete"])
        self.assertEqual(result["checked_occurrences"], 6)
        paths = ["Housing:1+Pin:1", "Housing:2+Pin:1", "Pin:1"]
        self.assertEqual(result["groups"], [{
            "component_name": "Pin", "configuration": None, "count": 3,
            "placements": [{"path": p, "ref": {"document_id": "drive", "entity_token": f"token:{p}"}} for p in paths]}])

    def test_linked_identity_separates_revisions_and_configuration_row_ids(self):
        def linked(i, revision, row):
            return occurrence(f"Fastener:{i}", Component("source", "Fastener"), revision=revision,
                              row=Obj(id=row, name="Size A") if row else None)
        result = self.check(linked(1, "v1", "row1"), linked(2, "v1", "row1"),
                            linked(3, "v2", "row1"), linked(4, "v1", "row2"), linked(5, "v1", None),
                            linked(6, "different-file-v1", "row1"))
        group, = result["groups"]
        self.assertEqual(group["configuration"], "Size A")
        self.assertEqual([p["path"] for p in group["placements"]], ["Fastener:1", "Fastener:2"])
        self.assertTrue(result["complete"])

    def test_embedded_parts_inherit_their_linked_assembly_source(self):
        parent = Component("box", "Box")
        leaf = Component("screw", "Screw")
        instances = []
        for index, version, row in ((1, "v1", "Short"), (2, "v1", "Short"), (3, "v1", "Tall"), (4, "v2", "Short")):
            assembly = occurrence(f"Box:{index}", parent, revision=version, row=Obj(id=row, name=row), children=1)
            bracket = occurrence(f"Box:{index}+Bracket:1", parent, parent=assembly, children=2)
            instances.extend([assembly, bracket,
                              occurrence(f"Box:{index}+Bracket:1+Screw:1", leaf, parent=bracket),
                              occurrence(f"Box:{index}+Bracket:1+Screw:2", leaf, parent=bracket, revision="screw-v1")])
        result = self.check(*instances)
        embedded, independent = result["groups"]
        self.assertTrue(result["complete"])
        self.assertEqual(embedded["configuration"], "Short")
        self.assertEqual([p["path"] for p in embedded["placements"]],
                         [f"Box:{i}+Bracket:1+Screw:1" for i in (1, 2)])
        self.assertIsNone(independent["configuration"])
        self.assertEqual([p["path"] for p in independent["placements"]],
                         [f"Box:{i}+Bracket:1+Screw:2" for i in (1, 2, 3, 4)])

    def test_group_cannot_span_a_chain_of_nearby_positions(self):
        part = Component("part", "Part")
        result = self.check(*(occurrence(f"Part:{i}", part, position=(0, i * 0.75e-9, 0)) for i in range(4)))
        self.assertEqual([[p["path"] for p in g["placements"]] for g in result["groups"]],
                         [["Part:0", "Part:1"], ["Part:2", "Part:3"]])

    def test_perpendicular_runs_do_not_compare_all_pairs_on_either_axis(self):
        class Coordinate(float):
            comparisons = 0

            def __sub__(self, other):
                Coordinate.comparisons += 1
                return super().__sub__(other)

        part = Component("part", "Part")
        fixtures = [occurrence(f"X:{i}", part, position=(Coordinate(i), Coordinate(0), 0)) for i in range(1, 513)]
        fixtures += [occurrence(f"Y:{i}", part, position=(Coordinate(0), Coordinate(i), 0)) for i in range(1, 513)]
        fixtures.append(occurrence("Copy:1", part, position=(Coordinate(0), Coordinate(256 + 5e-10), 0)))
        result = self.check(*fixtures)
        group, = result["groups"]
        self.assertEqual([p["path"] for p in group["placements"]], ["Copy:1", "Y:256"])
        self.assertLess(Coordinate.comparisons, len(fixtures) * 4)

    def test_failed_reads_leave_other_placements_checkable(self):
        part = Component("part", "Part")
        unreadable_configuration = occurrence("Unknown:1", part, row=Obj(id=None))
        stale, valid = occurrence("Part:1", part), occurrence("Part:2", part)
        result = self.check(stale, valid, occurrence("Unknown:2", part, position=(math.nan, 0, 0)),
                            RuntimeError("unreadable item"), unreadable_configuration,
                            resolve=lambda token: [valid])
        self.assertFalse(result["complete"])
        self.assertEqual(result["checked_occurrences"], 2)
        self.assertEqual(result["issues"], [
            {"path": "Unknown:2", "reason": "transform_unavailable"},
            {"path": None, "reason": "occurrence_unavailable"},
            {"path": "Unknown:1", "reason": "part_identity_unavailable"},
            {"path": "Part:1", "reason": "reference_unavailable"},
        ])
        self.assertIsNone(result["groups"][0]["placements"][0]["ref"])
        self.assertEqual(result["groups"][0]["placements"][1]["ref"]["entity_token"], valid.entityToken)

    def test_empty_inventory_and_unavailable_inventory_are_distinct(self):
        empty = self.check()
        unavailable = check_duplicate_placements(Obj(name="Drive", design=Obj(rootComponent=Obj())), "drive")
        self.assertTrue(empty["complete"])
        self.assertEqual(empty["checked_occurrences"], 0)
        self.assertEqual(empty["groups"], [])
        self.assertFalse(unavailable["complete"])
        self.assertEqual(unavailable["issues"], [{"path": None, "reason": "inventory_unavailable"}])

    def test_result_budget_covers_utf8_and_preserves_group_evidence_and_omission_counts(self):
        part = Component("part", "Part")
        specimens = [occurrence(f"{i}:歯" + "車" * 200, part, position=(i // 5, 0, 0)) for i in range(325)]
        unreadable = [occurrence(f"Missing:{i}", part, position=(math.inf, 0, 0)) for i in range(300)]
        result = self.check(*specimens, *unreadable)
        self.assertLessEqual(json_size(result), MAX_BYTES)
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["groups"]) + result["omitted_groups"], 65)
        self.assertEqual(sum(len(g["placements"]) for g in result["groups"]) + result["omitted_placements"], 325)
        self.assertEqual(len(result["issues"]) + result["omitted_issues"], 300)
        self.assertTrue(all(2 <= len(g["placements"]) <= g["count"] == 5 for g in result["groups"]))

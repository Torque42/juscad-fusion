import json
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from adapter.JusCADAdapter import interference


class InterferenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Obj(allOccurrences=[], bRepBodies=[])
        self.entities = {}
        self.doc = Obj(name="Assembly", design=Obj(rootComponent=self.root,
                       findEntityByToken=lambda token: self.entities.get(token, [])))
        mock = patch.object(interference, "analyze")
        self.analyze = mock.start()
        self.addCleanup(mock.stop)
        self.analyze.return_value = [Obj(interferenceBody=Obj(volume=0.25))]

    def placement(self, path, visible=True):
        occ = Obj(fullPathName=path, isVisible=visible, objectType="Occurrence", sourceComponent=self.root,
                  assemblyContext=None, bRepBodies=[])
        self.root.allOccurrences.append(occ)
        self.entities[path] = [occ]
        return occ

    def body(self, token, occ=None, start=0, solid=True, native=None):
        box = Obj(minPoint=Obj(x=start, y=0, z=0), maxPoint=Obj(x=start+1, y=1, z=1))
        body = Obj(name="Stock", nativeObject=native, isSolid=solid, boundingBox=box, objectType="BRepBody",
                   parentComponent=self.root, assemblyContext=occ, isVisible=True, entityToken=token)
        (occ or self.root).bRepBodies.append(body)
        self.entities[token] = [body]
        return body

    def check(self, *targets):
        return interference.check_interference(self.doc, targets)

    def test_public_targeted_tool_requires_targets_and_issues_exact_overlapping_refs(self):
        self.body("root")
        self.body("visible", self.placement("Rail:1"))
        self.body("hidden", self.placement("Frame:1+Pin:2", visible=False))
        self.placement("Frame:1", visible=False)
        with self.assertRaisesRegex(ValueError, "targets_required"):
            interference.check_target_interference(self.doc, "rack", [])
        for target, expected in ((["Frame:1"], {"root", "visible", "hidden"}),
                                 (["Frame:1", "root"], {"root", "hidden"})):
            with self.subTest(target=target):
                result = interference.check_target_interference(self.doc, "rack", target)
                self.assertTrue(result["complete"])
                self.assertEqual({body["ref"]["entity_token"] for pair in result["pairs"]
                                  for body in (pair["first"], pair["second"])}, expected)
                self.assertTrue(all(pair["volume_mm3"] == 250 for pair in result["pairs"]))

    def test_unreadable_body_keeps_other_findings_and_irrelevant_placement_is_not_read(self):
        first = self.placement("Left:1")
        second = self.placement("Right:1")
        unrelated = self.placement("Unrelated:1")
        unrelated.bRepBodies = None
        first.bRepBodies.append(Obj())
        self.body("left", first)
        self.body("right", second)
        result = interference.check_target_interference(self.doc, "rack", ["Left:1", "Right:1"])
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["pairs"]), 1)
        self.assertEqual(len(result["issues"]), 1)
        self.assertIn("Left:1", result["issues"][0])

    def test_multiple_containing_targets_admit_distinct_body_assignments(self):
        frame = self.placement("Frame:1")
        child = self.placement("Frame:1+Pin:1", visible=False)
        self.body("frame-body", frame)
        self.body("child-body", child)
        self.body("unselected-root")
        for targets in ([frame.fullPathName, child.fullPathName], [frame.fullPathName, "child-body"],
                        [child.fullPathName, frame.fullPathName]):
            with self.subTest(targets=targets):
                result = interference.check_target_interference(self.doc, "rack", targets)
                self.assertTrue(result["complete"])
                pair, = result["pairs"]
                self.assertEqual(pair["volume_mm3"], 250)
                self.assertEqual({pair[end]["ref"]["entity_token"] for end in ("first", "second")},
                                 {"frame-body", "child-body"})

        single = interference.check_target_interference(self.doc, "rack", [frame.fullPathName])
        self.assertTrue(single["complete"])
        self.assertFalse(any({pair[end]["path"] for end in ("first", "second")} ==
                             {frame.fullPathName, child.fullPathName} for pair in single["pairs"]))
        self.entities["alias"] = self.entities[frame.fullPathName]
        duplicate = interference.check_target_interference(self.doc, "rack", [frame.fullPathName, "alias"])
        self.assertFalse(duplicate["complete"])
        self.assertFalse(duplicate["pairs"])
        self.assertIn("duplicate_interference_target", duplicate["issues"][0])

    def test_target_lookup_failure_does_not_echo_the_opaque_reference(self):
        private = "opaque-fusion-reference"
        self.body("body-that-still-resolves")
        lookup = self.doc.design.findEntityByToken

        def find(token):
            if token == private:
                raise RuntimeError(f"SDK could not decode {token}")
            return lookup(token)

        self.doc.design.findEntityByToken = find
        result = interference.check_target_interference(self.doc, "rack", [private, "body-that-still-resolves"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["issues"], ["Target 1: interference_target_unavailable"])
        self.assertNotIn(private, json.dumps(result))

    def test_pair_is_retained_when_one_selection_reference_does_not_round_trip(self):
        wrong = self.body("wrong", self.placement("Wrong:1", visible=False))
        wanted = self.body("wanted", self.placement("Wanted:1"))
        self.body("root")
        wanted.entityToken = wrong.entityToken
        result = interference.check_target_interference(self.doc, "rack", ["root"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["pairs"][0]["second"], {"path": "Wanted:1", "body": "Stock", "ref": None})

    def test_repeated_placements_descendants_and_internal_pairs(self):
        stock = self.body("base")
        parent = self.placement("A:1")
        self.body("first", parent, native=stock)
        self.body("nested", self.placement("A:1+B:1"), native=stock)
        self.body("hidden", self.placement("A:2", visible=False), native=stock)
        self.body("sheet", solid=False)
        self.assertEqual(len(self.check()["pairs"]), 3)
        result = self.check("A:1")
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["pairs"]), 2)
        self.assertEqual({p["second"]["path"] for p in result["pairs"]}, {"A:1", "A:1+B:1"})
        self.assertEqual(len(self.check("A:2")["pairs"]), 3)
        scoped = self.check("first", "A:2")
        self.assertEqual(scoped["pairs"], [{"first": {"body": "Stock", "path": "A:1"},
                                            "second": {"body": "Stock", "path": "A:2"}, "volume_mm3": 250}])

    def test_failure_or_unresolvable_target_never_becomes_a_clean_result(self):
        self.body("root")
        self.body("placed", self.placement("P:1"))
        self.body("sheet", solid=False)
        self.placement("Empty:1")
        for bad in ("missing", "sheet", "Empty:1"):
            result = self.check(bad, "root")
            self.assertFalse(result["complete"])
            self.assertIn("Target 1", result["issues"][0])
            self.assertFalse(result["pairs"])
        self.analyze.assert_not_called()
        self.analyze.side_effect = RuntimeError("kernel failed")
        result = self.check()
        self.assertFalse(result["complete"])
        self.assertIn("P:1/Stock", result["issues"][0])

    def test_touch_disjoint_regions_and_unavailable_volume(self):
        self.body("root")
        other = self.body("placed", self.placement("P:1"), start=1)
        self.assertEqual(self.check()["pairs"], [])
        self.analyze.assert_not_called()
        other.boundingBox.minPoint.x = 0.5
        self.analyze.return_value = [Obj(interferenceBody=Obj(volume=v)) for v in [0, .25, .125]]
        self.assertEqual(self.check()["pairs"][0]["volume_mm3"], 375)
        self.analyze.return_value = [Obj(interferenceBody=None)]
        self.assertIsNone(self.check()["pairs"][0]["volume_mm3"])
        self.analyze.return_value = []
        self.assertEqual(self.check()["pairs"], [])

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
                   parentComponent=self.root, assemblyContext=occ, isVisible=True)
        (occ or self.root).bRepBodies.append(body)
        self.entities[token] = [body]
        return body

    def check(self, *targets):
        return interference.check_interference(self.doc, targets)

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

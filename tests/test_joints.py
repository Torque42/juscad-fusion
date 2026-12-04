import math
import sys
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from adapter.JusCADAdapter.joints import list_joints
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


class JointTests(unittest.TestCase):
    def setUp(self):
        kinds = Obj(RigidJointType=0, RevoluteJointType=1, SliderJointType=2, CylindricalJointType=3,
                    PinSlotJointType=4, PlanarJointType=5, BallJointType=6)
        cast = Obj(cast=lambda obj: obj)
        fusion = Obj(JointTypes=kinds, RevoluteJointMotion=cast, SliderJointMotion=cast)
        mods = patch.dict(sys.modules, {"adsk": Obj(fusion=fusion), "adsk.fusion": fusion})
        mods.start()
        self.addCleanup(mods.stop)
        self.root = Obj(allJoints=[], allAsBuiltJoints=[])
        self.doc = Obj(name="装置", design=Obj(rootComponent=self.root))

    def test_independent_status_and_bounds(self):
        hinge = Obj(name="Pinned", isLocked=True, isSuppressed=False,
                    jointMotion=Obj(jointType=1, rotationValue=-math.pi/2,
                                    rotationLimits=Obj(isMaximumValueEnabled=True, maximumValue=math.pi,
                                                       isMinimumValueEnabled=False)))
        slider = Obj(name="Rail", isSuppressed=True, jointMotion=Obj(jointType=2, slideValue=0,
                     slideLimits=Obj(isMinimumValueEnabled=True, minimumValue=-0.3)))
        self.root.allJoints = [hinge]
        self.root.allAsBuiltJoints = [slider]
        h, s = list_joints(self.doc, 0)["joints"]
        self.assertEqual((h["type"], h["locked"], h["motion"]), ("revolute", True,
                         {"unit": "deg", "value": -90, "maximum": 180}))
        self.assertEqual((s["suppressed"], s["locked"], s["motion"]), (True, None,
                         {"unit": "mm", "value": 0, "minimum": -3, "maximum": None}))

    def test_second_nested_placement_uses_local_definition_for_endpoints(self):
        owner = object()
        parent = Obj(name="Frame:1", nativeObject=None, sourceComponent=owner)
        leaf = Obj(name="Pin:1", nativeObject=Obj(sourceComponent=object()), assemblyContext=parent)
        definition = Obj(occurrenceOne=leaf, occurrenceTwo=parent)
        for index in (1, 2):
            placement = Obj(component=owner, fullPathName=f"Carriage:{index}")
            # The desktop API can return first-instance paths for BOTH copies.
            self.root.allAsBuiltJoints.append(Obj(assemblyContext=placement, nativeObject=definition,
                    occurrenceOne=Obj(fullPathName="Carriage:1+Frame:1+Pin:1"),
                    occurrenceTwo=Obj(fullPathName="Carriage:1+Frame:1")))
        first, second = list_joints(self.doc, 0)["joints"]
        self.assertEqual(first["occurrence_one"], "Carriage:1+Frame:1+Pin:1")
        self.assertEqual(second["occurrence_one"], "Carriage:2+Frame:1+Pin:1")
        self.assertEqual(second["occurrence_two"], "Carriage:2+Frame:1")

    def test_paging_size_and_partial_unreadable_joints(self):
        broken = Obj(name="損" * 75)
        self.root.allJoints = [broken] * 80
        self.root.allAsBuiltJoints = [broken] * 160
        rows = []
        offset = 0
        while offset is not None:
            page = list_joints(self.doc, offset)
            self.assertLessEqual(json_size(page), MAX_BYTES)
            self.assertEqual(page["total"], 240)
            rows.extend(page["joints"])
            offset = page["next_offset"]
            if offset is not None:
                self.assertEqual(offset, len(rows))
        self.assertEqual([r["source"] for r in rows], ["standard"] * 80 + ["as_built"] * 160)
        self.assertTrue(all(r["type"] == "unknown" and r["name"] == broken.name for r in rows))
        self.assertEqual(list_joints(self.doc, 500)["joints"], [])

    def test_non_driven_joint_types_and_empty_document(self):
        self.assertEqual(list_joints(self.doc, 0), {"document_name": self.doc.name, "total": 0,
                                                   "joints": [], "next_offset": None})
        self.root.allJoints = [Obj(jointMotion=Obj(jointType=k)) for k in [0, 3, 4, 5, 6]]
        rows = list_joints(self.doc, 0)["joints"]
        self.assertEqual([r["type"] for r in rows], ["rigid", "cylindrical", "pin_slot", "planar", "ball"])
        self.assertFalse(any("motion" in r for r in rows))

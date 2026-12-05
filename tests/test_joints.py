import math
import sys
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from adapter.JusCADAdapter.joints import list_joints
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


class Coordinates:
    def __init__(self, xyz, *, point=False):
        self.xyz = xyz
        self.point = point

    def asArray(self):
        return self.xyz

    def transformBy(self, matrix):
        x, y, z = self.xyz
        xyz = (matrix.cos * x - matrix.sin * y, matrix.sin * x + matrix.cos * y, z)
        self.xyz = tuple(a + b for a, b in zip(xyz, matrix.offset)) if self.point else xyz
        return True


class Matrix:
    def __init__(self, xyz, *, cos=1, sin=0):
        self.offset, self.cos, self.sin = xyz, cos, sin

    def getAsCoordinateSystem(self):
        return Coordinates(self.offset, point=True), None, None, None

    def invert(self):
        x, y, z = self.offset
        self.offset = (-self.cos * x - self.sin * y, self.sin * x - self.cos * y, -z)
        self.sin = -self.sin
        return True


class JointTests(unittest.TestCase):
    def setUp(self):
        kinds = Obj(RigidJointType=0, RevoluteJointType=1, SliderJointType=2, CylindricalJointType=3,
                    PinSlotJointType=4, PlanarJointType=5, BallJointType=6)
        cast = Obj(cast=lambda obj: obj)
        fusion = Obj(JointTypes=kinds, RevoluteJointMotion=cast, SliderJointMotion=cast,
                     JointDirections=Obj(CustomJointDirection=3))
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
        slider = Obj(name="Rail", isSuppressed=True, assemblyContext=None, parentComponent=self.root, jointMotion=Obj(jointType=2, slideValue=0,
                     slideLimits=Obj(isMinimumValueEnabled=True, minimumValue=-0.3)))
        self.root.allJoints = [hinge]
        self.root.allAsBuiltJoints = [slider]
        h, s = list_joints(self.doc, 0)["joints"]
        self.assertEqual((h["type"], h["locked"], h["motion"]), ("revolute", True,
                         {"unit": "deg", "value": -90, "maximum": 180}))
        self.assertEqual((s["suppressed"], s["locked"], s["motion"]), (True, None,
                         {"unit": "mm", "value": 0, "minimum": -3, "maximum": None}))
        self.assertEqual((h["nominal_dof"], s["nominal_dof"]), (1, 1))

    def test_repeated_as_built_hinge_and_slider_skip_the_scalar_but_keep_bounds(self):
        class Motion:
            def __init__(self, kind):
                self.jointType = kind
                self.slideLimits = self.rotationLimits = Obj(isMinimumValueEnabled=False,
                                                              isMaximumValueEnabled=True, maximumValue=2)
                self.value_reads = 0

            @property
            def slideValue(self):
                self.value_reads += 1
                return 0.25

            rotationValue = slideValue

        owner = object()
        for paths in (("Drive:1", "Drive:2"), ("Frame:1+Drive:1", "Frame:2+Drive:1")):
            with self.subTest(paths=paths):
                placements = [Obj(fullPathName=path, component=owner) for path in paths]
                self.root.allOccurrencesByComponent = Mock(return_value=Obj(count=len(placements)))
                hinge, rail = Motion(1), Motion(2)
                self.root.allAsBuiltJoints = [
                    Obj(jointMotion=motion, assemblyContext=placement, parentComponent=owner)
                    for placement in placements for motion in (hinge, rail)
                ]
                rows = list_joints(self.doc, 0)["joints"]
                self.assertEqual([row["assembly_path"] for row in rows], [path for path in paths for _ in range(2)])
                for row in rows:
                    reading = row["motion"]
                    self.assertIsNone(reading["value"])
                    self.assertIn("sibling placement", reading["value_unavailable_reason"])
                    self.assertNotIn("minimum", reading)
                    self.assertAlmostEqual(reading["maximum"], 20 if reading["unit"] == "mm" else math.degrees(2))
                self.assertEqual((hinge.value_reads, rail.value_reads), (0, 0))
                self.root.allOccurrencesByComponent.assert_called_once_with(owner)

    def test_only_matching_unique_as_built_placement_is_read(self):
        owner = object()
        placement = Obj(fullPathName="Frame:1+Drive:1", component=owner)
        motion = Obj(jointType=2, slideValue=0.25,
                     slideLimits=Obj(isMinimumValueEnabled=True, minimumValue=-2, isMaximumValueEnabled=False))
        joint = Obj(jointMotion=motion, assemblyContext=placement, parentComponent=owner)
        self.root.allAsBuiltJoints = [joint]
        self.root.allOccurrencesByComponent = Mock(return_value=Obj(count=1, item=lambda _: placement))

        row, = list_joints(self.doc, 0)["joints"]
        self.assertEqual(row["motion"], {"unit": "mm", "value": 2.5, "minimum": -20})

        bad_collections = (None, Obj(count=0), Obj(count=True), Obj(count=1),
                           Obj(count=1, item=lambda _: Obj(fullPathName="Frame:2+Drive:1")))
        for collection in bad_collections:
            with self.subTest(collection=collection):
                self.root.allOccurrencesByComponent.return_value = collection
                self.assert_unverified()

        self.root.allOccurrencesByComponent.side_effect = RuntimeError("Collection unreadable")
        self.assert_unverified()

        for context in (None, Obj(component=owner), Obj(component=owner, fullPathName=None),
                        Obj(component=owner, fullPathName=" ")):
            with self.subTest(context=context):
                joint.assemblyContext = context
                self.assert_unverified()

    def assert_unverified(self):
        row, = list_joints(self.doc, 0)["joints"]
        reading = row["motion"]
        self.assertIsNone(reading["value"])
        self.assertIn("could not verify a unique placement", reading["value_unavailable_reason"])
        self.assertEqual(reading["minimum"], -20)

    def test_placement_cache_distinguishes_owners_with_the_same_component_id(self):
        class Component:
            id = "linked-component"

        unique, repeated = Component(), Component()
        only = Obj(fullPathName="Solo:1")
        shared = Obj(fullPathName="Shared:1")
        self.root.allOccurrencesByComponent = Mock(side_effect=lambda owner:
            Obj(count=1, item=lambda _: only) if owner is unique else Obj(count=2))
        motion = Obj(jointType=2, slideValue=1.2)
        self.root.allAsBuiltJoints = [
            Obj(jointMotion=motion, parentComponent=owner, assemblyContext=context)
            for owner, context in ((unique, only), (repeated, shared), (repeated, shared), (unique, only))
        ]
        self.root.allJoints = [Obj(jointMotion=motion, assemblyContext=shared)]
        rows = list_joints(self.doc, 0)["joints"]
        self.assertEqual([row["motion"]["value"] for row in rows], [12, 12, None, None, 12])
        self.assertEqual(self.root.allOccurrencesByComponent.call_count, 2)

    def test_standard_origins_are_independent_and_root_space_vectors_are_normalized(self):
        good = Obj(geometryOneTransform=Matrix((3, -0.25, 0)), geometryTwoTransform=Matrix((2, 0, 0)),
                   jointMotion=Obj(jointType=2, slideDirectionVector=Coordinates((-8, 0, 0))))
        broken = Obj(geometryOneTransform=Matrix((float("nan"), 0, 1)), geometryTwoTransform=Matrix((4, 5, 6)),
                     jointMotion=Obj(jointType=5, normalDirectionVector=Coordinates((0, 0, 0)),
                                     primarySlideDirectionVector=Coordinates((0, 2, 0))))
        self.root.allJoints = [good, broken]
        slider, planar = list_joints(self.doc, 0)["joints"]
        self.assertEqual(slider["origins_mm"], {"occurrence_one": [30, -2.5, 0], "occurrence_two": [20, 0, 0]})
        self.assertEqual(slider["motion_axes"], [{"name": "slide", "kind": "translation", "direction": [-1, 0, 0]}])
        self.assertEqual(planar["origins_mm"], {"occurrence_one": None, "occurrence_two": [40, 50, 60]})
        self.assertEqual([axis["direction"] for axis in planar["motion_axes"]], [None, [0, 1, 0], None])

    def test_extreme_finite_motion_directions_still_produce_unit_vectors(self):
        tiny = math.ulp(0.0)
        large = sys.float_info.max
        inputs = [(tiny, -tiny, 0), (large, -large, 0), (0, float("inf"), 0)]
        self.root.allJoints = [Obj(jointMotion=Obj(jointType=2, slideDirectionVector=Coordinates(xyz)))
                               for xyz in inputs]

        axes = [row["motion_axes"][0]["direction"] for row in list_joints(self.doc, 0)["joints"]]
        diagonal = [math.sqrt(0.5), -math.sqrt(0.5), 0]
        for axis in axes[:2]:
            self.assertIsNotNone(axis)
            self.assertLess(math.dist(axis, diagonal), 1e-12)
        self.assertIsNone(axes[2])

    def test_as_built_origin_and_axis_are_rebased_using_the_actual_end_poses(self):
        owner = object()
        self.root.allOccurrencesByComponent = Mock(return_value=Obj(count=2))

        class Occurrence(Obj):
            @property
            def transform2(self):
                return Matrix(self.xyz, cos=self.cos, sin=self.sin)

        def occurrence(name, path, xyz, *, cos=1, sin=0):
            return Occurrence(name=name, fullPathName=path, nativeObject=None, sourceComponent=owner,
                              xyz=xyz, cos=cos, sin=sin)

        first = occurrence("Moving:1", "Unit:1+Moving:1", (12, 2, 0))
        second = occurrence("Fixed:1", "Unit:1+Fixed:1", (10, 2, 0))
        actual_first = occurrence("Moving:1", "Unit:2+Moving:1", (3, 6, 0), cos=0, sin=1)
        actual_second = occurrence("Fixed:1", "Unit:2+Fixed:1", (3, 6, 0), cos=0, sin=1)
        children = {item.name: item for item in (actual_first, actual_second)}
        placement = Obj(component=owner, fullPathName="Unit:2", childOccurrences=Obj(itemByName=children.get))

        class Slider:
            jointType = 2
            slideDirection = 0

            @property
            def slideDirectionVector(self):
                return Coordinates((1, 0, 0))

        motion = Slider()
        definition = Obj(occurrenceOne=first, occurrenceTwo=second, transform=Matrix((13, 2, 0)), jointMotion=motion)
        self.root.allAsBuiltJoints = [Obj(assemblyContext=placement, parentComponent=owner,
                                         nativeObject=definition, jointMotion=motion)]

        row, = list_joints(self.doc, 0)["joints"]
        self.assertEqual(row["origins_mm"], {"as_built": [30, 70, 0]})
        self.assertEqual(row["motion_axes"], [{"name": "slide", "kind": "translation", "direction": [0, 1, 0]}])
        self.assertIsNone(row["motion"]["value"])
        self.assertIn("sibling placement", row["motion"]["value_unavailable_reason"])

        children.pop("Moving:1")
        row, = list_joints(self.doc, 0)["joints"]
        self.assertEqual(row["origins_mm"], {"as_built": None})
        self.assertEqual(row["motion_axes"][0]["direction"], [0, 1, 0])
        motion.slideDirection = 3
        self.assertIsNone(list_joints(self.doc, 0)["joints"][0]["motion_axes"][0]["direction"])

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
        self.assertTrue(all(r["nominal_dof"] is None and r["motion_axes"] == [] for r in rows))
        self.assertEqual(list_joints(self.doc, 500)["joints"], [])

    def test_unreadable_collection_entry_does_not_hide_surrounding_joint_rows(self):
        class Collection(list):
            def __getitem__(self, index):
                if index == 1:
                    raise RuntimeError("Joint is unavailable")
                return super().__getitem__(index)

        self.root.allJoints = Collection([Obj(name="Before"), Obj(), Obj(name="After")])
        rows = list_joints(self.doc, 0, "target")["joints"]
        self.assertEqual([row["name"] for row in rows], ["Before", None, "After"])
        self.assertEqual(rows[1]["origins_mm"], {"occurrence_one": None, "occurrence_two": None})
        self.assertIsNone(rows[1]["ref"])

    def test_non_driven_joint_types_and_empty_document(self):
        self.assertEqual(list_joints(self.doc, 0), {"document_name": self.doc.name, "total": 0,
                                                   "joints": [], "next_offset": None})
        self.root.allJoints = [Obj(jointMotion=Obj(jointType=k)) for k in [0, 3, 4, 5, 6]]
        rows = list_joints(self.doc, 0)["joints"]
        self.assertEqual([r["type"] for r in rows], ["rigid", "cylindrical", "pin_slot", "planar", "ball"])
        self.assertEqual([r["nominal_dof"] for r in rows], [0, 2, 2, 3, 3])
        self.assertEqual([[a["kind"] for a in r["motion_axes"]] for r in rows],
                         [[], ["rotation", "translation"], ["rotation", "translation"],
                          ["rotation", "translation", "translation"], ["rotation", "rotation", "rotation"]])
        self.assertFalse(any("motion" in r for r in rows))

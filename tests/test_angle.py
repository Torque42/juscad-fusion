import math
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock

from adapter.JusCADAdapter.angle import measure_angle
from adapter.JusCADAdapter.inspection import InspectionError


class AngleTests(unittest.TestCase):
    def setUp(self):
        self.root = Mock()
        self.face = self.entity("BRepFace", "Plane")
        self.edge = self.entity("BRepEdge", "Line3D")
        self.matches = {"face": [self.face], "edge": [self.edge], "gone": [], "split": [self.face, self.edge]}
        self.doc = Obj(name="Bracket", design=Obj(rootComponent=self.root, findEntityByToken=self.matches.__getitem__))
        self.manager = Mock()
        self.native = Obj(value=math.radians(120), isValid=True)
        self.manager.measureAngle.return_value = self.native

    def entity(self, kind, geometry):
        return Obj(objectType=kind, geometry=Obj(objectType=geometry), assemblyContext=None,
                   body=Obj(parentComponent=self.root))

    def measure(self, first="face", second="edge"):
        return measure_angle(self.doc, self.manager, first, second)

    def test_native_obtuse_angle_and_requested_order_are_preserved(self):
        result = self.measure("edge", "face")
        self.assertAlmostEqual(result["angle"], 120)
        self.assertEqual(result | {"angle": 120}, {"document_name": "Bracket", "angle": 120,
                                                   "unit": "deg", "coordinate_frame": "design_root"})
        self.manager.measureAngle.assert_called_once_with(self.edge, self.face)
        self.native.value = 0
        self.assertEqual(self.measure()["angle"], 0)

    def test_unusable_references_or_geometry_never_reach_measurement(self):
        self.matches.update({"round": [self.entity("BRepEdge", "Circle3D")],
                             "curved": [self.entity("BRepFace", "Cylinder")],
                             "vertex": [self.entity("BRepVertex", "Point3D")]})
        for token, reason in (("gone", "entity_stale"), ("split", "entity_ambiguous")):
            with self.subTest(token=token), self.assertRaisesRegex(InspectionError, reason):
                self.measure(second=token)
        for token in ("round", "curved", "vertex"):
            with self.subTest(token=token), self.assertRaisesRegex(
                    InspectionError, "angle_requires_planar_faces_or_straight_edges"):
                self.measure(second=token)
        self.manager.measureAngle.assert_not_called()

    def test_measurement_uses_the_root_proxy_for_nested_geometry(self):
        root_context = Obj(objectType="Occurrence", sourceComponent=self.root, assemblyContext=None)
        nested_context = Obj(objectType="Occurrence", sourceComponent=object(), assemblyContext=root_context)
        top_level_proxy = self.entity("BRepEdge", "Line3D")
        top_level_proxy.assemblyContext = root_context
        self.edge.assemblyContext = nested_context
        self.edge.nativeObject = Obj(createForAssemblyContext=Mock(return_value=top_level_proxy))
        self.measure()
        self.edge.nativeObject.createForAssemblyContext.assert_called_once_with(nested_context)
        self.manager.measureAngle.assert_called_once_with(self.face, top_level_proxy)

    def test_missing_results_and_nonfinite_or_negative_values_are_unavailable(self):
        for value in (-1, math.inf, math.nan):
            self.native.value = value
            with self.subTest(value=value), self.assertRaisesRegex(InspectionError, "angle_unavailable"):
                self.measure()
        self.native.value = 0
        self.native.isValid = False
        with self.assertRaisesRegex(InspectionError, "angle_unavailable"):
            self.measure()
        self.manager.measureAngle.return_value = None
        with self.assertRaisesRegex(InspectionError, "angle_unavailable"):
            self.measure()
        self.manager.measureAngle.side_effect = RuntimeError("unmeasurable")
        with self.assertRaisesRegex(InspectionError, "angle_unavailable"):
            self.measure()

    def test_native_reference_lookup_failure_has_angle_specific_error(self):
        self.doc.design.findEntityByToken = Mock(side_effect=RuntimeError("lookup failed"))
        with self.assertRaisesRegex(InspectionError, "angle_unavailable"):
            self.measure()
        self.manager.measureAngle.assert_not_called()

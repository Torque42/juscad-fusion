import math
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock

from adapter.JusCADAdapter.distance import measure_distance
from adapter.JusCADAdapter.inspection import InspectionError


class DistanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Mock()
        self.body = Obj(objectType="BRepBody", assemblyContext=None, parentComponent=self.root)
        self.matches = {"one": [self.body], "two": [self.body], "split": [self.body, self.body], "deleted": []}
        self.units = Obj(defaultLengthUnits="in", convert=lambda value, source, dest: value / 2.54)
        self.doc = Obj(name="Inches", design=Obj(rootComponent=self.root, unitsManager=self.units,
                                                  findEntityByToken=self.matches.__getitem__))
        self.manager = Mock()
        self.native = Obj(value=2.54, positionOne=Obj(x=2.54, y=0, z=0), positionTwo=None)
        self.manager.measureMinimumDistance.return_value = self.native

    def measure(self, second="two"):
        return measure_distance(self.doc, self.manager, "one", second)

    def test_display_units_and_independently_optional_points(self):
        result = self.measure()
        self.assertAlmostEqual(result["distance"], 1)
        self.assertEqual(result["unit"], "in")
        self.assertAlmostEqual(result["point_one"][0], 1)
        self.assertEqual(result["point_one"][1:], [0, 0])
        self.assertIsNone(result["point_two"])
        self.native.value = 0
        self.native.positionOne.x = math.nan
        self.assertEqual(self.measure()["distance"], 0)
        self.assertIsNone(self.measure()["point_one"])

    def test_stale_or_split_second_reference_never_reaches_measurement(self):
        for token, error in (("deleted", "entity_stale"), ("split", "entity_ambiguous")):
            with self.subTest(token=token), self.assertRaisesRegex(InspectionError, error):
                self.measure(token)
        self.manager.measureMinimumDistance.assert_not_called()

    def test_unplaced_component_uses_only_a_unique_root_placement(self):
        part = Obj(objectType="BRepBody", assemblyContext=None, parentComponent=object(),
                   createForAssemblyContext=Mock())
        self.matches["two"] = [part]
        placements = Obj(count=2, item=Mock())
        self.root.allOccurrencesByComponent.return_value = placements
        with self.assertRaisesRegex(InspectionError, "measurement_placement_required"):
            self.measure()
        self.manager.measureMinimumDistance.assert_not_called()
        placements.count = 1
        self.measure()
        part.createForAssemblyContext.assert_called_once_with(placements.item.return_value)
        self.manager.measureMinimumDistance.assert_called_once_with(self.body, part.createForAssemblyContext.return_value)

    def test_native_failure_and_invalid_values_cannot_report_zero(self):
        for value in (-1, math.inf, math.nan):
            self.native.value = value
            with self.assertRaisesRegex(InspectionError, "measurement_unavailable"):
                self.measure()
        self.manager.measureMinimumDistance.side_effect = RuntimeError("unmeasurable")
        with self.assertRaisesRegex(InspectionError, "measurement_unavailable"):
            self.measure()

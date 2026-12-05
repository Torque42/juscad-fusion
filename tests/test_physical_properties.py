import math
import sys
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.physical_properties import get_physical_properties


class PhysicalPropertiesTests(unittest.TestCase):
    def setUp(self):
        self.accuracy = object()
        self.root = Obj(getPhysicalProperties=Mock())
        self.occurrence = Obj(fullPathName="Assembly:2+Part:1", sourceComponent=self.root,
                              getPhysicalProperties=Mock())
        self.body = Obj(getPhysicalProperties=Mock())
        self.unplaced = Obj(sourceComponent=object(), getPhysicalProperties=Mock())
        self.native = Obj(mass=2.1, volume=8, centerOfMass=Obj(x=-2, y=3, z=0.5))
        self.root.getPhysicalProperties.return_value = self.native
        self.occurrence.getPhysicalProperties.return_value = self.native
        self.find = Mock(side_effect={
            "occurrence": [self.occurrence], "deleted": [], "split": [self.occurrence, self.unplaced],
            "body": [self.body], "unplaced": [self.unplaced],
        }.__getitem__)
        self.doc = Obj(name="Assembly", design=Obj(rootComponent=self.root, findEntityByToken=self.find))
        fusion = Obj(CalculationAccuracy=Obj(HighCalculationAccuracy=self.accuracy),
                     Occurrence=Obj(cast=lambda entity: None if entity is self.body else entity))
        modules = patch.dict(sys.modules, {"adsk.fusion": fusion})
        modules.start()
        self.addCleanup(modules.stop)

    def test_whole_design_and_nested_occurrence_keep_root_coordinates(self):
        whole = get_physical_properties(self.doc)
        self.find.assert_not_called()
        self.assertEqual(whole, {
            "document_name": "Assembly", "occurrence_path": None, "mass": 2.1, "volume": 8000,
            "center_of_mass": [-20, 30, 5], "coordinate_frame": "design_root",
            "units": {"mass": "kg", "volume": "mm3", "center_of_mass": "mm"},
        })
        self.assertEqual(get_physical_properties(self.doc, "occurrence"),
                         whole | {"occurrence_path": "Assembly:2+Part:1"})
        self.find.assert_called_once_with("occurrence")
        self.root.getPhysicalProperties.assert_called_once_with(self.accuracy)
        self.occurrence.getPhysicalProperties.assert_called_once_with(self.accuracy)

    def test_rejects_stale_ambiguous_and_non_occurrence_or_unplaced_references(self):
        for token, reason in (
            ("deleted", "entity_stale"), ("split", "entity_ambiguous"),
            ("body", "physical_properties_occurrence_required"),
            ("unplaced", "physical_properties_occurrence_required"),
        ):
            with self.subTest(token=token), self.assertRaisesRegex(InspectionError, reason):
                get_physical_properties(self.doc, token)
        for target in (self.root, self.occurrence, self.unplaced, self.body):
            target.getPhysicalProperties.assert_not_called()

    def test_zero_mass_does_not_require_a_native_center(self):
        self.root.getPhysicalProperties.return_value = Obj(mass=0, volume=0)
        result = get_physical_properties(self.doc)
        self.assertEqual((result["mass"], result["volume"], result["center_of_mass"]), (0, 0, None))

    def test_unavailable_physical_properties_cannot_report_a_measurement(self):
        failure = "physical_properties_unavailable"
        for bad in ({"mass": -1}, {"volume": math.inf}, {"volume": 1e308},
                    {"centerOfMass": None}, {"centerOfMass": Obj(x=math.nan, y=2, z=3)}):
            with self.subTest(bad=bad), self.assertRaisesRegex(InspectionError, failure):
                self.root.getPhysicalProperties.return_value = Obj(**(vars(self.native) | bad))
                get_physical_properties(self.doc)
        self.root.getPhysicalProperties.side_effect = RuntimeError("not available")
        with self.assertRaisesRegex(InspectionError, failure):
            get_physical_properties(self.doc)

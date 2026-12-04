import math
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from adapter.JusCADAdapter.inspection import InspectionError, inspect_entity
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


def document(*matches):
    manager = Obj(defaultLengthUnits="mm", convert=lambda value, src, dest: 10 * value)
    return Obj(name="齒輪", design=Obj(unitsManager=manager, rootComponent="root",
                                   findEntityByToken=lambda token: matches))


class InspectionTests(unittest.TestCase):
    def test_missing_split_and_unsupported_entity(self):
        for matches, error in [((), "entity_stale"), ((object(), object()), "entity_ambiguous")]:
            with self.subTest(error=error), self.assertRaisesRegex(InspectionError, error):
                inspect_entity(document(*matches), "a", "token")
        result = inspect_entity(document(Obj(objectType="adsk::fusion::Sketch")), "a", "token")
        self.assertEqual(result, {"document_name": "齒輪", "status": "unsupported", "type": "adsk::fusion::Sketch"})

    def test_body_retains_other_measurements_when_individual_properties_fail(self):
        body = Obj(objectType="adsk::fusion::BRepBody", parentComponent="root", assemblyContext=None,
                   isSolid=True, area=2, volume=3, preciseBoundingBox=None, edges=Obj(count=0),
                   faces=Obj(count=0), vertices=Obj(count=0))
        accuracy = Obj(LowCalculationAccuracy=0, MediumCalculationAccuracy=1,
                       HighCalculationAccuracy=2, VeryHighCalculationAccuracy=3)
        physical = Obj(volume=math.nan, accuracy=1, centerOfMass=Obj(x=1, y=0, z=0), mass=math.nan)
        body.getPhysicalProperties = lambda acc: physical
        with patch.dict("sys.modules", {"adsk.fusion": Obj(CalculationAccuracy=accuracy)}):
            result = inspect_entity(document(body), "a", "token")
        props = result["properties"]
        self.assertEqual(props["volume"], {"unit": "mm³", "value": 3000})
        self.assertEqual(props["center_of_mass"], {"unit": "mm", "value": [10, 0, 0]})
        self.assertEqual(props["area"], {"unit": "mm²", "value": 200})
        self.assertEqual(props["calculation_accuracy"], "medium")
        self.assertNotIn("mass", props)
        self.assertEqual(set(result["unavailable"]), {"mass", "material", "calculated_volume", "bounding_box"})

    def test_surface_body_skips_solid_only_properties(self):
        body = Obj(objectType="BRepBody", parentComponent="subcomponent", assemblyContext=None,
                   isSolid=False, area=2.5, material=Obj(name="Aluminum"))
        result = inspect_entity(document(body), "a", "token")
        self.assertEqual(result["coordinate_frame"], "component_definition")
        self.assertEqual(result["properties"]["area"]["value"], 250)
        self.assertTrue({"mass", "volume", "center_of_mass"}.isdisjoint(result["properties"]))

    def test_large_relationships_share_space_and_preserve_exact_counts(self):
        class Neighbors:
            count = 100000

            def __init__(self):
                self.visits = 0

            def item(self, index):
                self.visits += 1
                return Obj(entityToken=str(index) + "齒" * 100, name="角")

        edges, faces = Neighbors(), Neighbors()
        vertex = Obj(objectType="BRepVertex", name="軸" * MAX_BYTES, assemblyContext=Obj(fullPathName="Fixture:2"),
                     body=Obj(name="Body", entityToken="body"), geometry=Obj(x=1,y=2,z=3), edges=edges, faces=faces)
        result = inspect_entity(document(vertex), "a", "token")
        self.assertLessEqual(json_size(result), MAX_BYTES)
        self.assertIn("label", result["unavailable"])
        self.assertEqual(result["assembly_path"], "Fixture:2")
        self.assertEqual(result["properties"]["position"]["value"], [10, 20, 30])
        for name, collection in (("edges", edges), ("faces", faces)):
            group = result["relationships"][name]
            self.assertGreater(len(group["items"]), 0)
            self.assertEqual(group["total"], group["omitted"] + len(group["items"]))
            self.assertEqual(collection.visits, len(group["items"]) + 1)
            self.assertEqual(group["items"][0]["ref"], {"document_id":"a", "entity_token":"0" + "齒" * 100})

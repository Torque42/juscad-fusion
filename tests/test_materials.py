import sys
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from adapter.JusCADAdapter.edit_previews import EditPreviews
from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.materials import assign_material, search_materials, valid_assignment_arguments


class Collection:
    def __init__(self, items=()):
        self.items = list(items)

    def __iter__(self):
        return iter(self.items)

    @property
    def count(self):
        return len(self.items)

    def item(self, index):
        return self.items[index]

    def itemById(self, wanted):
        return next((item for item in self if item.id == wanted), None)


class Body:
    isValid = True
    isTransient = False
    isSolid = True
    volume = 1.0
    revisionId = "revision"

    def __init__(self, owner, material, *, native=None, context=None):
        self.parentComponent = owner
        self._material = material
        self.nativeObject = native
        self.assemblyContext = context
        self.name = "Bracket body"
        self.entityToken = f"body:{context.entityToken}" if context else "definition"
        self.writes = []
        self.on_write = None
        self.proxies = {}

    @property
    def material(self):
        return self._material if self.nativeObject is None else self.nativeObject.material

    @material.setter
    def material(self, value):
        self._material = value
        self.writes.append(value)
        if self.on_write:
            self.on_write()

    def getPhysicalProperties(self, accuracy):
        return Obj(mass=self.material.mass_kg)

    def createForAssemblyContext(self, occurrence):
        return self.proxies[occurrence.entityToken]


class MaterialTests(unittest.TestCase):
    def setUp(self):
        fusion = Obj(BRepBody=Obj(cast=lambda value: value if isinstance(value, Body) else None),
                     CalculationAccuracy=Obj(MediumCalculationAccuracy=2))
        modules = patch.dict(sys.modules, {"adsk": Obj(fusion=fusion), "adsk.fusion": fusion})
        modules.start()
        self.addCleanup(modules.stop)
        self.old = Obj(id="steel", name="Steel", isValid=True, mass_kg=0.00785,
                       materialProperties=[Obj(id="structural_Density", value=0.00785)])
        self.new = Obj(id="al", name="Aluminum 6061", isValid=True, mass_kg=0.0027,
                       materialProperties=[Obj(id="structural_Density", value=0.0027)])
        self.library = Obj(id="lib", name="Fusion Materials", materials=Collection([self.old, self.new]))
        self.app = Obj(materialLibraries=Collection([self.library]), userInterface=Obj(activeCommand="SelectCommand"))
        self.root = Obj()
        self.entities = {}
        self.design = Obj(rootComponent=self.root, findEntityByToken=lambda token: self.entities.get(token, []))
        self.owner = Obj(parentDesign=self.design)
        self.placements = []
        self.root.allOccurrencesByComponent = lambda component: self.placements if component is self.owner else []
        self.doc = Obj(name="Assembly", design=self.design, isActive=True, isSaved=False)
        self.native = Body(self.owner, self.old)
        self.owner.bRepBodies = [self.native]
        self.entities[self.native.entityToken] = [self.native]
        self.first = self.placement("one", "Module:1+Bracket:1")
        self.second = self.placement("two", "Module:2+Bracket:1")
        self.plans = EditPreviews()

    def placement(self, token, path):
        occ = Obj(entityToken=token, fullPathName=path, isValid=True, component=self.owner)
        self.placements.append(occ)
        self.entities[token] = [occ]
        proxy = Body(self.owner, None, native=self.native, context=occ)
        self.native.proxies[token] = proxy
        self.entities[proxy.entityToken] = [proxy]
        return occ

    def assign(self, expected=None, *, token="body:one", library_id="lib", material_id="al"):
        return assign_material(self.app, self.doc, "doc", {"entity_token": token, "library_id": library_id,
                                                         "material_id": material_id, "expected_change_id": expected}, self.plans)

    def test_preview_confirms_both_nested_placements_and_updates_mass_once(self):
        before = self.assign()
        self.assertEqual(before["status"], "preview")
        self.assertEqual(before["affected_placements"], [self.first.fullPathName, self.second.fullPathName])
        self.assertEqual(self.native.writes, [])
        self.assertEqual(before["mass_kg"], 0.00785)
        after = self.assign(before["change_id"])
        self.assertEqual((after["status"], after["mass_kg"]), ("assigned", 0.0027))
        self.assertEqual(self.native.writes, [self.new])
        self.assertEqual(self.assign()["status"], "already_assigned")

    def test_active_design_and_no_fusion_command_required_for_apply(self):
        self.doc.isActive = False
        plan = self.assign()
        with self.assertRaisesRegex(InspectionError, "activate the target"):
            self.assign(plan["change_id"])
        self.doc.isActive = True
        self.app.userInterface.activeCommand = "Extrude"
        with self.assertRaisesRegex(InspectionError, "finish the current Fusion command"):
            self.assign(plan["change_id"])
        self.assertEqual(self.native.writes, [])

    def test_same_path_replacement_does_not_inherit_confirmation(self):
        expected = self.assign()["change_id"]
        self.placements.remove(self.second)
        self.placement("new token", self.second.fullPathName)
        with self.assertRaisesRegex(InspectionError, "Preview the assignment again"):
            self.assign(expected)
        self.assertEqual(self.native.writes, [])

    def test_body_revision_changes_invalidate_the_preview_without_writing(self):
        plan = self.assign()
        self.native.revisionId = "new revision"
        with self.assertRaisesRegex(InspectionError, "Preview the assignment again"):
            self.assign(plan["change_id"])
        self.assertEqual(self.native.writes, [])

    def test_preview_can_only_apply_once_even_if_material_is_manually_restored(self):
        plan = self.assign()
        self.assign(plan["change_id"])
        self.native._material = self.old
        with self.assertRaisesRegex(InspectionError, "Preview the assignment again"):
            self.assign(plan["change_id"])
        self.assertEqual(self.native.writes, [self.new])

    def test_linked_and_stale_material_references_decline_without_writes(self):
        with self.assertRaisesRegex(InspectionError, "library is unavailable"):
            self.assign(library_id="missing")
        with self.assertRaisesRegex(InspectionError, "material is unavailable"):
            self.assign(material_id="missing")
        self.owner.parentDesign = Obj()
        with self.assertRaisesRegex(InspectionError, "Open the source design"):
            self.assign()
        self.assertEqual(self.native.writes, [])

    def test_root_body_is_independent_of_placements(self):
        self.design.rootComponent = self.owner
        expected = self.assign(token="definition")
        self.assertEqual(expected["affected_placements"], [])
        applied = self.assign(expected["change_id"], token="definition")
        self.assertEqual(applied["mass_kg"], 0.0027)

    def test_wrong_postwrite_material_does_not_report_success(self):
        self.native.on_write = lambda: setattr(self.native, "_material", self.old)
        with self.assertRaisesRegex(RuntimeError, "exact material on the body definition"):
            self.assign(self.assign()["change_id"])

    def test_same_name_and_id_are_not_enough_for_an_edited_local_material(self):
        local = Obj(id=self.new.id, name=self.new.name, isValid=True, mass_kg=0.00405,
                    materialProperties=[Obj(id="structural_Density", value=0.00405)])
        self.native._material = local
        plan = self.assign()
        self.assertEqual(plan["status"], "preview")
        self.assertEqual(plan["previous_mass_kg"], 0.00405)
        self.native.on_write = lambda: setattr(self.native, "_material", local)
        with self.assertRaisesRegex(RuntimeError, "exact material on the body definition"):
            self.assign(plan["change_id"])

    def test_search_prioritizes_exact_names_and_pages_loaded_libraries(self):
        entries = [Obj(id=str(i), name=f"Aluminum 6061 variant {i}") for i in range(51)]
        self.library.materials.items.extend(entries)
        same_name = Obj(id="another", name="Aluminum 6061")
        self.app.materialLibraries.items.append(Obj(id="other", name="User Materials", materials=Collection([same_name])))
        first = search_materials(self.app, "  ALUMINUM  6061 ", 0)
        self.assertEqual((first["next_offset"], first["total"]), (50, 53))
        self.assertEqual([(entry["material_id"], entry["exact"]) for entry in first["entries"][:2]],
                         [("al", True), ("another", True)])
        second = search_materials(self.app, "Aluminum 6061", 50)
        self.assertEqual((len(second["entries"]), second["next_offset"]), (3, None))
        self.assertFalse(set(row["material_id"] for row in first["entries"]).intersection(
                         row["material_id"] for row in second["entries"]))

    def test_args_reject_nonexact_fields(self):
        args = {"entity_token": "body:one", "library_id": "lib", "material_id": "al", "expected_change_id": None}
        self.assertTrue(valid_assignment_arguments(args))
        for bad in (args | {"expected_change_id": 1}, args | {"material_id": " "}, args | {"extra": True}):
            self.assertFalse(valid_assignment_arguments(bad))

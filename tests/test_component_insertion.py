import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from adapter.JusCADAdapter.component_insertion import insert_linked_component, valid_arguments
from adapter.JusCADAdapter.inspection import InspectionError


class Matrix:
    translation = (0, 0, 0)

    def asArray(self):
        x, y, z = self.translation
        return [1, 0, 0, x, 0, 1, 0, y, 0, 0, 1, z, 0, 0, 0, 1]


class Occurrences(list):
    pass


class ComponentInsertionTests(unittest.TestCase):
    def setUp(self):
        core = Obj(Matrix3D=Obj(create=Matrix), Vector3D=Obj(create=lambda *axes: axes))
        fusion = Obj(DesignIntentTypes=Obj(PartDesignIntentType="part"))
        modules = patch.dict("sys.modules", {"adsk.core": core, "adsk.fusion": fusion})
        modules.start()
        self.addCleanup(modules.stop)
        project = Obj(id="project")
        self.source = Obj(id="part", versionId="part-v2", name="Bracket", isComplete=True, fileExtension="f3d",
                          parentProject=project, isConfiguredDesign=False, isConfiguration=False)
        self.occurrences = Occurrences([Obj(fullPathName="Existing:1")])
        self.occurrences.addByInsert = Mock(side_effect=self.add)
        design = Obj(designIntent="hybrid", rootComponent=Obj(occurrences=self.occurrences),
                     computeAll=Mock(return_value=True))
        self.doc = Obj(isSaved=True, dataFile=Obj(id="assembly", isReadOnly=False, parentProject=project),
                       design=design, save=Mock())
        self.data = Obj(findFileById=Mock(return_value=self.source))
        self.arguments = {"source_version_id": "part-v2", "offset_mm": None}

    def add(self, source, transform, linked):
        result = Obj(fullPathName="Bracket:1", isValid=True, isReferencedComponent=linked,
                     documentReference=Obj(dataFile=source), transform2=transform)
        self.occurrences.append(result)
        return result

    def test_insert_links_exact_version_in_root_and_converts_offset(self):
        for value, expected in ((None, [0, 0, 0]), ([12.5, -20, 5], [12.5, -20, 5])):
            with self.subTest(offset=value):
                result = insert_linked_component(self.data, self.doc, self.arguments | {"offset_mm": value})
                self.assertEqual(result, {"occurrence_path": "Bracket:1", "source_name": "Bracket",
                                          "source_version_id": "part-v2", "offset_mm": expected})
                source, transform, linked = self.occurrences.addByInsert.call_args.args
                self.assertIs(source, self.source)
                self.assertTrue(linked)
                self.assertEqual(transform.translation, tuple(axis / 10 for axis in expected))
                self.occurrences.pop()
        self.doc.save.assert_not_called()

    def test_preflight_refusals_leave_occurrences_untouched(self):
        for owner, field, value, message in (
            (self.doc, "isSaved", False, "Save the target"),
            (self.doc.dataFile, "isReadOnly", True, "read-only"),
            (self.doc.design, "designIntent", "part", "Part designs"),
            (self.source, "parentProject", Obj(id="other"), "same Fusion project"),
            (self.source, "id", "assembly", "link to itself"),
            (self.source, "versionId", "part-v3", "discovered version"),
            (self.source, "isComplete", False, "fully processed"),
            (self.source, "fileExtension", "step", "Fusion design"),
            (self.source, "isConfiguredDesign", True, "configuration table"),
        ):
            with self.subTest(field=field), patch.object(owner, field, value):
                with self.assertRaisesRegex(InspectionError, "did not start: .*" + message):
                    insert_linked_component(self.data, self.doc, self.arguments)
        self.occurrences.addByInsert.assert_not_called()
        self.assertEqual(len(self.occurrences), 1)

    def test_unverified_insert_is_not_retried(self):
        def wrong_pose(*args):
            placed = self.add(*args)
            placed.transform2 = Matrix()
            return placed

        self.occurrences.addByInsert.side_effect = wrong_pose
        with self.assertRaisesRegex(RuntimeError, "placement could not be verified"):
            insert_linked_component(self.data, self.doc, self.arguments | {"offset_mm": [10, 0, 0]})
        self.occurrences.addByInsert.assert_called_once()
        self.doc.save.assert_not_called()

    def test_duplicate_browser_paths_do_not_prevent_insertion(self):
        self.occurrences.extend([Obj(fullPathName="Existing:1"), Obj(fullPathName="Bracket:1")])
        result = insert_linked_component(self.data, self.doc, self.arguments)
        self.assertEqual(result["occurrence_path"], "Bracket:1")
        self.assertEqual([item.fullPathName for item in self.occurrences],
                         ["Existing:1", "Existing:1", "Bracket:1", "Bracket:1"])

    def test_protocol_rejects_invalid_offsets(self):
        self.assertTrue(valid_arguments(self.arguments))
        self.assertTrue(valid_arguments(self.arguments | {"offset_mm": [1, -2.5, 0]}))
        for offset in ([1, 2], [1, 2, 3, 4], [True, 0, 0], [0, float("inf"), 0], [10**600, 0, 0], "origin"):
            self.assertFalse(valid_arguments(self.arguments | {"offset_mm": offset}))

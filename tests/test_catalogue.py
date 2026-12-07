import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from adapter.JusCADAdapter.files import catalogue, list_design_configurations
from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


def design(name, key):
    return Obj(name=name, fileExtension="f3d", id=key, versionId=key+"-v2", versionNumber=2)


class CatalogueTests(unittest.TestCase):
    def setUp(self):
        hub = Obj(dataProjects=[])
        self.project = Obj(name="Assembly", id="one", parentHub=hub)
        self.library = Obj(name="Library", id="two", parentHub=hub)
        for p in (self.project, self.library):
            hub.dataProjects.append(p)
            p.rootFolder = Obj(isRoot=True, id=p.id+"-root", dataFiles=[], dataFolders=[], parentProject=p)
        self.child = Obj(isRoot=False, parentFolder=self.library.rootFolder, parentProject=self.library,
                         name="Spare Parts", id="spares", dataFiles=[design("Pulley", "nested")], dataFolders=[])
        self.library.rootFolder.dataFolders.append(self.child)
        self.library.rootFolder.dataFiles.extend([design("Pulley", "first"), Obj(fileExtension="pdf")])
        self.data = Obj(activeProject=self.library, findFolderById=lambda key: self.child if key=="spares" else None)
        self.doc = Obj(isSaved=True, dataFile=Obj(parentProject=self.project))

    def read(self, tool, **args):
        return catalogue(self.data, self.doc, tool, dict({"offset": 0, "project": None}, **args))

    def test_scope_and_paths(self):
        self.assertEqual(self.read("search_designs", query="pulley")["entries"], [])
        hits = self.read("search_designs", query="PULLEY spare", project="Library")["entries"]
        self.assertEqual([(r["path"], r["version_id"]) for r in hits], [("Spare Parts/Pulley","nested-v2")])
        page = self.read("list_folder", project="two", folder_id=None)
        self.assertEqual([r["kind"] for r in page["entries"]], ["folder","design"])
        entries = self.read("list_folder", project=page["project_id"], folder_id=page["entries"][0]["folder_id"])["entries"]
        self.assertEqual(entries, hits)
        with self.assertRaises(InspectionError):
            self.read("list_folder", folder_id=self.child.id)
        with self.assertRaises(InspectionError):
            self.read("search_designs", project="Missing", query="pulley")

    def test_paging_and_unreadable_folders(self):
        class Denied:
            def __iter__(self):
                raise RuntimeError("offline")
        self.child.dataFiles = Denied()
        self.library.rootFolder.dataFiles = [design("Gear", str(i)) for i in range(140)]
        args = {"project": "Library", "query": "gear"}
        page = self.read("search_designs", **args)
        self.assertEqual(page["unreadable_collections"], 1)
        more = self.read("search_designs", **args, offset=page["next_offset"])
        self.assertIsNone(more["next_offset"])
        self.assertEqual(len({r["version_id"] for r in page["entries"]+more["entries"]}),140)


class ConfigurationDiscoveryTests(unittest.TestCase):
    def setUp(self):
        fusion = Obj(ConfigurationTopTable=Obj(cast=lambda table: table))
        modules = patch.dict("sys.modules", {"adsk.fusion": fusion})
        modules.start()
        self.addCleanup(modules.stop)
        self.file = design("Pulley", "pulley")
        self.latest = design("Pulley", "pulley")
        self.latest.versionId = "pulley-v3"
        self.latest.versionNumber = 3
        self.latest.isConfiguredDesign = True
        self.latest.isConfiguration = False
        self.latest.isComplete = True
        self.file.latestVersion = self.latest
        self.data = Obj(findFileById=lambda key: self.file if key == "pulley" else None)
        self.set_rows([Obj(name="20 mm", id="row-a"), Obj(name="40 mm", id="row-b")])

    def set_rows(self, rows):
        self.latest.configurationTable = Obj(rows=Obj(count=len(rows), item=rows.__getitem__))

    def read(self, offset=0, expected=None):
        return list_design_configurations(self.data, "pulley", offset, expected)

    def test_latest_closed_configuration_and_ordinary_design(self):
        result = self.read()
        self.assertEqual(result, {"file_id": "pulley", "name": "Pulley", "version_id": "pulley-v3",
                                  "version": 3, "configured": True, "total": 2, "next_offset": None,
                                  "configurations": [{"name": "20 mm", "row_id": "row-a"},
                                                     {"name": "40 mm", "row_id": "row-b"}]})
        self.latest.isConfiguredDesign = False
        del self.latest.configurationTable
        self.assertEqual(self.read(), result | {"configured": False, "total": 0, "configurations": []})

    def test_pages_stop_at_budget_and_stay_on_exact_version(self):
        self.set_rows([Obj(name=f"{i}-" + "孔" * 240, id=f"row-{i}") for i in range(137)])
        offset, seen = 0, []
        while offset is not None:
            page = self.read(offset, "pulley-v3")
            self.assertLessEqual(json_size(page), MAX_BYTES)
            self.assertEqual(page["total"], 137)
            self.assertLessEqual(len(page["configurations"]), 100)
            seen += [row["row_id"] for row in page["configurations"]]
            offset = page["next_offset"]
        self.assertEqual(seen, [f"row-{i}" for i in range(137)])
        with self.assertRaisesRegex(InspectionError, "version changed"):
            self.read(1, "pulley-v2")
        self.assertIsNone(self.read(137)["next_offset"])

    def test_distinguishes_unusable_sources_and_incomplete_tables(self):
        self.latest.isComplete = False
        with self.assertRaisesRegex(InspectionError, "still processing"):
            self.read()
        self.latest.isComplete = True
        self.latest.isConfiguration = True
        with self.assertRaisesRegex(InspectionError, "configured source"):
            self.read()
        self.latest.isConfiguration = False
        self.latest.configurationTable = None
        with self.assertRaisesRegex(InspectionError, "saved configuration table"):
            self.read()
        self.set_rows([])
        with self.assertRaisesRegex(InspectionError, "saved configuration table"):
            self.read()
        self.set_rows([Obj(name="", id="row")])
        with self.assertRaisesRegex(InspectionError, "saved configuration row"):
            self.read()
        self.set_rows([Obj(name="孔" * MAX_BYTES, id="row")])
        with self.assertRaisesRegex(InspectionError, "row exceeds"):
            self.read()

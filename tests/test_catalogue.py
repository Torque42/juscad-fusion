import unittest
from types import SimpleNamespace as Obj

from adapter.JusCADAdapter.files import catalogue
from adapter.JusCADAdapter.inspection import InspectionError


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

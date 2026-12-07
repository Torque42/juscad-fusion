import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from adapter.JusCADAdapter import component_links
from adapter.JusCADAdapter.component_links import list_component_links
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


ONLINE = Obj(isOffLine=False)


class Inventory:
    def __init__(self, items):
        self.items = items
        self.count = len(items)

    def item(self, index):
        item = self.items[index]
        if item is None:
            raise RuntimeError("Occurrence unavailable")
        return item


class Nested(Obj):
    @property
    def documentReference(self):
        raise RuntimeError("Cannot read references in this context")


def document(*items):
    root = Obj(allOccurrences=Inventory(items))
    return Obj(name="Assembly", design=Obj(rootComponent=root))


def file(lineage, current=1, latest=2, complete=True):
    return Obj(id=lineage, name=lineage, versionNumber=current,
               latestVersion=Obj(id=lineage, versionNumber=latest, isComplete=complete))


def ordinary(path, source, flag=False):
    return Obj(fullPathName=path, isReferencedComponent=True, isConfiguration=False,
               documentReference=Obj(dataFile=source, isOutOfDate=flag))


class ComponentLinkTests(unittest.TestCase):
    def test_configured_source_and_fusion_flag_are_independent_in_nested_and_top_level_links(self):
        plain = file("Plaque")
        config = file("Swappable bracket")
        loaded = Obj(parentDesign=Obj(parentDocument=Obj(dataFile=plain)))
        cfg = {"isReferencedComponent": True, "isConfiguration": True, "configuredDataFile": config}
        doc = document(
            ordinary("Plaque:1", plain, True),
            Obj(fullPathName="Wide:1", configurationRow=Obj(name="Wide"), **cfg,
                documentReference=Obj(isOutOfDate=False, dataFile=file("Wide generated", latest=1))),
            Nested(fullPathName="Frame:1+Plaque:1", isReferencedComponent=True, isConfiguration=False, component=loaded),
            Nested(fullPathName="Frame:1+Narrow:1", configurationRow=Obj(name="Narrow"), **cfg),
            ordinary("Frame:1", file("Frame", latest=1)),
            Obj(isReferencedComponent=False),
            None,
        )
        page = list_component_links(ONLINE, doc, "attention", 0)
        self.assertEqual((page["total_links"], page["matching"], page["unreadable_occurrences"]), (5, 4, 1))
        self.assertEqual([(row["occurrence_path"], row["source_name"], row["configuration"],
                           row["linked_version"], row["latest_version"], row["source_status"], row["fusion_out_of_date"])
                          for row in page["entries"]], [
            ("Plaque:1", "Plaque", None, 1, 2, "newer", True),
            ("Wide:1", "Swappable bracket", "Wide", 1, 2, "newer", False),
            ("Frame:1+Plaque:1", "Plaque", None, 1, 2, "newer", None),
            ("Frame:1+Narrow:1", "Swappable bracket", "Narrow", 1, 2, "newer", None),
        ])
        self.assertEqual(list_component_links(ONLINE, doc, "all", 0)["entries"][-1]["source_status"], "current")

    def test_unverified_versions_and_native_flags_still_need_attention(self):
        wrong = file("wrong")
        wrong.latestVersion.id = "other"
        doc = document(ordinary("Incomplete:1", file("Incomplete", complete=False)),
                       ordinary("Older metadata:1", file("Stale cache", current=3, latest=2)),
                       ordinary("Wrong lineage:1", wrong),
                       ordinary("Flagged:1", file("Current", latest=1), True),
                       Obj(fullPathName="Unknown:1", isReferencedComponent=True))
        rows = list_component_links(ONLINE, doc, "attention", 0)["entries"]
        self.assertEqual([row["source_status"] for row in rows],
                         ["unverified", "unverified", "unverified", "current", "unverified"])
        self.assertEqual([row["latest_version"] for row in rows], [2, None, None, 1, None])
        self.assertTrue(rows[3]["fusion_out_of_date"])

    def test_paged_filter_skips_current_links_and_caches_per_source_for_this_call(self):
        current = file("current", latest=1)
        shared = file("part", current=1)
        same_source_newer = file("part", current=2)
        doc = document(ordinary("newest copy", same_source_newer),
                       ordinary("not matched", current),
                       *(ordinary(f"copy:{i}", shared) for i in range(120)))
        with patch.object(component_links, "_latest", wraps=component_links._latest) as read:
            page = list_component_links(ONLINE, doc, "attention", 0)
        self.assertEqual(read.call_count, 2)
        self.assertEqual((page["total_links"], page["matching"], page["next_offset"]), (122, 120, 102))
        self.assertEqual(page["entries"][0]["occurrence_path"], "copy:0")
        tail = list_component_links(ONLINE, doc, "attention", page["next_offset"])
        self.assertEqual(len(tail["entries"]), 20)
        self.assertEqual(tail["entries"][0]["occurrence_path"], "copy:100")
        self.assertIsNone(tail["next_offset"])

    def test_oversize_path_does_not_block_later_rows(self):
        source = file("Plate")
        doc = document(ordinary("Long path:" + "子" * MAX_BYTES, source), ordinary("Plate:2", source))
        page = list_component_links(ONLINE, doc, "all", 0)
        self.assertLessEqual(json_size(page), MAX_BYTES)
        self.assertTrue(page["entries"][0]["metadata_omitted"])
        self.assertEqual(page["entries"][0]["source_status"], "newer")
        self.assertEqual(page["entries"][1]["occurrence_path"], "Plate:2")
        self.assertIsNone(page["next_offset"])

    def test_later_source_metadata_repairs_an_earlier_failed_lookup(self):
        class Unavailable(Obj):
            @property
            def latestVersion(self):
                raise RuntimeError("Lookup failed")

        unavailable = Unavailable(id="plate", name="Plate", versionNumber=1)
        healthy = file("plate")
        placements = (ordinary("Plate:1", unavailable), ordinary("Plate:2", healthy))
        for order in (placements, placements[::-1]):
            result = list_component_links(ONLINE, document(*order), "attention", 0)
            self.assertEqual([(r["latest_version"], r["source_status"]) for r in result["entries"]],
                             [(2, "newer"), (2, "newer")])
        doc = document(ordinary("甲" * 6000, healthy), ordinary("乙" * 6000, unavailable))
        first = list_component_links(ONLINE, doc, "all", 0)
        self.assertEqual(first["next_offset"], 1)
        second = list_component_links(ONLINE, doc, "all", first["next_offset"])
        self.assertEqual(second["entries"][0]["latest_version"], 2)
        self.assertEqual(second["entries"][0]["source_status"], "newer")

    def test_loaded_newer_version_disproves_cached_latest_for_the_whole_lineage(self):
        first = file("Plate", current=2, latest=2)
        second = file("Plate", current=3, latest=2)
        doc = document(ordinary("Plate:1", first), ordinary("Plate:2", second))
        for view in ("attention", "all"):
            page = list_component_links(ONLINE, doc, view, 0)
            self.assertEqual(page["matching"], 2)
            self.assertEqual([(r["linked_version"], r["latest_version"], r["source_status"])
                              for r in page["entries"]], [(2, None, "unverified"), (3, None, "unverified")])

    def test_offline_or_unknown_connection_cannot_verify_a_cached_latest_version(self):
        doc = document(ordinary("Plate:1", file("Plate", latest=1), True))
        for app, online in ((Obj(isOffLine=True), False), (Obj(), None)):
            with patch.object(component_links, "_latest", wraps=component_links._latest) as latest:
                page = list_component_links(app, doc, "attention", 0)
            self.assertIs(page["fusion_online"], online)
            latest.assert_not_called()
            row, = page["entries"]
            self.assertEqual((row["linked_version"], row["latest_version"], row["source_status"]), (1, None, "unverified"))
            self.assertTrue(row["fusion_out_of_date"])

    def test_earlier_status_change_does_not_skip_current_continuation(self):
        changing = file("Changing")
        plate = file("Plate")
        doc = document(ordinary("Changing:1", changing),
                       *(ordinary(f"Plate:{i}", plate) for i in range(101)))
        first = list_component_links(ONLINE, doc, "attention", 0)
        self.assertEqual(first["next_offset"], 100)
        changing.versionNumber = 2
        second = list_component_links(ONLINE, doc, "attention", first["next_offset"])
        self.assertEqual([row["occurrence_path"] for row in second["entries"]], ["Plate:99", "Plate:100"])
        self.assertEqual(second["matching"], 101)
        self.assertIsNone(second["next_offset"])

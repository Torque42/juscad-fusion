import sys
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from adapter.JusCADAdapter import assembly_checks
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


HEALTH = Obj(HealthyFeatureHealthState=0, WarningFeatureHealthState=1, ErrorFeatureHealthState=2,
             SuppressedFeatureHealthState=3, RolledBackFeatureHealthState=4)


class UnreadableEndpoint(Obj):
    @property
    def occurrenceTwo(self):
        raise RuntimeError("Fusion could not read the second endpoint")


class OnlySuppression(Obj):
    @property
    def healthState(self):
        raise AssertionError("A suppression-only check read joint health")


class UnreadableStandardJoints(Obj):
    @property
    def allJoints(self):
        raise RuntimeError("Fusion could not read the standard joints")


class AssemblyChecksTests(unittest.TestCase):
    def setUp(self):
        fusion = Obj(FeatureHealthStates=HEALTH)
        mock = patch.dict(sys.modules, {"adsk": Obj(fusion=fusion), "adsk.fusion": fusion})
        mock.start()
        self.addCleanup(mock.stop)
        self.by_token = {}
        self.root = Obj(allJoints=[], allAsBuiltJoints=[], bRepBodies=[], allOccurrences=Obj(count=0))
        self.doc = Obj(name="Assembly", design=Obj(rootComponent=self.root,
                       findEntityByToken=lambda token: self.by_token.get(token, [])))

    def entry(self, token, cls=Obj, **fields):
        entity = cls(entityToken=token, isValid=True, **fields)
        self.by_token[token] = [entity]
        return entity

    def check(self, checks):
        return assembly_checks.check_assembly(self.doc, "a", checks)["checks"]

    def test_null_runs_all_empty_is_invalid_and_only_requested_checks_read_fusion(self):
        with patch.object(assembly_checks, "interference_findings", return_value=("all_visible", 0, [], [])) as overlap:
            with patch.object(assembly_checks, "duplicate_placement_findings", return_value=(0, [], [])) as duplicate:
                reports = self.check(None)
                self.assertEqual(tuple(reports), assembly_checks.CHECKS)
                self.assertTrue(all(report["complete"] for report in reports.values()))
                overlap.assert_called_once()
                duplicate.assert_called_once()
                overlap.reset_mock()
                duplicate.reset_mock()
                self.assertEqual(tuple(self.check(["joint_health", "joint_health"])), ("joint_health",))
                overlap.assert_not_called()
                duplicate.assert_not_called()
                for bad in ([], ["floating"], [{"unknown": True}], "interference"):
                    with self.assertRaisesRegex(ValueError, "invalid_assembly_checks"):
                        self.check(bad)

    def test_joint_health_distinguishes_root_missing_and_unreadable_and_keeps_diagnostics(self):
        first = self.entry("pin", fullPathName="Pin:1")
        origin = Obj(parentComponent=self.root, assemblyContext=None, isValid=True)
        standard = self.entry("standard", name="Root joint", assemblyContext=None, occurrenceOne=None,
                              geometryOrOriginOne=origin, occurrenceTwo=first, healthState=1, isSuppressed=False,
                              errorOrWarningMessage="Fusion warning")
        missing = self.entry("missing", name="Missing geometry", assemblyContext=None,
                             occurrenceOne=first, occurrenceTwo=None, geometryOrOriginTwo=None,
                             healthState=0, isSuppressed=False)
        unreadable = self.entry("broken", UnreadableEndpoint, name="Broken joint", assemblyContext=None,
                                occurrenceOne=first, healthState=2, isSuppressed=False,
                                errorOrWarningMessage="Fusion error")
        inactive = self.entry("inactive", name="Rolled back", healthState=4, isSuppressed=False)
        suppressed = self.entry("suppressed", name="Suppressed", assemblyContext=None, occurrenceOne=first,
                                occurrenceTwo=first, healthState=2, isSuppressed=True)
        self.root.allJoints = [standard, missing, inactive, suppressed]
        self.root.allAsBuiltJoints = [unreadable]
        reports = self.check(["joint_health", "suppressed_joints"])
        health = reports["joint_health"]
        self.assertFalse(health["complete"])
        self.assertEqual(health["checked_joints"], 3)
        self.assertEqual(health["total_findings"], 3)
        roots, absent, failure = health["findings"]
        self.assertEqual((roots["fusion_health"], roots["diagnostic"]), ("warning", "Fusion warning"))
        self.assertEqual([end["state"] for end in roots["endpoints"]], ["root", "occurrence"])
        self.assertEqual(roots["endpoints"][1]["ref"], {"document_id": "a", "entity_token": "pin"})
        self.assertEqual((absent["endpoints"][1]["state"], absent["fusion_health"]), ("missing", "healthy"))
        self.assertEqual((failure["endpoints"][1]["state"], failure["severity"]), ("unreadable", "error"))
        self.assertEqual(health["issues"], [{"source": "as_built", "index": 0, "reason": "endpoint_unreadable", "endpoint": 2}])
        suppression = reports["suppressed_joints"]
        self.assertTrue(suppression["complete"])
        self.assertEqual(suppression["checked_joints"], 5)
        self.assertEqual([(joint["name"], joint["severity"]) for joint in suppression["findings"]],
                         [("Suppressed", "info")])

    def test_null_as_built_endpoint_can_mean_root_and_is_reported_as_ambiguous(self):
        occurrence = self.entry("pin", fullPathName="Pin:1")
        self.root.allAsBuiltJoints = [
            self.entry(f"joint-{i}", name=f"As-built {i}", assemblyContext=None, isSuppressed=suppressed,
                       occurrenceOne=None, occurrenceTwo=occurrence, healthState=0)
            for i, suppressed in enumerate((False, True))
        ]
        reports = self.check(["joint_health", "suppressed_joints"])
        for check, index in (("joint_health", 0), ("suppressed_joints", 1)):
            report = reports[check]
            self.assertFalse(report["complete"])
            finding, = report["findings"]
            self.assertEqual(finding["endpoints"][0], {"state": "ambiguous", "path": None, "ref": None})
            self.assertEqual(finding["endpoints"][1]["ref"]["entity_token"], "pin")
            self.assertEqual(report["issues"], [{"source": "as_built", "index": index,
                                                 "reason": "endpoint_ambiguous", "endpoint": 1}])
        self.assertEqual(reports["suppressed_joints"]["findings"][0]["severity"], "info")

    def test_suppressed_joint_with_unreadable_endpoint_or_path_keeps_available_evidence(self):
        occurrence = self.entry("pin", fullPathName="Pin:1")
        unreadable = self.entry("one", UnreadableEndpoint, name="Unreadable endpoint", assemblyContext=None,
                                isSuppressed=True, occurrenceOne=occurrence)
        component = Obj()
        local = Obj(name="Pin:1", nativeObject=None, sourceComponent=component, isValid=True)
        placement = Obj(fullPathName=85, component=component,
                        childOccurrences=Obj(itemByName=lambda name: occurrence))
        invalid_path = self.entry("two", name="Unreadable path", assemblyContext=placement, isSuppressed=True,
                                  nativeObject=Obj(occurrenceOne=local, occurrenceTwo=local))
        self.root.allAsBuiltJoints = [unreadable, invalid_path]
        reports = self.check(["duplicate_placements", "suppressed_joints"])
        self.assertTrue(reports["duplicate_placements"]["complete"])
        report = reports["suppressed_joints"]
        self.assertFalse(report["complete"])
        first, second = report["findings"]
        self.assertEqual(first["endpoints"][1]["state"], "unreadable")
        self.assertEqual(first["endpoints"][0]["ref"]["entity_token"], "pin")
        self.assertIsNone(second["assembly_path"])
        self.assertEqual(second["endpoints"][0]["ref"]["entity_token"], "pin")
        self.assertEqual([item["reason"] for item in report["issues"]], ["endpoint_unreadable", "joint_path_unavailable"])

    def test_suppression_only_keeps_partial_inventory_and_does_not_read_health(self):
        occurrence = self.entry("pin", fullPathName="Pin:1")
        joint = self.entry("suppressed", OnlySuppression, name="Quiet", assemblyContext=None, isSuppressed=True,
                           occurrenceOne=occurrence, occurrenceTwo=occurrence)
        self.doc.design.rootComponent = UnreadableStandardJoints(allAsBuiltJoints=[joint, None])
        report = self.check(["suppressed_joints"])["suppressed_joints"]
        self.assertFalse(report["complete"])
        self.assertEqual(report["checked_joints"], 1)
        self.assertEqual(report["total_findings"], 1)
        self.assertEqual(report["findings"][0]["ref"]["entity_token"], "suppressed")
        self.assertEqual([issue["reason"] for issue in report["issues"]],
                         ["inventory_unavailable", "joint_unavailable"])

    def test_nested_joint_proxy_uses_endpoints_from_its_own_placement(self):
        component = Obj()
        local = self.entry("native-pin", name="Pin:1", nativeObject=None, sourceComponent=component)
        origin = Obj(isValid=True, entityOne=Obj(isValid=True, assemblyContext=None, parentComponent=component))
        definition = Obj(occurrenceOne=local, occurrenceTwo=None, geometryOrOriginTwo=origin)
        for index in (1, 2):
            child = self.entry(f"pin-{index}", fullPathName=f"Sub:{index}+Pin:1")
            placement = self.entry(f"sub-{index}", fullPathName=f"Sub:{index}", component=component,
                                   childOccurrences=Obj(itemByName=lambda name, child=child: child if name == "Pin:1" else None))
            joint = self.entry(f"joint-{index}", name="Inner", assemblyContext=placement, nativeObject=definition,
                               occurrenceOne=None, occurrenceTwo=None, isSuppressed=False, healthState=1,
                               errorOrWarningMessage="A nested warning")
            self.root.allJoints.append(joint)
        report = self.check(["joint_health"])["joint_health"]
        self.assertTrue(report["complete"])
        for index, row in enumerate(report["findings"], 1):
            self.assertEqual([endpoint["path"] for endpoint in row["endpoints"]], [f"Sub:{index}+Pin:1", f"Sub:{index}"])
            self.assertEqual([endpoint["ref"]["entity_token"] for endpoint in row["endpoints"]],
                             [f"pin-{index}", f"sub-{index}"])

    def test_as_built_health_and_message_can_come_from_its_timeline_object(self):
        end = self.entry("pin", fullPathName="Pin:1")
        joint = self.entry("as-built", name="As built warning", isSuppressed=False, assemblyContext=None,
                           timelineObject=Obj(healthState=1, errorOrWarningMessage="Fusion timeline warning"),
                           occurrenceOne=end, occurrenceTwo=end)
        self.root.allAsBuiltJoints = [joint]
        report = self.check(["joint_health"])["joint_health"]
        self.assertTrue(report["complete"])
        self.assertEqual(report["checked_joints"], 1)
        self.assertEqual(report["findings"][0]["fusion_health"], "warning")
        self.assertEqual(report["findings"][0]["diagnostic"], "Fusion timeline warning")

    def test_large_preview_preserves_each_summary_and_distinguishes_display_from_execution(self):
        path = "齒輪" * 800
        pairs = [{"first": {"path": path, "body": str(i), "ref": None},
                  "second": {"path": "Rail:1", "body": "Rail", "ref": None}, "volume_mm3": 1.0} for i in range(30)]
        groups = [{"count": 30, "component_name": "Hub", "configuration": None,
                   "placements": [{"path": f"{path}:{i}", "ref": None} for i in range(30)]}]
        with patch.object(assembly_checks, "interference_findings", return_value=("all_visible", 40, pairs, [])):
            with patch.object(assembly_checks, "duplicate_placement_findings", return_value=(30, groups, [{"reason": "inventory_unavailable", "path": None}])):
                result = assembly_checks.check_assembly(self.doc, "a", None)
                one = self.check(["interference"])["interference"]
        self.assertLessEqual(json_size(result), MAX_BYTES)
        self.assertEqual(tuple(result["checks"]), assembly_checks.CHECKS)
        overlap = result["checks"]["interference"]
        duplicate = result["checks"]["duplicate_placements"]
        self.assertTrue(overlap["complete"])
        self.assertFalse(duplicate["complete"])
        self.assertGreater(overlap["omitted_findings"], 0)
        self.assertEqual(overlap["total_findings"], len(overlap["findings"]) + overlap["omitted_findings"])
        self.assertGreaterEqual(len(one["findings"]), len(overlap["findings"]))
        self.assertEqual(duplicate["total_issues"], 1)
        self.assertEqual(duplicate["total_findings"], 1)
        shown = sum(len(group["placements"]) for group in duplicate["findings"])
        self.assertEqual(shown + duplicate["omitted_placements"], 30)

    def test_full_preview_reuses_space_from_small_checks_in_the_same_call(self):
        endpoint = self.entry("pin", fullPathName="Pin:1")
        joint = self.entry("failure", name="Bad hinge", assemblyContext=None, isSuppressed=False, healthState=2,
                           occurrenceOne=endpoint, occurrenceTwo=endpoint, errorOrWarningMessage="Fusion error")
        self.root.allAsBuiltJoints = [joint]
        pairs = [{"first": {"path": "齒輪" * 400, "body": str(i), "ref": None},
                  "second": {"path": "Rail:1", "body": "Rail", "ref": None}, "volume_mm3": 1.0} for i in range(35)]
        with patch.object(assembly_checks, "interference_findings", return_value=("all_visible", 40, pairs, [])):
            result = assembly_checks.check_assembly(self.doc, "a", None)
        reports = result["checks"]
        self.assertEqual(tuple(reports), assembly_checks.CHECKS)
        self.assertEqual(reports["duplicate_placements"]["total_findings"], 0)
        self.assertEqual(reports["suppressed_joints"]["total_findings"], 0)
        self.assertEqual(reports["joint_health"]["findings"][0]["diagnostic"], "Fusion error")
        self.assertGreater(json_size(reports["interference"]), 3 * MAX_BYTES // 4)
        self.assertLessEqual(json_size(result), MAX_BYTES)

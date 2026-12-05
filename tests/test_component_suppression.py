"""Verify feature identity and inventory changes around Fusion's Remove API."""

import json
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from adapter.JusCADAdapter.component_suppression import (
    OCCURRENCE_TYPE, InspectionError, SuppressionUnverified, set_component_suppression, suppressed_occurrences,
)


class Empty(list):
    @property
    def count(self):
        return len(self)


def body(name="Plate", volume=10):
    lo = SimpleNamespace(x=0, y=0, z=0)
    hi = SimpleNamespace(x=1, y=2, z=5)
    box = SimpleNamespace(minPoint=lo, maxPoint=hi)
    return SimpleNamespace(name=name, volume=volume, area=20, isSolid=True, preciseBoundingBox=box,
                           faces=Empty([object()]), edges=Empty([object()]))


class Timeline:
    def __init__(self, design):
        self.design = design
        self.markerPosition = 2

    @property
    def count(self):
        return 2 + len(self.design.removes)

    def moveToEnd(self):
        self.markerPosition = self.count
        return True

    def __iter__(self):
        return iter([*self.design.entries, *(f.timelineObject for f in self.design.removes)])


class Placement:
    def __init__(self, token, path, component, x):
        self.entityToken = token
        self.fullPathName = path
        self.component = component
        self.objectType = OCCURRENCE_TYPE
        self.assemblyContext = None
        self.isVisible = True
        self.isLightBulbOn = True
        self.isGrounded = False
        self.isGroundToParent = False
        self.bRepBodies = Empty([body()])
        self.childOccurrences = Empty()
        self.transform2 = SimpleNamespace(asArray=lambda: [x] * 16)


class Remove:
    def __init__(self, design, occurrence, index):
        self.design = design
        self.itemToRemove = occurrence
        self.index = index
        self.isSuppressed = False
        self.tag = None
        self.timelineObject = self
        self.name = "Remove"
        self.isGroup = self.isRolledBack = False
        self.attributes = SimpleNamespace(add=self.tag_add, itemByName=lambda *_: self.tag)

    @property
    def healthState(self):
        return 3 if self.isSuppressed else 0

    def rollTo(self, before):
        assert before
        self.design.timeline.markerPosition = self.index
        return True

    def tag_add(self, group, name, value):
        self.tag = SimpleNamespace(value=value)
        return self.tag

    def deleteMe(self):
        self.design.removes.remove(self)
        self.design.end()
        return True


class FakeDesign:
    def __init__(self):
        component = SimpleNamespace(id="bracket", sketches=[])
        self.target = Placement("token2", "Bracket:2", component, 2)
        self.sibling = Placement("token1", "Bracket:1", component, 1)
        self.removes = Removes(self)
        self.timeline = Timeline(self)
        self.entries = [SimpleNamespace(name=name, healthState=0, isGroup=False, errorOrWarningMessage="")
                        for name in ("Solid plate", "Downstream feature")]
        self.bRepBodies = Empty()
        self.rootComponent = self
        self.rootComponent.features = SimpleNamespace(removeFeatures=self.removes)
        self.id = "root"
        self.sketches = []
        self.activeOccurrence = self.activeEditObject = None
        self.snapshots = SimpleNamespace(hasPendingSnapshot=False)
        self.designType = 1

    def computeAll(self):
        return True

    def end(self):
        return self.timeline.moveToEnd()

    @property
    def occurrences(self):
        removed = [f.itemToRemove for f in self.removes if not f.isSuppressed and self.timeline.markerPosition > f.index]
        return [placement for placement in (self.sibling, self.target) if placement not in removed]

    allOccurrences = occurrences

    def findEntityByToken(self, token):
        return [p for p in self.occurrences if p.entityToken == token]


class Removes(list):
    def __init__(self, design):
        self.design = design

    def add(self, occurrence):
        item = Remove(self.design, occurrence, self.design.timeline.count)
        self.append(item)
        self.design.end()
        return item


class Selections(Empty):
    def item(self, index):
        return SimpleNamespace(entity=self[index])

    def add(self, entity):
        if not getattr(entity, "isValid", True):
            return False
        self.append(entity)
        return True


class SuppressionTests(unittest.TestCase):
    def setUp(self):
        self.design = FakeDesign()
        self.doc = SimpleNamespace(design=self.design, isSaved=False, isActive=False)
        self.ui = SimpleNamespace(activeCommand="SelectCommand", activeSelections=Selections())
        fusion = ModuleType("adsk.fusion")
        fusion.DesignTypes = SimpleNamespace(ParametricDesignType=1)
        fusion.TimelineGroup = SimpleNamespace(cast=lambda item: item)
        fusion.FeatureHealthStates = SimpleNamespace(HealthyFeatureHealthState=0, WarningFeatureHealthState=1,
                                                    ErrorFeatureHealthState=2, SuppressedFeatureHealthState=3)
        modules = patch.dict(sys.modules, {"adsk.fusion": fusion})
        modules.start()
        self.addCleanup(modules.stop)
        guard = patch("adapter.JusCADAdapter.component_suppression.check_independent")
        self.guard = guard.start()
        self.addCleanup(guard.stop)

    def edit(self, desired, **ref):
        return set_component_suppression(self.doc, "doc", self.ui, {"suppressed": desired, **ref})

    def test_remove_repeat_restore_and_reuse_exact_feature(self):
        remove = self.edit(True, entity_token="token2")
        self.assertTrue(remove["changed"])
        suppression_id = remove["ref"]["suppression_id"]
        f, = self.design.removes
        self.assertEqual(self.design.occurrences, [self.design.sibling])
        self.assertEqual(self.edit(True, entity_token="token2"), remove | {"changed": False})
        self.assertEqual(suppressed_occurrences(self.design, {"document_id": "new"}), ([
            {"path": "Bracket:2", "ref": {"document_id": "new", "suppression_id": suppression_id}}
        ], 0))
        for desired, changed in ((True, False), (False, True), (False, False), (True, True)):
            actual = self.edit(desired, suppression_id=suppression_id)
            self.assertEqual((actual["path"], actual["suppressed"], actual["changed"], actual["siblings_verified"]),
                             ("Bracket:2", desired, changed, 1))
            self.assertEqual(self.design.removes, [f])
            self.assertEqual(self.design.target in self.design.occurrences, not desired)

    def test_wrong_native_target_and_duplicate_or_stale_tags_are_rejected(self):
        data = self.edit(True, entity_token="token2")
        identifier = data["ref"]["suppression_id"]
        feature, = self.design.removes
        with self.assertRaisesRegex(InspectionError, "stale or ambiguous"):
            self.edit(False, suppression_id="lost")
        saved = feature.tag.value
        feature.tag.value = json.dumps(json.loads(saved) | {"token": "token1"})
        with self.assertRaisesRegex(InspectionError, "no longer targets its recorded occurrence"):
            self.edit(False, suppression_id=identifier)
        self.assertEqual(self.design.timeline.markerPosition, self.design.timeline.count)
        feature.tag.value = saved
        copied = self.design.removes.add(self.design.sibling)
        copied.tag = feature.tag
        with self.assertRaisesRegex(InspectionError, "duplicated"):
            self.edit(False, suppression_id=identifier)
        self.assertEqual(suppressed_occurrences(self.design, {"document_id": "doc"}), ([], 2))
        self.assertFalse(feature.isSuppressed)

    def test_linked_projection_missing_source_and_wrong_scope_decline_before_add(self):
        def project(source):
            self.design.sketches = [SimpleNamespace(name="Projection", sketchPoints=[],
                                    sketchCurves=[SimpleNamespace(isReference=True, isLinked=True,
                                                  referencedEntity=source)])]

        for source, error in (
            (SimpleNamespace(objectType="BRepEdge", assemblyContext=self.design.target), "linked projection from Bracket:2"),
            (None, "linked projection source is unavailable"),
        ):
            project(source)
            with self.assertRaisesRegex(InspectionError, error):
                self.edit(True, entity_token="token2")
            self.assertEqual(self.design.removes, [])

        self.design.target.assemblyContext = self.design.sibling
        with self.assertRaisesRegex(InspectionError, "top-level occurrence"):
            self.edit(True, entity_token="token2")

    def test_post_edit_readback_checks_sibling_placement(self):
        def compute_changed_sibling():
            self.design.sibling.isVisible = False
            return True
        self.design.computeAll = compute_changed_sibling
        with self.assertRaisesRegex(RuntimeError, "occurrence state for Bracket:1"):
            self.edit(True, entity_token="token2")
        self.assertEqual(len(self.design.removes), 1)


    def test_restore_uses_current_definition_geometry_and_checks_existing_sibling(self):
        suppressed = self.edit(True, entity_token="token2")
        target = self.design.target
        sibling = self.design.sibling
        added_body = body("New body", 5)
        sibling.bRepBodies.append(added_body)
        feature, = self.design.removes

        def roll(before):
            assert before
            self.design.timeline.markerPosition = feature.index
            sibling.bRepBodies.pop()
            target.bRepBodies.pop()
            return True

        def move_to_end():
            sibling.bRepBodies.append(added_body)
            target.bRepBodies.append(added_body)
            self.design.timeline.markerPosition = self.design.timeline.count
            return True

        feature.rollTo = roll
        self.design.timeline.moveToEnd = move_to_end
        target.bRepBodies.append(added_body)
        restored = self.edit(False, suppression_id=suppressed["ref"]["suppression_id"])
        self.assertTrue(restored["changed"])
        self.assertEqual([b.volume for b in target.bRepBodies], [10,5])
        self.assertEqual([b.volume for b in sibling.bRepBodies], [10,5])

    def test_compute_all_success_is_not_geometry_or_health_verification(self):
        for check, error in (
            (lambda: setattr(self.design.sibling.bRepBodies[0], "volume", 5), "changed body geometry in Bracket:1"),
            (lambda: setattr(self.design.entries[1], "healthState", 2), "changed timeline health.*Downstream feature"),
            (lambda: setattr(self.design.rootComponent.bRepBodies[0], "volume", 5), "body geometry in the root component"),
        ):
            with self.subTest(error=error):
                self.design.rootComponent.bRepBodies[:] = [body()]
                self.design.removes.clear()
                self.design.end()
                self.design.sibling.bRepBodies[0].volume = 10
                self.design.entries[1].healthState = 0
                self.design.computeAll = lambda: (check(), True)[1]
                with self.assertRaisesRegex(SuppressionUnverified, error):
                    self.edit(True, entity_token="token2")

    def test_selection_recovery_is_independent_of_failed_inventory_verification(self):
        self.doc.isActive = True
        self.ui.activeSelections.append(self.design.sibling)
        suppressed = self.edit(True, entity_token="token2")
        feature, = self.design.removes
        roll = feature.rollTo

        def lose_selection(before):
            self.ui.activeSelections.clear()
            return roll(before)

        def move_but_change_placement():
            self.design.timeline.markerPosition = self.design.timeline.count
            self.design.sibling.isVisible = False
            return True

        feature.rollTo = lose_selection
        self.design.timeline.moveToEnd = move_but_change_placement
        with self.assertRaisesRegex(SuppressionUnverified, "verify occurrence state for Bracket:1"):
            self.edit(False, suppression_id=suppressed["ref"]["suppression_id"])
        self.assertEqual(self.ui.activeSelections, [self.design.sibling])
        self.assertFalse(feature.isSuppressed)

    def test_rollback_recovers_selection_order_with_a_recreated_wrapper(self):
        self.doc.isActive = True
        original = self.design.sibling
        transient = SimpleNamespace(objectType="adsk::fusion::TransientSelection")
        self.ui.activeSelections.extend((transient, original))
        suppressed = self.edit(True, entity_token="token2")
        feature, = self.design.removes
        roll = feature.rollTo
        move_to_end = self.design.timeline.moveToEnd
        recreated = Placement(original.entityToken, original.fullPathName, original.component, 1)

        def clear_selection(before):
            original.isValid = False
            self.ui.activeSelections.clear()
            return roll(before)

        def recreate_sibling():
            self.design.sibling = recreated
            return move_to_end()

        feature.rollTo = clear_selection
        self.design.timeline.moveToEnd = recreate_sibling
        restored = self.edit(False, suppression_id=suppressed["ref"]["suppression_id"])
        self.assertTrue(restored["changed"])
        self.assertEqual(self.ui.activeSelections, [transient, recreated])

    def test_rollback_refuses_ambiguous_selection_and_recovers_the_rest(self):
        self.doc.isActive = True
        selected = SimpleNamespace(entityToken="selected-face", isValid=True, objectType="adsk::fusion::BRepFace")
        self.ui.activeSelections.extend((selected, self.design.sibling))
        original_find = self.design.findEntityByToken
        face_matches = [selected]

        def find(token):
            return face_matches if token == selected.entityToken else original_find(token)

        self.design.findEntityByToken = find
        suppressed = self.edit(True, entity_token="token2")
        feature, = self.design.removes
        roll = feature.rollTo

        def make_selection_ambiguous(before):
            self.ui.activeSelections.clear()
            face_matches.append(object())
            return roll(before)

        feature.rollTo = make_selection_ambiguous
        with self.assertRaisesRegex(SuppressionUnverified, "recover the selection from exact references"):
            self.edit(False, suppression_id=suppressed["ref"]["suppression_id"])
        self.assertEqual(self.ui.activeSelections, [self.design.sibling])
        self.assertFalse(feature.isSuppressed)

    def test_collapsed_remove_group_explains_how_to_retry_before_moving_timeline(self):
        suppressed = self.edit(True, entity_token="token2")
        feature, = self.design.removes
        marker = self.design.timeline.markerPosition
        feature.index = -1
        with patch.object(feature, "rollTo", side_effect=RuntimeError("Timeline must not move")) as roll:
            with self.assertRaisesRegex(InspectionError, "Expand the Remove feature’s timeline group"):
                self.edit(False, suppression_id=suppressed["ref"]["suppression_id"])
        roll.assert_not_called()
        self.assertEqual(self.design.timeline.markerPosition, marker)
        self.assertFalse(feature.isSuppressed)

    def test_post_edit_selection_recovery_is_attempted_when_health_fails(self):
        self.doc.isActive = True
        self.ui.activeSelections.extend((self.design.target, self.design.sibling))

        def lose_selection_and_fail():
            self.ui.activeSelections.clear()
            self.design.entries[1].healthState = 2
            return True

        self.design.computeAll = lose_selection_and_fail
        with self.assertRaisesRegex(SuppressionUnverified, "changed timeline health"):
            self.edit(True, entity_token="token2")
        self.assertEqual(self.ui.activeSelections, [self.design.sibling])

    def test_failed_tag_reports_verified_rollback_or_residual_remove(self):
        with patch.object(Remove, "tag_add", return_value=None):
            with self.assertRaisesRegex(InspectionError, "was rolled back"):
                self.edit(True, entity_token="token2")
            self.assertEqual(self.design.removes, [])
            self.assertIn(self.design.target, self.design.occurrences)

            with patch.object(Remove, "deleteMe", return_value=False):
                with self.assertRaisesRegex(SuppressionUnverified, "untagged Remove feature still exists"):
                    self.edit(True, entity_token="token2")
        self.assertEqual(len(self.design.removes), 1)
        self.assertNotIn(self.design.target, self.design.occurrences)

import sys
import unittest
from math import radians
from types import SimpleNamespace as Object
from unittest.mock import patch

from adapter.JusCADAdapter.features import inspect_feature
from adapter.JusCADAdapter.inspection import InspectionError
from adapter.JusCADAdapter.result_budget import MAX_BYTES, json_size


def native(kind, **properties):
    return Object(objectType=f"adsk::fusion::{kind}", **properties)


def items(*values):
    return Object(count=len(values), item=values.__getitem__)


class FeatureTests(unittest.TestCase):
    def setUp(self):
        fusion = Object(
            FeatureExtentTypes=Object(OneSideFeatureExtentType=0, TwoSidesFeatureExtentType=1, SymmetricFeatureExtentType=2),
            FeatureOperations=Object(JoinFeatureOperation=0, CutFeatureOperation=1, IntersectFeatureOperation=2,
                                     NewBodyFeatureOperation=3, NewComponentFeatureOperation=4),
            FeatureHealthStates=Object(HealthyFeatureHealthState=0, WarningFeatureHealthState=1, ErrorFeatureHealthState=2,
                                       SuppressedFeatureHealthState=3, RolledBackFeatureHealthState=4),
            FilletFeatureTypes=Object(FilletFeatureType=0, RuleFilletFeatureType=1, FullRoundFilletFeatureType=2),
            ChamferCornerTypes=Object(ChamferCornerType=0, MiterCornerType=1, BlendCornertype=2),
            ShellTypes=Object(SharpOffsetShellType=0, RoundedOffsetShellType=1),
            PatternDistanceType=Object(ExtentPatternDistanceType=0, SpacingPatternDistanceType=1),
            PatternEntityTypes=Object(FacesPatternType=0, FeaturesPatternType=1, BodiesPatternType=2,
                                      OccurrencesPatternType=3, ConstructionGeometryPatternType=4),
            SketchCurve=Object(cast=lambda entity: entity if getattr(entity, "is_sketch_curve", False) else None),
            SurfaceContinuityTypes=Object(ConnectedSurfaceContinuityType=0, TangentSurfaceContinuityType=1,
                                          CurvatureSurfaceContinuityType=2),
            Feature=Object(cast=lambda entity: entity if getattr(entity, "native_feature", False) else None),
            SweepExtentTypes=Object(PerpendicularToPathExtentType=0, FullExtentsExtentType=1),
            SweepOrientationTypes=Object(PerpendicularOrientationType=1, ParallelOrientationType=0),
            SweepSolidOrientationTypes=Object(PerpendicularSolidOrientationType=0, RigidSolidOrientationType=1,
                                              AlignedSolidOrientationType=2),
            SweepProfileScalingOptions=Object(SweepProfileScaleOption=0, SweepProfileStretchOption=1,
                                              SweepProfileNoScalingOption=2),
            LoftEdgeAlignments=Object(FreeEdgesLoftEdgeAlignment=0, AlignEdgesLoftEdgeAlignment=1,
                                      AlignToSurfaceLoftEdgeAlignment=2),
            LoftRailEdgeConditions=Object(G0LoftRailEdgeCondition=0, G1LoftRailEdgeCondition=1,
                                         G2LoftRailEdgeCondition=2),
            HoleTypes=Object(SimpleHoleType=0, CounterboreHoleType=1, CountersinkHoleType=2),
            HoleTapTypes=Object(SimpleHoleTapType=0, ClearanceHoleTapType=1, TappedHoleTapType=2, TaperTappedHoleTapType=3),
            ThreadLocations=Object(HighEndThreadLocation=0, LowEndThreadLocation=1),
            ThickenTypes=Object(SharpThickenType=0, RoundedThickenType=1),
            RibWebExtentTypes=Object(ToNextRibWebExtentType=0, DistanceRibWebExtentType=1),
            PipeSectionTypes=Object(CircularPipeSectionType=0, SquarePipeSectionType=1, TriangularPipeSectionType=2),
            ExtentDirections=Object(PositiveExtentDirection=0, NegativeExtentDirection=1),
        )
        stub = patch.dict(sys.modules, {"adsk": Object(fusion=fusion), "adsk.fusion": fusion})
        stub.start()
        self.addCleanup(stub.stop)
        self.entities = {}
        design = Object(findEntityByToken=lambda token: self.entities.get(token, []))
        self.doc = Object(name="Design", design=design)
        self.component = Object(name="Plate", parentDesign=design)

    def register(self, kind, token, **properties):
        entity = native(kind, entityToken=token, **properties)
        self.entities[token] = [entity]
        return entity

    def extrude(self, **updates):
        return self.register("ExtrudeFeature", "extrude", **(dict(name="Cut plate", parentComponent=self.component,
            isParametric=True, healthState=0, operation=1, isSolid=True,
            startExtent=native("ProfilePlaneStartDefinition"), extentType=0) | updates))

    def hole(self, **updates):
        return self.register("HoleFeature", "hole", **(dict(name="Drill", parentComponent=self.component,
            isParametric=True, healthState=0, holeType=0, holeTapType=0) | updates))

    def test_offset_faces_reports_signed_distance_and_original_faces_only_at_start(self):
        original = self.register("BRepFace", "original")
        generated = self.register("BRepFace", "generated")
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        self.register("OffsetFacesFeature", "offset", parentComponent=self.component, isParametric=True,
                      healthState=0, timelineObject=Object(index=4), distance=Object(value=-0.2, expression="-wall", name="d3"),
                      inputFaces=(original,), faces=items(generated))

        computed = inspect_feature(self.doc, "a", "offset")
        self.assertEqual(computed["distance"], dict(value=-2, expression="-wall", name="d3", unit="mm"))
        self.assertEqual(computed["inputs"], dict(total=None, items=[]))
        self.assertEqual(computed["associated_faces"]["items"][0]["ref"]["entity_token"], "generated")
        self.assertEqual(timeline.markerPosition, 8)

        timeline.markerPosition = 4
        at_start = inspect_feature(self.doc, "a", "offset")
        self.assertTrue(at_start["inputs_at_feature_start"])
        self.assertEqual(at_start["inputs"]["items"][0]["ref"]["entity_token"], "original")
        self.assertEqual(timeline.markerPosition, 4)

    def test_scale_keeps_axis_factors_separate_from_uniform_and_gates_the_pivot(self):
        pivot = self.register("BRepVertex", "pivot")
        solid = self.register("BRepBody", "solid")
        sketch = self.register("Sketch", "sketch")
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        feature = self.register("ScaleFeature", "scale", parentComponent=self.component, isParametric=True,
                                healthState=0, timelineObject=Object(index=4), isUniform=True, point=pivot,
                                inputEntities=items(solid, sketch), scaleFactor=Object(value=1.5, expression="ratio", name="d4"),
                                xScale=Object(value=0.75), yScale=Object(value=1.25), zScale=Object(value=2.0))
        computed = inspect_feature(self.doc, "a", "scale")
        self.assertEqual(computed["scale_factor"], dict(value=1.5, expression="ratio", name="d4", unit="ratio"))
        self.assertIsNone(computed["x_scale"])
        self.assertIsNone(computed["pivot"])
        self.assertEqual(computed["inputs"]["total"], None)

        timeline.markerPosition = 4
        original = inspect_feature(self.doc, "a", "scale")
        self.assertEqual(original["pivot"]["ref"]["entity_token"], "pivot")
        self.assertEqual([row["type"] for row in original["inputs"]["items"]], ["BRepBody", "Sketch"])
        feature.isUniform = False
        feature.inputEntities = items(solid)
        axes = inspect_feature(self.doc, "a", "scale")
        self.assertIsNone(axes["scale_factor"])
        self.assertEqual([axes[key]["value"] for key in ("x_scale", "y_scale", "z_scale")], [0.75, 1.25, 2])
        self.assertEqual(timeline.markerPosition, 4)
        feature.isParametric = False
        direct = inspect_feature(self.doc, "a", "scale")
        self.assertIsNone(direct["is_uniform"])
        self.assertIsNone(direct["pivot"])
        self.assertIsNone(direct["inputs"]["total"])

    def test_pipe_reports_hollow_closed_settings_and_rejects_direct_modeling(self):
        sketch = self.register("Sketch", "sketch")
        line = self.register("SketchLine", "line", is_sketch_curve=True, parentSketch=sketch)
        edge = self.register("BRepEdge", "edge")
        segments = (Object(entity=edge, isOpposedToEntity=True), Object(entity=line, isOpposedToEntity=False))
        path = native("Path", isClosed=True, count=2, item=segments.__getitem__)
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        feature = self.register("PipeFeature", "pipe", parentComponent=self.component, isParametric=True,
                                healthState=0, timelineObject=Object(index=4), operation=3, sectionType=1, isHollow=True,
                                sectionSize=Object(value=1.2), sectionThickness=Object(value=0.2),
                                distanceOne=Object(value=0.3), distanceTwo=Object(value=0.2), path=path)
        computed = inspect_feature(self.doc, "a", "pipe")
        self.assertEqual(computed["section_type"], "square")
        self.assertEqual(computed["section_size"]["value"], 12)
        self.assertEqual(computed["wall_thickness"]["value"], 2)
        self.assertEqual(computed["distance_one"]["value"], 0.3)
        self.assertEqual(computed["distance_two"]["value"], 0.2)
        self.assertIsNone(computed["path"])

        timeline.markerPosition = 4
        original = inspect_feature(self.doc, "a", "pipe")
        self.assertTrue(original["path"]["closed"])
        first, second = original["path"]["items"]
        self.assertEqual(first["ref"]["entity_token"], "edge")
        self.assertIs(first["opposes_source"], True)
        self.assertEqual(second["sketch"]["ref"]["entity_token"], "sketch")
        self.assertEqual(timeline.markerPosition, 4)

        path.isClosed = False
        feature.isHollow = False
        other = inspect_feature(self.doc, "a", "pipe")
        self.assertIsNone(other["distance_two"])
        self.assertIsNone(other["wall_thickness"])
        feature.isParametric = False
        with self.assertRaisesRegex(InspectionError, "expected_supported_feature"):
            inspect_feature(self.doc, "a", "pipe")

    def test_web_reads_curve_extension_and_preserves_native_profile_order(self):
        sketch = self.register("Sketch", "layout", name="Web layout")
        curves = tuple(self.register(kind, token, is_sketch_curve=True, parentSketch=sketch)
                       for kind, token in (("SketchLine", "first"), ("SketchArc", "second"), ("SketchLine", "third")))
        body = self.register("BRepBody", "body", name="Channel")
        face = self.register("BRepFace", "face")
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        feature = self.register("WebFeature", "web", parentComponent=self.component, isParametric=True,
            healthState=0, timelineObject=Object(index=4), thickness=Object(value=0.4, expression="wall", name="d4"),
            isSymmetric=True, isFlipped=True, isExtended=False, extentType=1,
            depth=Object(value=2.4, expression="depth", name="d5"), curves=curves, bodies=items(body), faces=items(face))
        current = inspect_feature(self.doc, "a", "web")
        self.assertEqual(current["thickness"], dict(value=4, expression="wall", name="d4", unit="mm"))
        self.assertEqual(current["extent_type"], "distance")
        self.assertEqual(current["depth"], dict(value=24, expression="depth", name="d5", unit="mm"))
        self.assertIs(current["is_direction_flipped"], True)
        self.assertIs(current["extend_curves"], False)
        self.assertFalse(current["inputs_at_feature_start"])
        self.assertIsNone(current["profile_curves"]["total"])
        self.assertEqual(timeline.markerPosition, 8)

        timeline.markerPosition = 4
        feature.timelineObject.isRolledBack = True
        feature.isExtended = True
        feature.extentType = 0
        original = inspect_feature(self.doc, "a", "web")
        self.assertEqual(original["health"], "rolled_back")
        self.assertTrue(original["inputs_at_feature_start"])
        self.assertIs(original["extend_curves"], True)
        self.assertEqual(original["extent_type"], "to_next")
        self.assertIsNone(original["depth"])
        self.assertEqual([row["ref"]["entity_token"] for row in original["profile_curves"]["items"]],
                         ["first", "second", "third"])
        self.assertTrue(all(row["sketch"]["ref"]["entity_token"] == "layout" for row in original["profile_curves"]["items"]))
        self.assertEqual(timeline.markerPosition, 4)

        feature.isParametric = False
        direct = inspect_feature(self.doc, "a", "web")
        self.assertIsNone(direct["extend_curves"])
        self.assertIsNone(direct["profile_curves"]["total"])
        self.assertEqual(direct["associated_faces"]["items"][0]["ref"]["entity_token"], "face")

    def test_rib_reads_extent_thickness_and_original_curves_only_at_feature_start(self):
        sketch = self.register("Sketch", "layout", name="Brace profile")
        line = self.register("SketchLine", "line", is_sketch_curve=True, parentSketch=sketch)
        arc = self.register("SketchArc", "arc", is_sketch_curve=True, parentSketch=sketch)
        body = self.register("BRepBody", "body", name="Bracket")
        face = self.register("BRepFace", "face")
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        feature = self.register("RibFeature", "rib", parentComponent=self.component, isParametric=True,
            healthState=0, timelineObject=Object(index=4), thickness=Object(value=0.4, expression="wall", name="d4"),
            isSymmetric=True, isFlipped=False, extentType=1,
            depth=Object(value=3.5, expression="travel", name="d5"), curves=(line, arc),
            bodies=items(body), faces=items(face))
        current = inspect_feature(self.doc, "a", "rib")
        self.assertEqual(current["thickness"], dict(value=4, expression="wall", name="d4", unit="mm"))
        self.assertEqual(current["extent_type"], "distance")
        self.assertEqual(current["depth"], dict(value=35, expression="travel", name="d5", unit="mm"))
        self.assertIs(current["is_symmetric"], True)
        self.assertIs(current["is_direction_flipped"], False)
        self.assertFalse(current["inputs_at_feature_start"])
        self.assertIsNone(current["profile_curves"]["total"])
        self.assertEqual(current["associated_bodies"]["items"][0]["ref"]["entity_token"], "body")
        self.assertEqual(current["associated_faces"]["items"][0]["ref"]["entity_token"], "face")
        self.assertEqual(timeline.markerPosition, 8)

        timeline.markerPosition = 4
        feature.timelineObject.isRolledBack = True
        feature.extentType = 0
        feature.isFlipped = True
        at_start = inspect_feature(self.doc, "a", "rib")
        self.assertEqual(at_start["health"], "rolled_back")
        self.assertTrue(at_start["inputs_at_feature_start"])
        self.assertEqual(at_start["extent_type"], "to_next")
        self.assertIsNone(at_start["depth"])
        self.assertIs(at_start["is_direction_flipped"], True)
        self.assertEqual([row["ref"]["entity_token"] for row in at_start["profile_curves"]["items"]], ["line", "arc"])
        self.assertEqual(at_start["profile_curves"]["items"][1]["sketch"]["ref"]["entity_token"], "layout")
        self.assertEqual(timeline.markerPosition, 4)

        del sys.modules["adsk.fusion"].RibWebExtentTypes
        limited = inspect_feature(self.doc, "a", "rib")
        self.assertIsNone(limited["extent_type"])
        self.assertIsNone(limited["depth"])
        self.assertEqual(limited["associated_faces"]["total"], 1)

        feature.isParametric = False
        direct = inspect_feature(self.doc, "a", "rib")
        for key in ("thickness", "is_symmetric", "is_direction_flipped", "extent_type", "depth"):
            self.assertIsNone(direct[key])
        self.assertFalse(direct["inputs_at_feature_start"])
        self.assertIsNone(direct["profile_curves"]["total"])
        self.assertEqual(direct["associated_faces"]["total"], 1)

    def test_draft_preserves_angle_modes_and_separates_original_faces(self):
        class FaceVector:
            def __len__(self):
                return 1

            def __getitem__(self, index):
                return (original,)[index]

        original = self.register("BRepFace", "original")
        pull = self.register("ConstructionPlane", "plane", name="Parting height")
        body = self.register("BRepBody", "body", name="Mold stock")
        face = self.register("BRepFace", "drafted")
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        one = Object(value=radians(3), expression="slope", name="d4")
        two = Object(value=radians(-7), expression="-7 deg", name="d5")
        feature = self.register("DraftFeature", "draft", parentComponent=self.component, isParametric=True,
            healthState=0, timelineObject=Object(index=4), plane=pull, isDirectionFlipped=True, isTangentChain=False,
            draftDefinition=native("TwoSidesAngleExtentDefinition", angleOne=one, angleTwo=two),
            inputFaces=FaceVector(), bodies=items(body), faces=items(face))
        current = inspect_feature(self.doc, "a", "draft")
        self.assertEqual(current["definition"]["kind"], "two_angles")
        self.assertAlmostEqual(current["definition"]["angle_one"]["value"], 3)
        self.assertAlmostEqual(current["definition"]["angle_two"]["value"], -7)
        self.assertEqual(current["definition"]["angle_one"]["expression"], "slope")
        self.assertEqual(current["pull_reference"]["ref"]["entity_token"], "plane")
        self.assertIs(current["is_direction_flipped"], True)
        self.assertIs(current["is_tangent_chain"], False)
        self.assertFalse(current["inputs_at_feature_start"])
        self.assertIsNone(current["inputs"]["total"])
        self.assertEqual(current["associated_bodies"]["items"][0]["ref"]["entity_token"], "body")
        self.assertEqual(current["associated_faces"]["items"][0]["ref"]["entity_token"], "drafted")
        self.assertEqual(timeline.markerPosition, 8)

        timeline.markerPosition = 4
        feature.timelineObject.isRolledBack = True
        feature.draftDefinition = native("AngleExtentDefinition", angle=one, isSymmetric=True)
        feature.plane = None
        at_start = inspect_feature(self.doc, "a", "draft")
        self.assertEqual(at_start["health"], "rolled_back")
        self.assertTrue(at_start["inputs_at_feature_start"])
        self.assertEqual(at_start["inputs"]["items"][0]["ref"]["entity_token"], "original")
        self.assertEqual(at_start["definition"]["kind"], "angle")
        self.assertIs(at_start["definition"]["symmetric"], True)
        self.assertIsNone(at_start["pull_reference"])
        self.assertEqual(timeline.markerPosition, 4)

        feature.isParametric = False
        direct = inspect_feature(self.doc, "a", "draft")
        for key in ("definition", "pull_reference", "is_direction_flipped", "is_tangent_chain"):
            self.assertIsNone(direct[key])
        self.assertFalse(direct["inputs_at_feature_start"])
        self.assertIsNone(direct["inputs"]["total"])
        self.assertEqual(direct["associated_faces"]["total"], 1)

    def test_thicken_preserves_recorded_settings_and_separates_original_inputs(self):
        sheet = self.register("BRepBody", "sheet", name="Open sheet")
        surface = self.register("BRepFace", "surface")
        body = self.register("BRepBody", "solid", name="Wall")
        face = self.register("BRepFace", "face")
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        feature = self.register("ThickenFeature", "thicken", parentComponent=self.component, isParametric=True,
            healthState=0, timelineObject=Object(index=4), thickness=Object(value=-0.4, expression="-wall", name="d4"),
            isSymmetric=False, operation=3, isChainSelection=True, thickenType=1,
            inputFaces=items(sheet, surface), bodies=items(body, sheet), faces=items(face))
        current = inspect_feature(self.doc, "a", "thicken")
        self.assertEqual(current["thickness"], dict(value=-4.0, expression="-wall", name="d4", unit="mm"))
        self.assertIs(current["is_symmetric"], False)
        self.assertIs(current["is_tangent_chain"], True)
        self.assertEqual(current["corner_type"], "rounded")
        self.assertEqual(current["operation"], "new_body")
        self.assertFalse(current["inputs_at_feature_start"])
        self.assertIsNone(current["inputs"]["total"])
        self.assertEqual([row["ref"]["entity_token"] for row in current["associated_bodies"]["items"]], ["solid", "sheet"])
        self.assertEqual(current["associated_faces"]["items"][0]["ref"]["entity_token"], "face")
        self.assertEqual(timeline.markerPosition, 8)

        timeline.markerPosition = 4
        feature.timelineObject.isRolledBack = True
        feature.isSymmetric = True
        feature.thickness = Object(value=0.4, expression="wall", name="d4")
        feature.faces = items()
        original = inspect_feature(self.doc, "a", "thicken")
        self.assertEqual(original["health"], "rolled_back")
        self.assertTrue(original["inputs_at_feature_start"])
        self.assertIs(original["is_symmetric"], True)
        self.assertEqual(original["thickness"]["value"], 4.0)
        self.assertEqual([row["ref"]["entity_token"] for row in original["inputs"]["items"]], ["sheet", "surface"])
        self.assertEqual(original["associated_faces"]["total"], 0)
        self.assertEqual(timeline.markerPosition, 4)

        feature.isParametric = False
        direct = inspect_feature(self.doc, "a", "thicken")
        for key in ("thickness", "is_symmetric", "operation", "is_tangent_chain", "corner_type"):
            self.assertIsNone(direct[key])
        self.assertFalse(direct["inputs_at_feature_start"])
        self.assertIsNone(direct["inputs"]["total"])
        self.assertEqual(direct["associated_bodies"]["total"], 2)

    def test_thread_keeps_recorded_settings_and_separates_current_and_original_faces(self):
        source = self.register("BRepFace", "cylinder")
        face = self.register("BRepFace", "flank")
        body = self.register("BRepBody", "shaft", name="Shaft")
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        feature = self.register("ThreadFeature", "thread", parentComponent=self.component, isParametric=True,
            healthState=0, timelineObject=Object(index=4), hole=None, isModeled=True, isFullLength=False,
            threadLocation=0, threadLength=Object(value=0.8, expression="L", name="d4"),
            threadOffset=Object(value=0.2, expression="2 mm", name="d5"),
            threadInfo=Object(threadType="ISO Metric profile", threadSize="8.0", threadDesignation="M8x1.25",
                threadClass="6g", isRightHanded=False, isInternal=False, isTapered=False, threadPitch=0.125),
            inputCylindricalFaces=items(source), faces=items(face), bodies=items(body))
        end = inspect_feature(self.doc, "a", "thread")
        self.assertEqual(end["thread"], dict(standard="ISO Metric profile", nominal_size="8.0", designation="M8x1.25",
            thread_class="6g", right_handed=False, internal=False, tapered=False, pitch_mm=1.25,
            modeled=True, full_length=False, reference_end="high",
            length=dict(value=8.0, expression="L", name="d4", unit="mm"),
            offset=dict(value=2.0, expression="2 mm", name="d5", unit="mm")))
        self.assertFalse(end["inputs_at_feature_start"])
        self.assertEqual(end["input_cylindrical_faces"], {"total": None, "items": []})
        self.assertEqual(end["associated_bodies"]["items"][0]["ref"]["entity_token"], "shaft")
        self.assertEqual(end["associated_faces"]["items"][0]["ref"]["entity_token"], "flank")
        self.assertEqual(timeline.markerPosition, 8)

        timeline.markerPosition = 4
        feature.timelineObject.isRolledBack = True
        feature.faces = items()
        original = inspect_feature(self.doc, "a", "thread")
        self.assertEqual(original["health"], "rolled_back")
        self.assertTrue(original["inputs_at_feature_start"])
        self.assertEqual(original["input_cylindrical_faces"]["items"][0]["ref"]["entity_token"], "cylinder")
        self.assertEqual(original["associated_faces"]["total"], 0)
        self.assertEqual(timeline.markerPosition, 4)

    def test_thread_omits_inapplicable_or_unreadable_settings(self):
        feature = self.register("ThreadFeature", "thread", parentComponent=self.component, isParametric=True,
            healthState=0, hole=None, isModeled=False, isFullLength=True, threadLocation=1,
            threadLength=Object(value=0.8), threadOffset=Object(value=0.2), faces=items(), bodies=items(),
            threadInfo=Object(threadPitch=float("inf")))
        result = inspect_feature(self.doc, "a", "thread")
        self.assertFalse(result["from_tapped_hole"])
        for key in ("length", "offset", "reference_end", "pitch_mm"):
            self.assertIsNone(result["thread"][key])
        feature.hole = Object()
        feature.isFullLength = False
        companion = inspect_feature(self.doc, "a", "thread")
        self.assertTrue(companion["from_tapped_hole"])
        self.assertIsNone(companion["thread"]["reference_end"])
        self.assertEqual(companion["thread"]["length"]["value"], 8)
        feature.isParametric = False
        feature.hole = None
        feature.threadInfo = Object(threadDesignation="M6x1", threadPitch=0.1)
        feature.threadLength = feature.threadOffset = None
        direct = inspect_feature(self.doc, "a", "thread")
        self.assertEqual(direct["thread"]["designation"], "M6x1")
        self.assertEqual(direct["thread"]["pitch_mm"], 1.0)
        self.assertIsNone(direct["thread"]["length"])
        self.assertFalse(direct["from_tapped_hole"])
        self.assertIsNone(direct["input_cylindrical_faces"]["total"])

    def test_split_body_reports_extend_and_reads_only_original_geometry_at_feature_start(self):
        sketch = self.register("Sketch", "sketch", name="Splitter sketch")
        line = self.register("SketchLine", "line", is_sketch_curve=True, parentSketch=sketch)
        body = self.register("BRepBody", "stock", name="Stock")
        output = self.register("BRepBody", "output", name="Output")
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        split = self.register("SplitBodyFeature", "split", parentComponent=self.component, isParametric=True,
                              isSplittingToolExtended=True, splittingTool=line, splitBodies=items(body),
                              bodies=items(output), timelineObject=Object(index=4), healthState=0)

        current = inspect_feature(self.doc, "a", "split")
        self.assertIs(current["extend_splitting_tool"], True)
        self.assertFalse(current["inputs_at_feature_start"])
        self.assertIsNone(current["splitting_tool"])
        self.assertEqual(current["split_bodies"], {"total": None, "items": []})
        self.assertEqual(timeline.markerPosition, 8)

        timeline.markerPosition = 4
        split.timelineObject.isRolledBack = True
        original = inspect_feature(self.doc, "a", "split")
        self.assertEqual(original["health"], "rolled_back")
        self.assertTrue(original["inputs_at_feature_start"])
        tool = original["splitting_tool"]
        self.assertEqual(tool["ref"]["entity_token"], "line")
        self.assertEqual(tool["sketch"]["ref"]["entity_token"], "sketch")
        self.assertIsNone(tool["is_solid"])
        self.assertEqual(original["split_bodies"]["items"][0]["ref"]["entity_token"], "stock")
        self.assertEqual(timeline.markerPosition, 4)

        split.splittingTool = self.register("BRepBody", "tool-sheet", isSolid=False)
        tool = inspect_feature(self.doc, "a", "split")["splitting_tool"]
        self.assertIs(tool["is_solid"], False)
        self.assertIsNone(tool["sketch"])

        split.isParametric = False
        direct = inspect_feature(self.doc, "a", "split")
        self.assertFalse(direct["inputs_at_feature_start"])
        self.assertIsNone(direct["extend_splitting_tool"])
        self.assertIsNone(direct["splitting_tool"])
        self.assertIsNone(direct["split_bodies"]["total"])

    def test_combine_exposes_settings_and_only_reads_originals_at_feature_start(self):
        target = self.register("BRepBody", "target", name="Plate")
        first = self.register("BRepBody", "tool-a", name="First cutter")
        second = self.register("BRepBody", "tool-b", name="Second cutter")
        result_body = self.register("BRepBody", "output", name="Current result")
        timeline = self.doc.design.timeline = Object(markerPosition=8)
        combine = self.register("CombineFeature", "combine", parentComponent=self.component, isParametric=True,
                                operation=1, isKeepToolBodies=False, isNewComponent=True, targetBody=target,
                                toolBodies=items(second, first), bodies=items(result_body, first),
                                timelineObject=Object(index=4), healthState=0)
        computed = inspect_feature(self.doc, "a", "combine")
        self.assertEqual((computed["operation"], computed["keep_tools"], computed["new_component"]), ("cut", False, True))
        self.assertFalse(computed["inputs_at_feature_start"])
        self.assertIsNone(computed["target_body"])
        self.assertEqual(computed["tool_bodies"], {"total": None, "items": []})
        self.assertEqual(timeline.markerPosition, 8)

        timeline.markerPosition = 4
        combine.timelineObject.isRolledBack = True
        before = inspect_feature(self.doc, "a", "combine")
        self.assertEqual(before["health"], "rolled_back")
        self.assertTrue(before["inputs_at_feature_start"])
        self.assertEqual(before["target_body"]["ref"]["entity_token"], "target")
        self.assertEqual(before["tool_bodies"]["total"], 2)
        self.assertEqual([row["ref"]["entity_token"] for row in before["tool_bodies"]["items"]], ["tool-b", "tool-a"])
        self.assertEqual(timeline.markerPosition, 4)

        combine.isParametric = False
        direct = inspect_feature(self.doc, "a", "combine")
        self.assertFalse(direct["inputs_at_feature_start"])
        for key in ("operation", "keep_tools", "new_component", "target_body"):
            self.assertIsNone(direct[key])
        self.assertIsNone(direct["tool_bodies"]["total"])

    def test_loft_keeps_section_order_grouped_profiles_and_open_end_conditions(self):
        sketch = self.register("Sketch", "sketch", name="Sections")
        profiles = [self.register("Profile", token, parentSketch=sketch) for token in ("profile-a", "profile-b")]
        face = self.register("BRepFace", "face")
        tip = self.register("SketchPoint", "point", parentSketch=sketch)
        sections = items(Object(entity=face, endCondition=native("LoftFreeEndCondition")),
                         Object(entity=native("ObjectCollection", **vars(items(*profiles))),
                                endCondition=native("LoftFreeEndCondition")),
                         Object(entity=tip, endCondition=native("LoftPointTangentEndCondition", weight=Object(value=1.2))))
        loft = self.register("LoftFeature", "loft", parentComponent=self.component, isParametric=True,
                             loftSections=sections, centerLineOrRails=items(), isClosed=False, isSolid=True,
                             isTangentEdgesMerged=False, operation=3, startLoftEdgeAlignment=1, endLoftEdgeAlignment=0)

        result = inspect_feature(self.doc, "a", "loft")
        first, middle, last = result["sections"]["items"]
        self.assertEqual([first["index"], middle["index"], last["index"]], [0, 1, 2])
        self.assertIsNone(first["edge_alignment"])
        self.assertEqual(first["end_condition"]["kind"], "free")
        self.assertIsNone(middle["end_condition"])
        group = middle["source"]["profiles"]
        self.assertEqual(group["total"], 2)
        self.assertEqual([row["ref"]["entity_token"] for row in group["items"]], ["profile-a", "profile-b"])
        self.assertEqual(last["source"]["entity"]["sketch"]["ref"]["entity_token"], "sketch")
        self.assertEqual(last["end_condition"]["weight"], dict(name=None, expression=None, value=1.2, unit="unitless"))
        self.assertFalse(result["tangent_edges_merged"])

        sections.item(0).endCondition = native("LoftTangentEndCondition", weight=Object(value=1))
        result = inspect_feature(self.doc, "a", "loft")
        self.assertEqual(result["sections"]["items"][0]["edge_alignment"], "align_edges")
        loft.isClosed = True
        result = inspect_feature(self.doc, "a", "loft")
        self.assertTrue(result["is_closed"])
        self.assertTrue(all(row["end_condition"] is row["edge_alignment"] is None for row in result["sections"]["items"]))
        loft.isParametric = False
        result = inspect_feature(self.doc, "a", "loft")
        self.assertTrue(result["is_solid"])
        self.assertIsNone(result["operation"])
        self.assertEqual(result["sections"], {"total": None, "items": []})
        self.assertEqual(result["guides"], {"total": None, "items": []})

    def test_loft_reports_exact_guide_paths_and_continuity_only_for_edge_rails(self):
        sketch = self.register("Sketch", "guide-sketch")
        line = self.register("SketchLine", "guide-line", parentSketch=sketch, is_sketch_curve=True)
        edge = self.register("BRepEdge", "guide-edge")
        edge_path = native("Path", isClosed=False, **vars(items(Object(entity=edge, isOpposedToEntity=True))))
        rail = Object(entity=edge_path, isCenterLine=False, edgeCondition=2)
        guides = items(rail, Object(entity=line, isCenterLine=False, edgeCondition=0))
        loft = self.register("LoftFeature", "loft", parentComponent=self.component, isParametric=True,
                             centerLineOrRails=guides, isClosed=False, endLoftEdgeAlignment=1,
                             loftSections=items(Object(entity=line), Object(entity=edge,
                                                endCondition=native("LoftSmoothEndCondition", weight=Object(value=1)))))
        result = inspect_feature(self.doc, "a", "loft")
        self.assertEqual(result["sections"]["items"][0]["source"]["entity"]["ref"]["entity_token"], "guide-line")
        self.assertEqual(result["sections"]["items"][1]["edge_alignment"], "align_edges")
        first, second = result["guides"]["items"]
        self.assertEqual(first["edge_condition"], "g2")
        segment, = first["source"]["path"]["items"]
        self.assertEqual(segment["ref"]["entity_token"], "guide-edge")
        self.assertIs(segment["opposes_source"], True)
        self.assertIsNone(second["edge_condition"])
        self.assertEqual(second["source"]["entity"]["sketch"]["ref"]["entity_token"], "guide-sketch")

        rail.isCenterLine = True
        loft.centerLineOrRails = items(rail)
        centerline, = inspect_feature(self.doc, "a", "loft")["guides"]["items"]
        self.assertEqual(centerline["kind"], "centerline")
        self.assertIsNone(centerline["edge_condition"])

    def test_sweep_recovers_owned_fractions_and_reads_ordered_path_when_available(self):
        sketch = self.register("Sketch", "route", name="Route")
        line = self.register("SketchLine", "line", parentSketch=sketch, is_sketch_curve=True)
        edge = self.register("BRepEdge", "edge")
        sweep = self.register("SweepFeature", "sweep", parentComponent=self.component, isParametric=True, name="Sweep",
                              guideRail=None, guideSurfaces=[], solidBody=None, orientation=1, isSolid=True,
                              taperAngle=Object(value=radians(-3)), twistAngle=Object(value=radians(20)), operation=1)
        other = self.register("SweepFeature", "other", parentComponent=self.component, name="Sweep")
        first = Object(name="d8", expression="travel", unit="", role="AlongDistance", value=.6, createdBy=sweep)
        second = Object(name="d9", expression="0.4", unit="", role="AgainstDistance", value=.4, createdBy=sweep)
        foreign = Object(name="d1", expression="0.2", unit="", role="AlongDistance", value=.2, createdBy=other)
        self.component.modelParameters = items(foreign, first, second)

        result = inspect_feature(self.doc, "a", "sweep")
        self.assertEqual((result["operation"], result["mode"], result["orientation"]), ("cut", "single_path", "perpendicular"))
        self.assertIsNone(result["path"])
        self.assertEqual(result["distance_one"], dict(name="d8", expression="travel", unit="fraction", value=.6))
        self.assertEqual(result["distance_two"]["value"], .4)
        self.assertAlmostEqual(result["taper_angle"]["value"], -3)

        sweep.path = native("Path", count=2, isClosed=False, item=(
            Object(entity=line, isOpposedToEntity=False), Object(entity=edge, isOpposedToEntity=True)).__getitem__)
        sweep.distanceOne = Object(name="d10", expression="0.7", value=.7)
        sweep.distanceTwo = None
        result = inspect_feature(self.doc, "a", "sweep")
        path = result["path"]
        self.assertEqual(path["total"], 2)
        self.assertIs(path["closed"], False)
        self.assertEqual([r["ref"]["entity_token"] for r in path["items"]], ["line", "edge"])
        self.assertEqual([r["opposes_source"] for r in path["items"]], [False, True])
        self.assertEqual(path["items"][0]["sketch"]["ref"]["entity_token"], "route")
        self.assertIsNone(path["items"][1]["sketch"])
        self.assertEqual(result["distance_one"]["value"], .7)
        self.assertIsNone(result["distance_two"])

        del sweep.distanceOne
        self.component.modelParameters = items(first, Object(**(vars(first) | {"name": "d11"})))
        self.assertIsNone(inspect_feature(self.doc, "a", "sweep")["distance_one"])

    def test_sweep_keeps_separate_rail_fraction_and_unavailable_rail_path(self):
        sweep = self.register("SweepFeature", "sweep", parentComponent=self.component, isParametric=True,
                              guideRail=None, guideSurfaces=[], extent=1, profileScaling=1,
                              distanceOne=Object(value=.75, role="AlongDistance"), distanceTwo=None,
                              taperAngle=Object(value=radians(2)), isSolid=True)
        rail = Object(name="d3", expression="0.65", value=.65, unit="", role="AlongRailDistance", createdBy=sweep)
        self.component.modelParameters = items(rail)
        result = inspect_feature(self.doc, "a", "sweep")
        self.assertEqual((result["mode"], result["guide_extent"], result["guide_scaling"]),
                         ("guide_rail", "full_extents", "stretch"))
        self.assertEqual(result["guide_distance"]["value"], .65)
        for key in ("guide_rail", "distance_two", "taper_angle", "orientation"):
            self.assertIsNone(result[key])

        sweep.isParametric = False
        result = inspect_feature(self.doc, "a", "sweep")
        self.assertIs(result["is_solid"], True)
        for key in ("path", "operation", "mode", "distance_one", "guide_distance"):
            self.assertIsNone(result[key])

    def test_sweep_maps_one_against_fraction_to_side_one_and_keeps_two_guide_surface_sides(self):
        sweep = self.register("SweepFeature", "sweep", parentComponent=self.component, isParametric=True, isSolid=True,
                              solidBody=None, guideRail=None, guideSurfaces=[])
        against = Object(name="d1", expression=".6", value=.6, unit="", role="AgainstDistance", createdBy=sweep)
        self.component.modelParameters = items(against)
        result = inspect_feature(self.doc, "a", "sweep")
        self.assertEqual(result["distance_one"]["value"], .6)
        self.assertIsNone(result["distance_two"])

        surface = self.register("BRepFace", "guide")
        sweep.guideSurfaces = [surface]
        along = Object(name="d2", expression=".35", value=.35, unit="", role="AlongDistance", createdBy=sweep)
        self.component.modelParameters = items(against, along)
        result = inspect_feature(self.doc, "a", "sweep")
        self.assertEqual((result["mode"], result["distance_one"]["value"], result["distance_two"]["value"]),
                         ("guide_surface", .35, .6))
        self.assertEqual(result["guide_surfaces"]["items"][0]["ref"]["entity_token"], "guide")

    def test_full_extents_rail_uses_selected_path_side_and_matching_rail_fraction(self):
        sweep = self.register("SweepFeature", "sweep", parentComponent=self.component, isParametric=True, isSolid=True,
                              extent=1, guideRail=None, guideSurfaces=[], isDirectionFlipped=False)
        along = Object(name="d1", value=0, unit="", role="AlongDistance", createdBy=sweep)
        against = Object(name="d2", value=.6, unit="", role="AgainstDistance", createdBy=sweep)
        rail = Object(name="d3", value=.8, unit="", role="AgainstRailDistance", createdBy=sweep)
        self.component.modelParameters = items(along, against, rail)
        computed = inspect_feature(self.doc, "a", "sweep")
        self.assertIs(computed["guide_direction_flipped"], False)
        self.assertEqual((computed["distance_one"]["value"], computed["guide_distance"]["value"]), (.6, .8))
        self.assertIsNone(computed["distance_two"])

        sweep.distanceOne, sweep.distanceTwo = along, against
        self.assertEqual(computed, inspect_feature(self.doc, "a", "sweep"))
        rail.role, along.value, against.value = "AlongRailDistance", .6, 0
        sweep.isDirectionFlipped = True
        flipped = inspect_feature(self.doc, "a", "sweep")
        self.assertIs(flipped["guide_direction_flipped"], True)
        self.assertEqual(flipped["distance_one"]["name"], "d1")
        self.assertEqual(flipped["guide_distance"]["value"], .8)

        self.component.modelParameters = items(along, rail)
        sweep.distanceTwo = None
        self.assertIsNone(inspect_feature(self.doc, "a", "sweep")["guide_direction_flipped"])

    def test_sweep_withholds_ambiguous_fractions_on_partial_native_reads(self):
        sweep = self.register("SweepFeature", "sweep", parentComponent=self.component, isParametric=True, isSolid=True,
                              extent=1, guideRail=None, guideSurfaces=[], isDirectionFlipped=False)
        along = Object(name="d1", value=0, unit="", role="AlongDistance", createdBy=sweep)
        against = Object(name="d2", value=.6, unit="", role="AgainstDistance", createdBy=sweep)
        rail = Object(name="d3", value=.8, unit="", role="AgainstRailDistance", createdBy=sweep)

        def unreadable_collection(index):
            if index == 1:
                raise RuntimeError("Fusion parameter temporarily unavailable")
            return (along, against, rail)[index]

        self.component.modelParameters = Object(count=3, item=unreadable_collection)
        result = inspect_feature(self.doc, "a", "sweep")
        for key in ("distance_one", "guide_distance", "guide_direction_flipped"):
            self.assertIsNone(result[key])

        sweep.distanceOne, sweep.distanceTwo = along, against
        result = inspect_feature(self.doc, "a", "sweep")
        self.assertEqual(result["distance_one"]["value"], .6)
        self.assertIsNone(result["guide_distance"])

        del sweep.extent
        sweep.guideRail = native("Path", count=0)
        result = inspect_feature(self.doc, "a", "sweep")
        self.assertIsNone(result["guide_extent"])
        self.assertEqual(result["distance_one"]["value"], .6)

        del sweep.guideRail
        self.component.modelParameters = items(along, against, rail)
        result = inspect_feature(self.doc, "a", "sweep")
        for key in ("mode", "distance_one", "distance_two"):
            self.assertIsNone(result[key])

    def test_mirror_reports_requested_combine_and_reads_original_bodies_at_feature_start(self):
        body = self.register("BRepBody", "stock", name="Stock")
        plane = self.register("BRepFace", "mirror-face")
        timeline = self.doc.design.timeline = Object(markerPosition=7)
        feature = self.register("MirrorFeature", "mirror", parentComponent=self.component, isParametric=True,
                                healthState=1, errorOrWarningMessage="Could not join, multiple bodies created.",
                                timelineObject=Object(index=4), mirrorPlane=plane, isCombine=True,
                                inputEntities=items(body))

        computed = inspect_feature(self.doc, "a", "mirror")
        self.assertIs(computed["combine_requested"], True)
        self.assertEqual(computed["health"], "warning")
        self.assertEqual(computed["message"], feature.errorOrWarningMessage)
        self.assertEqual(computed["plane"]["ref"], {"document_id": "a", "entity_token": "mirror-face"})
        self.assertEqual(computed["inputs"], {"total": None, "items": []})
        self.assertEqual(timeline.markerPosition, 7)

        timeline.markerPosition = 4
        at_start = inspect_feature(self.doc, "a", "mirror")
        self.assertEqual(at_start["inputs"], {"total": 1, "items": [
            {"index": 0, "type": "BRepBody", "name": "Stock", "ref": {"document_id": "a", "entity_token": "stock"}}]})
        self.assertEqual(timeline.markerPosition, 4)

    def test_mirror_reads_computed_original_placements_and_withholds_direct_history(self):
        plane = self.register("ConstructionPlane", "plane", name="Center")
        source = self.register("Occurrence", "source", name="Bracket:1")
        feature = self.register("MirrorFeature", "mirror", parentComponent=self.component, isParametric=True,
                                mirrorPlane=plane, inputEntities=items(source))
        result = inspect_feature(self.doc, "a", "mirror")
        self.assertEqual(result["plane"]["type"], "ConstructionPlane")
        self.assertIsNone(result["combine_requested"])
        self.assertEqual(result["inputs"]["total"], 1)
        self.assertEqual(result["inputs"]["items"][0]["ref"]["entity_token"], "source")

        feature.isParametric = False
        result = inspect_feature(self.doc, "a", "mirror")
        self.assertIsNone(result["plane"])
        self.assertIsNone(result["combine_requested"])
        self.assertEqual(result["inputs"], {"total": None, "items": []})

    def test_revolve_keeps_projected_axis_and_recorded_angles(self):
        axis = self.register("SketchLine", "rotation-line")
        sketch = self.register("Sketch", "section", name="Section")
        profile = self.register("Profile", "profile", parentSketch=sketch)
        parameter = Object(name="d4", expression="sweepAngle", value=radians(-80))
        f = self.register("RevolveFeature", "revolve", name="Collar", parentComponent=self.component, isParametric=True,
                          isSolid=True, operation=1, axis=axis, profile=profile, isProjectAxis=True,
                          extentDefinition=native("AngleExtentDefinition", angle=parameter, isSymmetric=False))
        one = inspect_feature(self.doc, "a", "revolve")
        self.assertEqual((one["operation"], one["is_solid"], one["projected_axis"]), ("cut", True, True))
        self.assertEqual(one["axis"]["ref"]["entity_token"], "rotation-line")
        self.assertEqual(one["profiles"]["items"][0]["sketch"]["ref"]["entity_token"], "section")
        self.assertAlmostEqual(one["extent"]["angle"]["value"], -80)
        self.assertEqual(one["extent"]["angle"]["expression"], "sweepAngle")
        f.extentDefinition.isSymmetric = True
        parameter.value = radians(35)
        symmetric = inspect_feature(self.doc, "a", "revolve")
        self.assertTrue(symmetric["extent"]["symmetric"])
        self.assertAlmostEqual(symmetric["extent"]["angle"]["value"], 35)
        f.extentDefinition = native("TwoSidesAngleExtentDefinition", angleOne=Object(value=radians(50)),
                                    angleTwo=Object(value=radians(20)))
        two = inspect_feature(self.doc, "a", "revolve")["extent"]
        self.assertEqual(two["kind"], "two_angles")
        self.assertAlmostEqual(two["angle_one"]["value"], 50)
        self.assertAlmostEqual(two["angle_two"]["value"], 20)

    def test_revolve_reads_path_sources_and_keeps_to_object_targets_ordered(self):
        line = self.register("SketchLine", "curve", is_sketch_curve=True,
                             parentSketch=self.register("Sketch", "layout", name="Open section"))
        edge = self.register("BRepEdge", "edge")
        face = self.register("BRepFace", "stop-face")
        plane = self.register("ConstructionPlane", "stop-plane")
        path = native("Path", **vars(items(Object(entity=line), Object(entity=edge))))
        f = self.register("RevolveFeature", "revolve", parentComponent=self.component, isParametric=True, isSolid=False,
                          operation=3, profile=path,
                          extentDefinition=native("TwoSidesToExtentDefinition", toEntityOne=face, toEntityTwo=plane,
                                                  matchShape=True))
        result = inspect_feature(self.doc, "a", "revolve")
        self.assertEqual(result["profiles"], {"total": None, "items": []})
        self.assertFalse(result["is_solid"])
        self.assertEqual([row["type"] for row in result["profile_path"]["items"]], ["SketchLine", "BRepEdge"])
        self.assertEqual(result["profile_path"]["items"][0]["sketch"]["name"], "Open section")
        self.assertIsNone(result["profile_path"]["items"][1]["sketch"])
        self.assertNotIn("match_shape", result["extent"])
        self.assertEqual([result["extent"][k]["ref"]["entity_token"] for k in ("target_one", "target_two")],
                         ["stop-face", "stop-plane"])
        f.extentDefinition = native("OneSideToExtentDefinition", toEntity=face, matchShape=False)
        one = inspect_feature(self.doc, "a", "revolve")["extent"]
        self.assertNotIn("match_shape", one)
        self.assertEqual(one["target"]["ref"]["entity_token"], "stop-face")
        f.isParametric = False
        direct = inspect_feature(self.doc, "a", "revolve")
        self.assertFalse(direct["is_solid"])
        for key in ("operation", "axis", "projected_axis", "profile_path", "extent"):
            self.assertIsNone(direct[key])

    def test_rectangular_pattern_reads_signed_directions_and_retains_native_position_count(self):
        axis = self.register("ConstructionAxis", "axis", name="X axis")
        first = self.register("Occurrence", "component-1", name="Bracket:1")
        second = self.register("Occurrence", "component-2", name="Screw:1")
        timeline = self.doc.design.timeline = Object(markerPosition=7)
        self.register("RectangularPatternFeature", "pattern", parentComponent=self.component, isParametric=True,
                      healthState=0, timelineObject=Object(index=4), patternEntityType=3, patternDistanceType=0,
                      quantityOne=Object(name="d4", expression="columns", value=4.0),
                      distanceOne=Object(value=-12.0), directionOneEntity=axis, isSymmetricInDirectionOne=True,
                      quantityTwo=Object(value=2.0), distanceTwo=Object(value=0.0), isSymmetricInDirectionTwo=False,
                      patternElements=items(*(Object(isSuppressed=index == 2) for index in range(8))),
                      inputEntities=items(first, second))
        at_end = inspect_feature(self.doc, "a", "pattern")
        self.assertEqual((at_end["distance_mode"], at_end["input_kind"], at_end["position_count"]),
                         ("extent", "occurrences", 8))
        direction = at_end["direction_one"]
        self.assertEqual(direction["quantity"], {"name": "d4", "expression": "columns", "value": 4, "unit": "count"})
        self.assertEqual(direction["distance"]["value"], -120)
        self.assertTrue(direction["symmetric"])
        self.assertEqual(direction["entity"]["ref"]["entity_token"], "axis")
        self.assertIsNone(at_end["direction_two"]["entity"])
        self.assertEqual(at_end["direction_two"]["distance"]["value"], 0)
        self.assertEqual(at_end["suppressed_position_count"], 1)
        self.assertEqual(at_end["inputs"], {"total": None, "items": []})
        self.assertEqual(timeline.markerPosition, 7)
        timeline.markerPosition = 4
        at_start = inspect_feature(self.doc, "a", "pattern")
        self.assertTrue(at_start["inputs_at_feature_start"])
        self.assertEqual([e["ref"]["entity_token"] for e in at_start["inputs"]["items"]], ["component-1", "component-2"])
        self.assertEqual(at_start["position_count"], 8)
        self.assertEqual(timeline.markerPosition, 4)
        del sys.modules["adsk.fusion"].PatternEntityTypes.ConstructionGeometryPatternType
        self.assertEqual(inspect_feature(self.doc, "a", "pattern"), at_start)

    def test_circular_pattern_reports_suppressed_positions_and_direct_history_as_unavailable(self):
        axis = self.register("SketchCircle", "axis", is_sketch_curve=True)
        feature = self.register("CircularPatternFeature", "pattern", parentComponent=self.component, isParametric=True,
                                quantity=Object(value=5.0), totalAngle=Object(value=radians(-120)), isSymmetric=True,
                                axis=axis, patternElements=items(Object(isSuppressed=True), Object(isSuppressed=False),
                                    Object(isSuppressed=False), Object(isSuppressed=True), Object(isSuppressed=False)),
                                suppressedElementsIds=[0, 3, 87])
        result = inspect_feature(self.doc, "a", "pattern")
        self.assertEqual((result["position_count"], result["suppressed_position_count"], result["quantity"]["value"]), (5, 2, 5))
        self.assertAlmostEqual(result["total_angle"]["value"], -120)
        self.assertTrue(result["symmetric"])
        self.assertEqual(result["axis"]["type"], "SketchCircle")
        feature.quantity.value = 2.5
        feature.patternElements = items(Object(isSuppressed=False), Object())
        malformed = inspect_feature(self.doc, "a", "pattern")
        self.assertIsNone(malformed["quantity"]["value"])
        self.assertIsNone(malformed["suppressed_position_count"])
        feature.patternElements = Object(count=1001, item=lambda index: self.fail("Scanned a large pattern"))
        large = inspect_feature(self.doc, "a", "pattern")
        self.assertEqual(large["position_count"], 1001)
        self.assertIsNone(large["suppressed_position_count"])
        feature.isParametric = False
        direct = inspect_feature(self.doc, "a", "pattern")
        self.assertEqual(direct["position_count"], 1001)
        self.assertFalse(direct["inputs_at_feature_start"])
        for field in ("axis", "quantity", "total_angle", "symmetric", "input_kind", "suppressed_position_count"):
            self.assertIsNone(direct[field])

    def test_shell_reports_settings_and_only_reads_original_inputs_at_feature_start(self):
        source_face = self.register("BRepFace", "opening")
        source_body = self.register("BRepBody", "stock", name="Closed stock")
        wall = self.register("BRepFace", "wall")
        unexpected = self.register("BRepEdge", "edge")
        timeline = self.doc.design.timeline = Object(markerPosition=9)
        inside = Object(name="d4", expression="wallThickness", value=.25)
        outside = Object(name="d5", expression="1 mm", value=.1)

        class GuardedShell:
            @property
            def inputEntities(inner):
                if timeline.markerPosition != 4:
                    raise AssertionError("Original shell inputs read at the wrong position")
                return items(source_face, unexpected, source_body)

        shell = GuardedShell()
        shell.__dict__.update(vars(native("ShellFeature", name="Housing shell", parentComponent=self.component,
                                          isParametric=True, healthState=0, timelineObject=Object(index=4),
                                          shellType=1, isTangentChain=True, insideThickness=inside,
                                          outsideThickness=outside, faces=items(wall))))
        self.entities["shell"] = [shell]
        finish = inspect_feature(self.doc, "a", "shell")
        self.assertEqual((finish["shell_type"], finish["is_tangent_chain"]), ("rounded", True))
        self.assertEqual((finish["inside_thickness"]["expression"], finish["inside_thickness"]["value"],
                          finish["outside_thickness"]["value"]), ("wallThickness", 2.5, 1))
        self.assertEqual(finish["inputs"], {"total": None, "items": []})
        self.assertEqual(finish["generated_faces"]["items"][0]["ref"]["entity_token"], "wall")
        self.assertEqual(timeline.markerPosition, 9)
        timeline.markerPosition = 4
        shell.timelineObject.isRolledBack = True
        shell.faces = items()
        start = inspect_feature(self.doc, "a", "shell")
        self.assertEqual(start["health"], "rolled_back")
        self.assertTrue(start["inputs_at_feature_start"])
        self.assertEqual(start["inputs"]["total"], 3)
        self.assertEqual([(e["index"], e["type"], e["ref"]["entity_token"]) for e in start["inputs"]["items"]],
                         [(0, "BRepFace", "opening"), (2, "BRepBody", "stock")])
        self.assertEqual(start["generated_faces"], {"total": 0, "items": []})
        self.assertEqual(timeline.markerPosition, 4)

    def test_direct_shell_has_generated_faces_and_no_recorded_definition(self):
        face = self.register("BRepFace", "wall")
        self.register("ShellFeature", "shell", parentComponent=self.component, isParametric=False, shellType=1,
                      isTangentChain=False, insideThickness=Object(value=.25), inputEntities=items(), faces=items(face))
        direct = inspect_feature(self.doc, "a", "shell")
        self.assertEqual(direct["generated_faces"]["total"], 1)
        self.assertFalse(direct["inputs_at_feature_start"])
        self.assertEqual(direct["inputs"], {"total": None, "items": []})
        for key in ("shell_type", "is_tangent_chain", "inside_thickness", "outside_thickness"):
            self.assertIsNone(direct[key])

    def test_chamfer_keeps_mixed_settings_original_inputs_and_generated_faces_distinct(self):
        edge = self.register("BRepEdge", "edge")
        face = self.register("BRepFace", "face")
        bevel = self.register("BRepFace", "bevel")
        extrusion = self.register("ExtrudeFeature", "input", native_feature=True, name="Plate")
        self.doc.design.timeline = Object(markerPosition=8)
        distance = Object(name="d4", expression="bevelWidth", value=.2)
        other = Object(name="d5", expression="4 mm", value=.4)
        angle = Object(name="d6", expression="35 deg", value=radians(35))
        sets = items(native("EqualDistanceChamferEdgeSet", distance=distance, isTangentChain=True,
                            edges=items(face, extrusion)),
                     native("TwoDistancesChamferEdgeSet", distanceOne=distance, distanceTwo=other, isFlipped=True,
                            edges=items(edge), isTangentChain=False),
                     native("DistanceAndAngleChamferEdgeSet", distance=distance, angle=angle, isFlipped=False,
                            edges=items(edge)), native("UnknownChamferEdgeSet"))
        chamfer = self.register("ChamferFeature", "bevel-feature", parentComponent=self.component, name="Bevel",
                                isParametric=True, cornerType=2, timelineObject=Object(index=4), healthState=0,
                                faces=items(bevel), edgeSets=sets)
        finish = inspect_feature(self.doc, "a", "bevel-feature")
        equal, two, angled, unknown = finish["edge_sets"]["items"]
        self.assertEqual((finish["corner_type"], equal["kind"], equal["distance"]["expression"],
                          equal["is_tangent_chain"]), ("blend", "equal_distance", "bevelWidth", True))
        self.assertNotIn("is_flipped", equal)
        self.assertEqual((two["distance_one"]["value"], two["distance_two"]["value"], two["is_flipped"]), (2, 4, True))
        self.assertAlmostEqual(angled["angle"]["value"], 35)
        self.assertIs(angled["is_flipped"], False)
        self.assertEqual((unknown["kind"], unknown["type"]), ("unsupported", "UnknownChamferEdgeSet"))
        self.assertEqual([row["inputs"]["total"] for row in (equal, two, angled)], [None, None, None])
        self.assertEqual(finish["generated_faces"]["items"][0]["ref"]["entity_token"], "bevel")
        self.assertEqual(self.doc.design.timeline.markerPosition, 8)
        self.doc.design.timeline.markerPosition = 4
        start = inspect_feature(self.doc, "a", "bevel-feature")
        self.assertTrue(start["inputs_at_feature_start"])
        original = start["edge_sets"]["items"][0]["inputs"]
        self.assertEqual([(e["role"], e["ref"]["entity_token"]) for e in original["items"]],
                         [("face", "face"), ("feature", "input")])
        self.assertEqual(start["edge_sets"]["items"][1]["inputs"]["items"][0]["role"], "edge")
        self.assertEqual(self.doc.design.timeline.markerPosition, 4)
        chamfer.isParametric = False
        direct = inspect_feature(self.doc, "a", "bevel-feature")
        self.assertEqual((direct["corner_type"], direct["inputs_at_feature_start"], direct["edge_sets"]["total"]),
                         (None, False, None))
        self.assertEqual(direct["generated_faces"], finish["generated_faces"])

    def test_only_first_child_is_at_feature_start_when_its_timeline_group_is_collapsed(self):
        edge = self.register("BRepEdge", "edge")
        first, later = Object(), Object(index=-1)
        group = Object(isCollapsed=True, index=3, item=(first, later).__getitem__)
        first.parentGroup = later.parentGroup = group
        timeline = self.doc.design.timeline = Object(markerPosition=3)
        for token, timeline_item in (("first", first), ("later", later)):
            self.register("ChamferFeature", token, parentComponent=self.component, isParametric=True,
                          timelineObject=timeline_item, edgeSets=items(native("EqualDistanceChamferEdgeSet", edges=items(edge))))

        def inspect_inputs(token):
            result = inspect_feature(self.doc, "a", token)
            return result["inputs_at_feature_start"], result["edge_sets"]["items"][0]["inputs"]["total"]

        self.assertEqual(inspect_inputs("first"), (True, 1))
        self.assertEqual(inspect_inputs("later"), (False, None))
        self.assertTrue(group.isCollapsed)
        self.assertEqual(timeline.markerPosition, 3)
        timeline.markerPosition = 4
        self.assertEqual(inspect_inputs("first"), (False, None))
        timeline.markerPosition = 3
        group.isCollapsed = False
        self.assertEqual(inspect_inputs("first"), (False, None))

    def test_two_sides_keep_signed_parameter_and_termination_object_distinct(self):
        sketch = self.register("Sketch", "layout", name="Layout")
        profile = self.register("Profile", "profile", parentSketch=sketch)
        target = self.register("ConstructionPlane", "stop", name="Stop plane")
        self.extrude(profile=profile, extentType=1, extentOne=native("DistanceExtentDefinition",
                     distance=Object(value=1.5, expression="plateDepth", name="d1")),
                     extentTwo=native("ToEntityExtentDefinition", entity=target, offset=Object(value=-0.1, name="d2")))
        result = inspect_feature(self.doc, "a", "extrude")
        self.assertEqual((result["operation"], result["extent_mode"]), ("cut", "two_sided"))
        self.assertEqual(result["extent_one"]["distance"], {"value": 15, "name": "d1", "expression": "plateDepth", "unit": "mm"})
        self.assertEqual(result["extent_two"]["offset"]["value"], -1)
        self.assertEqual(result["extent_two"]["target"]["ref"]["entity_token"], "stop")
        self.assertEqual(result["profiles"]["items"][0]["sketch"]["ref"]["entity_token"], "layout")

    def test_direct_feature_withholds_definition_and_refs_must_resolve_to_owned_extrusions(self):
        feature = self.extrude(isParametric=False, healthState=5)
        output = inspect_feature(self.doc, "a", "extrude")
        self.assertIs(output["parametric"], False)
        self.assertEqual(output["profiles"], {"total": None, "items": []})
        self.assertIsNone(output["extent_mode"])
        feature.parentComponent.parentDesign = object()
        for token, error in (("extrude", "expected_feature_owned_by_target_design"), ("stale", "entity_stale")):
            with self.assertRaisesRegex(InspectionError, error):
                inspect_feature(self.doc, "a", token)
        self.register("Sketch", "wrong")
        with self.assertRaisesRegex(InspectionError, "expected_supported_feature"):
            inspect_feature(self.doc, "a", "wrong")

    def test_symmetric_definition_uses_its_own_accessor_and_inactive_timeline_state(self):
        self.extrude(extentType=2, timelineObject=Object(isSuppressed=False, isRolledBack=True),
                     symmetricExtent=native("SymmetricExtentDefinition", isFullLength=True,
                         distance=Object(value=2.5), taperAngle=Object(value=radians(-5))))
        result = inspect_feature(self.doc, "a", "extrude")
        self.assertEqual(result["health"], "rolled_back")
        self.assertIs(result["extent_one"]["full_length"], True)
        self.assertEqual(result["extent_one"]["distance"]["value"], 25)
        self.assertAlmostEqual(result["taper_one"]["value"], -5)

    def test_body_target_reports_chain_and_near_or_far_without_a_depth_value(self):
        target = self.register("BRepBody", "body", name="Stop")
        self.extrude(extentOne=native("ToEntityExtentDefinition", entity=target, isMinimumSolution=False, isChained=True))
        result = inspect_feature(self.doc, "a", "extrude")["extent_one"]
        self.assertEqual((result["kind"], result["body_solution"], result["is_chained"]), ("to_object", "far", True))
        self.assertNotIn("distance", result)

    def test_fillet_settings_stay_available_after_original_input_edges_are_consumed(self):
        edge = self.register("BRepEdge", "source")
        face = self.register("BRepFace", "result")
        edge_set = native("VariableRadiusFilletEdgeSet", isTangentChain=False, continuity=1, edges=items(edge),
                          startRadius=Object(value=.1), endRadius=Object(value=.4),
                          midPositions=items(Object(value=.75), Object(value=.25)),
                          midRadii=items(Object(value=.3), Object(value=.2)))
        marker = Object(markerPosition=8)
        self.doc.design.timeline = marker
        self.register("FilletFeature", "fillet", parentComponent=self.component, name="Round", isParametric=True,
                      filletFeatureType=0, healthState=0, timelineObject=Object(index=4), faces=items(face),
                      edgeSets=items(edge_set))
        finished = inspect_feature(self.doc, "a", "fillet")
        result_set, = finished["edge_sets"]["items"]
        self.assertEqual(result_set["inputs"], {"total": None, "items": []})
        self.assertEqual(finished["generated_faces"]["items"][0]["ref"]["entity_token"], "result")
        self.assertEqual([(row["position"]["value"], row["radius"]["value"]) for row in result_set["stations"]["items"]],
                         [(.75, 3), (.25, 2)])
        self.assertEqual(marker.markerPosition, 8)
        marker.markerPosition = 4
        at_start = inspect_feature(self.doc, "a", "fillet")
        self.assertIs(at_start["inputs_at_feature_start"], True)
        self.assertEqual(at_start["edge_sets"]["items"][0]["inputs"]["items"][0]["ref"]["entity_token"], "source")
        self.assertEqual(marker.markerPosition, 4)

    def test_fillet_never_pairs_inconsistent_station_lists_or_invents_direct_history(self):
        edge_set = native("VariableRadiusFilletEdgeSet", midPositions=items(Object(value=.25)), midRadii=items())
        feature = self.register("FilletFeature", "fillet", parentComponent=self.component, name="Round", isParametric=True,
                                filletFeatureType=0, healthState=0, faces=items(), edgeSets=items(edge_set))
        result = inspect_feature(self.doc, "a", "fillet")
        self.assertEqual(result["edge_sets"]["items"][0]["stations"], {"total": None, "items": []})
        feature.isParametric = False
        self.assertEqual(inspect_feature(self.doc, "a", "fillet")["edge_sets"], {"total": None, "items": []})

    def test_fillet_inputs_recognize_native_feature_subclasses(self):
        body_feature = self.register("CopyPasteBody", "paste", native_feature=True)
        unsupported = self.register("Occurrence", "occurrence")
        edge_set = native("ChordLengthFilletEdgeSet", edges=items(body_feature, unsupported))
        self.doc.design.timeline = Object(markerPosition=2)
        self.register("FilletFeature", "fillet", parentComponent=self.component, isParametric=True,
                      filletFeatureType=0, timelineObject=Object(index=2), edgeSets=items(edge_set))
        inputs = inspect_feature(self.doc, "a", "fillet")["edge_sets"]["items"][0]["inputs"]
        self.assertEqual(inputs["total"], 2)
        self.assertEqual([(row["type"], row["role"]) for row in inputs["items"]], [("CopyPasteBody", "feature")])

    def test_hole_separates_drill_dimensions_from_partial_thread_settings(self):
        feature = self.hole(holeType=1, holeTapType=2, holeDiameter=Object(value=.6, name="d1"),
                           tipAngle=Object(value=radians(118)), counterboreDiameter=Object(value=1.1),
                           counterboreDepth=Object(value=.4),
                           extentDefinition=native("DistanceExtentDefinition", distance=Object(value=1.4, expression="depth")),
                           holePositionDefinition=native("SketchPointsHolePositionDefinition", sketchPoints=items(1, 2)),
                           tappedHoleInfo=Object(threadType="ISO Metric profile", threadDesignation="M6x1", threadClass="6H",
                                                 isRightHanded=True, isTapered=False),
                           thread=Object(isModeled=False, isFullLength=False, threadLength=Object(value=.8),
                                         threadOffset=Object(value=.2)))
        result = inspect_feature(self.doc, "a", "hole")
        self.assertEqual((result["hole_kind"], result["tap_kind"]), ("counterbore", "tapped"))
        self.assertEqual(result["diameter_parameter"]["value"], 6)
        self.assertAlmostEqual(result["tip_angle"]["value"], 118)
        self.assertEqual(result["extent"]["distance"]["expression"], "depth")
        self.assertEqual(result["position_definition"]["sketch_point_count"], 2)
        self.assertEqual(result["counterbore"]["depth"]["value"], 4)
        self.assertEqual((result["thread"]["designation"], result["thread"]["length"]["value"],
                          result["thread"]["offset"]["value"]), ("M6x1", 8, 2))
        feature.thread.isFullLength = True
        full = inspect_feature(self.doc, "a", "hole")["thread"]
        self.assertIs(full["full_length"], True)
        self.assertIsNone(full["length"])
        self.assertIsNone(full["offset"])

    def test_single_sketch_point_count_requires_a_native_point(self):
        position = native("SketchPointHolePositionDefinition", sketchPoint=native("SketchPoint"))
        self.hole(holePositionDefinition=position)
        self.assertEqual(inspect_feature(self.doc, "a", "hole")["position_definition"]["sketch_point_count"], 1)
        position.sketchPoint = None
        self.assertIsNone(inspect_feature(self.doc, "a", "hole")["position_definition"]["sketch_point_count"])

    def test_hole_uses_native_legacy_terminations_and_withholds_direct_history(self):
        plane = self.register("ConstructionPlane", "stop", name="Drill stop")
        feature = self.hole(extentDefinition=native("OneSideToExtentDefinition", toEntity=plane, matchShape=False))
        to_object = inspect_feature(self.doc, "a", "hole")["extent"]
        self.assertEqual(to_object["target"]["ref"]["entity_token"], "stop")
        self.assertNotIn("distance", to_object)
        feature.extentDefinition = native("AllExtentDefinition", direction=0)
        self.assertEqual(inspect_feature(self.doc, "a", "hole")["extent"], {"kind": "through_all", "positive_direction": True})
        feature.isParametric = False
        result = inspect_feature(self.doc, "a", "hole")
        self.assertIsNone(result["extent"])
        self.assertIsNone(result["hole_kind"])

    def test_multiple_profile_results_preserve_native_count_in_a_bounded_result(self):
        sketch = self.register("Sketch", "齒" * 700, name="⚙" * 512)
        profiles = [self.register("Profile", f"{i}-" + "齒" * 700, parentSketch=sketch) for i in range(120)]
        collection = native("ObjectCollection", count=len(profiles), item=profiles.__getitem__)
        self.extrude(profile=collection, extentOne=native("ThroughAllExtentDefinition", isPositiveDirection=False))
        result = inspect_feature(self.doc, "a", "extrude")
        self.assertEqual(result["profiles"]["total"], 120)
        count = len(result["profiles"]["items"])
        self.assertGreater(count, 0)
        self.assertLess(count, 120)
        self.assertLessEqual(json_size(result), MAX_BYTES)
        self.assertEqual([row["index"] for row in result["profiles"]["items"]], list(range(count)))
        self.assertEqual(result["extent_one"], {"kind": "through_all", "positive_direction": False})

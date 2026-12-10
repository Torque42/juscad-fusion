from copy import deepcopy
import hashlib
import math
import unittest

from backend.agent import ToolError, valid_result, validate_call
from backend.inspection import returned_refs


class DocumentResultTests(unittest.TestCase):
    def test_inspect_offset_scale_and_pipe_validates_original_reference_scope(self):
        base = dict(document_id="a", document_name="Design", name="Feature", component_name="Root",
                    parametric=True, health="rolled_back", message=None, inputs_at_feature_start=True)
        ref = dict(document_id="a", entity_token="source")
        foreign = ref | {"document_id": "b"}
        entity = dict(name=None, ref=ref)
        empty = dict(total=None, items=[])
        geometry = dict(associated_bodies=empty, associated_faces=empty)
        distance = dict(unit="mm", name="d3", expression="-wall", value=-2)
        offset = base | geometry | dict(type="OffsetFacesFeature", distance=distance,
                                        inputs=dict(total=1, items=[entity | dict(type="BRepFace", index=0)]))
        pivot = entity | dict(type="ConstructionPoint")
        ratio = dict(unit="ratio", name="d4", expression="scaleRatio", value=1.5)
        scale = base | geometry | dict(type="ScaleFeature", is_uniform=True, scale_factor=ratio, x_scale=None,
                                       y_scale=None, z_scale=None, pivot=pivot, inputs=empty)
        sketch = entity | dict(type="Sketch", ref=ref | {"entity_token": "sketch"})
        segment = entity | dict(type="SketchLine", index=0, sketch=sketch, opposes_source=False)
        path = dict(closed=False, total=1, items=[segment])
        fraction = dict(unit="fraction", name="d2", expression="0.4", value=0.4)
        pipe = base | dict(type="PipeFeature", operation="new_body", section_type="circular",
                           section_size=distance | {"value": 12, "expression": "12 mm"}, is_hollow=False,
                           wall_thickness=None, distance_one=fraction, distance_two=None, path=path)

        for result, refs in ((offset, [ref]), (scale, [ref]), (pipe, [ref, sketch["ref"]])):
            with self.subTest(feature_type=result["type"]):
                self.assertTrue(valid_result("inspect_feature", result, "a"))
                self.assertEqual(list(returned_refs("inspect_feature", result)), refs)
                self.assertFalse(valid_result("inspect_feature", result | {"inputs_at_feature_start": False}, "a"))

        self.assertFalse(valid_result("inspect_feature", offset | {"inputs": dict(total=1, items=[
            offset["inputs"]["items"][0] | {"ref": foreign}])}, "a"))
        self.assertFalse(valid_result("inspect_feature", scale | {"pivot": pivot | {"ref": foreign}}, "a"))
        self.assertFalse(valid_result("inspect_feature", scale | {"x_scale": ratio}, "a"))
        for unsupported in (False, None, 1, 1.0):
            self.assertFalse(valid_result("inspect_feature", pipe | {"parametric": unsupported}, "a"))
        self.assertFalse(valid_result("inspect_feature", pipe | {"distance_two": fraction}, "a"))
        self.assertFalse(valid_result("inspect_feature", pipe | {"path": path | {"items": [
            segment | {"sketch": sketch | {"ref": foreign}}]}}, "a"))

    def test_web_validates_extend_curves_and_document_scoped_refs(self):
        ref = dict(document_id="a", entity_token="curve")
        sketch = dict(type="Sketch", name="Web layout", ref=ref | {"entity_token": "sketch"})
        curve = dict(index=0, type="SketchLine", name=None, ref=ref, sketch=sketch)
        body = dict(index=0, type="BRepBody", name="Channel", ref=ref | {"entity_token": "body"})
        face = dict(index=0, type="BRepFace", name=None, ref=ref | {"entity_token": "face"})
        result = dict(type="WebFeature", document_id="a", document_name="Design", name="Web", component_name="Root",
                      parametric=True, health="rolled_back", message=None, is_symmetric=True, is_direction_flipped=False,
                      extend_curves=False, extent_type="to_next", depth=None,
                      thickness=dict(unit="mm", name="d4", expression="wall", value=4),
                      inputs_at_feature_start=True, profile_curves=dict(total=1, items=[curve]),
                      associated_bodies=dict(total=1, items=[body]), associated_faces=dict(total=1, items=[face]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [ref, sketch["ref"], body["ref"], face["ref"]])
        self.assertFalse(valid_result("inspect_feature", result | {"type": "RibFeature"}, "a"))
        self.assertFalse(valid_result("inspect_feature", result | {"extend_curves": "true"}, "a"))
        self.assertFalse(valid_result("inspect_feature", result | {"inputs_at_feature_start": False}, "a"))
        foreign = sketch | {"ref": ref | {"document_id": "b"}}
        self.assertFalse(valid_result("inspect_feature", result | {
            "profile_curves": dict(total=1, items=[curve | {"sketch": foreign}])}, "a"))
        direct = dict(parametric=False, thickness=None, is_symmetric=None, is_direction_flipped=None, extent_type=None,
                      depth=None, inputs_at_feature_start=False, profile_curves=dict(total=None, items=[]))
        self.assertFalse(valid_result("inspect_feature", result | direct, "a"))
        self.assertTrue(valid_result("inspect_feature", result | direct | {"extend_curves": None}, "a"))

    def test_rib_validates_depth_and_original_curve_and_sketch_refs(self):
        ref = dict(document_id="a", entity_token="curve")
        sketch = dict(type="Sketch", name="Brace profile", ref=ref | {"entity_token": "sketch"})
        curve = dict(index=0, type="SketchLine", name=None, ref=ref, sketch=sketch)
        body = dict(index=0, type="BRepBody", name="Bracket", ref=ref | {"entity_token": "body"})
        face = dict(index=0, type="BRepFace", name=None, ref=ref | {"entity_token": "face"})
        result = dict(type="RibFeature", document_id="a", document_name="Design", name="Brace", component_name="Root",
                      parametric=True, health="rolled_back", message=None, is_symmetric=True, is_direction_flipped=False,
                      extent_type="distance", depth=dict(unit="mm", name="d5", expression="travel", value=35),
                      thickness=dict(unit="mm", name="d4", expression="wall", value=4),
                      inputs_at_feature_start=True, profile_curves=dict(total=1, items=[curve]),
                      associated_bodies=dict(total=1, items=[body]), associated_faces=dict(total=1, items=[face]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [ref, sketch["ref"], body["ref"], face["ref"]])
        self.assertTrue(valid_result("inspect_feature", result | {"extent_type": "to_next", "depth": None}, "a"))
        foreign = ref | {"document_id": "b"}
        for change in (dict(inputs_at_feature_start=False), dict(parametric=False), dict(extent_type="to_next"),
                       dict(depth=result["depth"] | {"unit": "deg"}),
                       dict(profile_curves=dict(total=1, items=[curve | {"type": "BRepEdge", "sketch": None}])),
                       dict(profile_curves=dict(total=1, items=[curve | {"sketch": sketch | {"ref": foreign}}]))):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        for key, row in (("profile_curves", curve), ("associated_bodies", body), ("associated_faces", face)):
            self.assertFalse(valid_result(
                "inspect_feature", result | {key: dict(total=1, items=[row | {"ref": foreign}])}, "a"))
        direct = dict(parametric=False, thickness=None, is_symmetric=None, is_direction_flipped=None, extent_type=None,
                      depth=None, inputs_at_feature_start=False, profile_curves=dict(total=None, items=[]))
        self.assertTrue(valid_result("inspect_feature", result | direct, "a"))

    def test_draft_validates_angle_modes_and_document_scoped_geometry(self):
        ref = dict(document_id="a", entity_token="original")
        original = dict(index=0, type="BRepFace", name=None, ref=ref)
        pull = dict(type="ConstructionPlane", name="Pull plane", ref=ref | {"entity_token": "plane"})
        body = dict(index=0, type="BRepBody", name="Stock", ref=ref | {"entity_token": "body"})
        face = original | {"ref": ref | {"entity_token": "drafted"}}
        angle = dict(unit="deg", name="d4", expression="slope", value=3)
        single = dict(kind="angle", angle=angle, symmetric=True)
        two = dict(kind="two_angles", angle_one=angle, angle_two=angle | {"value": -7})
        result = dict(type="DraftFeature", document_id="a", document_name="Design", name="Draft", component_name="Root",
                      parametric=True, health="rolled_back", message=None, definition=two, pull_reference=pull,
                      is_direction_flipped=True, is_tangent_chain=False, inputs_at_feature_start=True,
                      inputs=dict(total=1, items=[original]), associated_bodies=dict(total=1, items=[body]),
                      associated_faces=dict(total=1, items=[face]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertTrue(valid_result("inspect_feature", result | {"definition": single}, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [pull["ref"], ref, body["ref"], face["ref"]])
        foreign = ref | {"document_id": "b"}
        for change in (dict(inputs_at_feature_start=False), dict(parametric=False),
                       dict(pull_reference=pull | {"type": "ConstructionAxis"}),
                       dict(pull_reference=pull | {"ref": foreign}),
                       dict(definition=two | {"symmetric": True}),
                       dict(definition=single | {"angle": angle | {"unit": "mm"}})):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        for key, row in (("inputs", original), ("associated_bodies", body), ("associated_faces", face)):
            self.assertFalse(valid_result(
                "inspect_feature", result | {key: dict(total=1, items=[row | {"ref": foreign}])}, "a"))
        direct = dict(parametric=False, definition=None, pull_reference=None, is_direction_flipped=None,
                      is_tangent_chain=None, inputs_at_feature_start=False, inputs=dict(total=None, items=[]))
        self.assertTrue(valid_result("inspect_feature", result | direct, "a"))

    def test_thicken_validates_timeline_position_and_original_and_associated_refs(self):
        ref = dict(document_id="a", entity_token="sheet")
        original = dict(index=0, type="BRepBody", name="Open sheet", ref=ref)
        body = dict(index=0, type="BRepBody", name="Wall", ref=ref | {"entity_token": "wall"})
        face = dict(index=0, type="BRepFace", name=None, ref=ref | {"entity_token": "face"})
        result = dict(type="ThickenFeature", document_id="a", document_name="Design", name="Wall Thicken",
                      component_name="Root", parametric=True, health="healthy", message=None, is_symmetric=False,
                      operation="new_body", is_tangent_chain=True, corner_type="sharp",
                      thickness=dict(unit="mm", name="d3", expression="-wall", value=-4),
                      inputs_at_feature_start=True, inputs=dict(total=1, items=[original]),
                      associated_bodies=dict(total=1, items=[body]), associated_faces=dict(total=1, items=[face]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [ref, body["ref"], face["ref"]])
        for key, item in (("inputs", original), ("associated_bodies", body), ("associated_faces", face)):
            foreign = item | {"ref": ref | {"document_id": "b"}}
            self.assertFalse(valid_result("inspect_feature", result | {key: dict(total=1, items=[foreign])}, "a"))
            wrong_type = item | {"type": "Sketch"}
            self.assertFalse(valid_result("inspect_feature", result | {key: dict(total=1, items=[wrong_type])}, "a"))
        for change in (dict(inputs_at_feature_start=False), dict(parametric=False), dict(corner_type="other"),
                       dict(thickness=result["thickness"] | {"unit": "deg"})):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        current = result | dict(inputs_at_feature_start=False, inputs=dict(total=None, items=[]))
        self.assertTrue(valid_result("inspect_feature", current, "a"))
        self.assertTrue(valid_result("inspect_feature", current | dict(
            parametric=False, operation=None, thickness=None, is_symmetric=None, is_tangent_chain=None,
            corner_type=None), "a"))

    def test_thread_validates_partial_settings_and_all_scoped_refs(self):
        ref = {"document_id": "a", "entity_token": "input"}
        face = dict(index=0, type="BRepFace", name=None, ref=ref)
        output = face | {"ref": ref | {"entity_token": "output"}}
        body = dict(index=0, type="BRepBody", name="Shaft", ref=ref | {"entity_token": "shaft"})
        thread = dict(standard="ISO Metric profile", nominal_size="8.0", designation="M8x1.25", thread_class="6g",
                      right_handed=False, internal=False, tapered=False, pitch_mm=1.25, modeled=True,
                      full_length=False, reference_end="high", length=None, offset=None)
        result = dict(type="ThreadFeature", document_id="a", document_name="Design", name="Shaft thread",
                      component_name="Root", parametric=True, health="rolled_back", message=None, thread=thread,
                      from_tapped_hole=False, inputs_at_feature_start=True, input_cylindrical_faces=dict(total=1, items=[face]),
                      associated_bodies=dict(total=1, items=[body]), associated_faces=dict(total=1, items=[output]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [ref, body["ref"], output["ref"]])
        for change in (dict(parametric=False), dict(inputs_at_feature_start=False), dict(from_tapped_hole=True),
                       dict(thread=thread | {"pitch_mm": 0}), dict(thread=thread | {"full_length": True})):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        for key, item in (("input_cylindrical_faces", face), ("associated_bodies", body), ("associated_faces", output)):
            foreign = item | {"ref": ref | {"document_id": "b"}}
            self.assertFalse(valid_result("inspect_feature", result | {key: dict(total=1, items=[foreign])}, "a"))
        latest = result | dict(inputs_at_feature_start=False, input_cylindrical_faces=dict(total=None, items=[]))
        self.assertTrue(valid_result("inspect_feature", latest, "a"))
        self.assertTrue(valid_result("inspect_feature", latest | {"parametric": False}, "a"))
        self.assertFalse(valid_result("inspect_feature", result | {
            "thread": thread | {"reference_end": None}, "from_tapped_hole": True}, "a"))

    def test_split_body_validates_original_inputs_and_all_scoped_refs(self):
        ref = dict(document_id="a", entity_token="curve")
        sketch = dict(type="Sketch", name="Splitter", ref=ref | {"entity_token": "sketch"})
        tool = dict(type="SketchLine", name=None, ref=ref, sketch=sketch, is_solid=None)
        body = dict(type="BRepBody", index=1, name="Stock", ref=ref | {"entity_token": "stock"})
        result = dict(type="SplitBodyFeature", document_id="a", document_name="Design", name="Split", component_name="Root",
                      parametric=True, health="rolled_back", message=None, extend_splitting_tool=True,
                      inputs_at_feature_start=True, splitting_tool=tool, split_bodies=dict(total=2, items=[body]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [ref, sketch["ref"], body["ref"]])
        foreign = ref | {"document_id": "b"}
        for change in (dict(extend_splitting_tool=1), dict(inputs_at_feature_start=False), dict(parametric=False),
                       dict(splitting_tool=tool | {"ref": foreign}), dict(splitting_tool=tool | {"is_solid": True}),
                       dict(splitting_tool=tool | {"sketch": sketch | {"ref": foreign}}),
                       dict(splitting_tool=tool | {"type": "BRepFace"}),
                       dict(split_bodies=dict(total=2, items=[body | {"ref": foreign}]))):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        missing = dict(inputs_at_feature_start=False, splitting_tool=None, split_bodies=dict(total=None, items=[]))
        self.assertTrue(valid_result("inspect_feature", result | missing, "a"))
        self.assertTrue(valid_result("inspect_feature", result | missing | dict(parametric=None, extend_splitting_tool=None), "a"))

    def test_combine_validates_recorded_operation_and_scoped_original_bodies(self):
        ref = dict(document_id="a", entity_token="target")
        target = dict(type="BRepBody", name="Plate", ref=ref)
        body = dict(index=1, type="BRepBody", name="Cutter", ref=ref | {"entity_token": "tool"})
        result = dict(type="CombineFeature", document_id="a", document_name="Design", name="Cut", component_name="Root",
                      parametric=True, health="rolled_back", message=None, operation="cut", keep_tools=False,
                      new_component=False, inputs_at_feature_start=True, target_body=target,
                      tool_bodies=dict(total=2, items=[body]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [ref, body["ref"]])
        other = ref | {"document_id": "b"}
        for change in (dict(operation="new_body"), dict(keep_tools=1), dict(parametric=False),
                       dict(inputs_at_feature_start=False), dict(target_body=target | {"ref": other}),
                       dict(tool_bodies=dict(total=2, items=[body | {"ref": other}])),
                       dict(tool_bodies=dict(total=2, items=[body | {"type": "BRepFace"}]))):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        missing = dict(inputs_at_feature_start=False, target_body=None, tool_bodies=dict(total=None, items=[]))
        self.assertTrue(valid_result("inspect_feature", result | missing, "a"))
        self.assertTrue(valid_result("inspect_feature", result | missing | dict(parametric=None, operation=None,
                         keep_tools=None, new_component=None), "a"))

    def test_loft_validates_nested_references_and_applicable_end_settings(self):
        ref = dict(document_id="a", entity_token="section")
        sketch = dict(type="Sketch", name="Sketch", ref=ref | {"entity_token": "sketch"})
        profile = dict(index=0, type="Profile", name=None, ref=ref, sketch=sketch)
        line = dict(index=0, type="SketchLine", name=None, ref=ref | {"entity_token": "line"}, sketch=sketch,
                    opposes_source=True)
        edge = dict(type="BRepEdge", name=None, ref=ref | {"entity_token": "rail"}, sketch=None)
        path = dict(kind="path", path=dict(total=1, items=[line], closed=False))
        first = dict(index=0, source=path, end_condition=dict(kind="direction", weight=None,
                     angle=dict(name="d3", unit="deg", expression="-6 deg", value=-6)), edge_alignment=None)
        last = dict(index=2, source=dict(kind="profiles", profiles=dict(total=2, items=[profile])),
                    end_condition=None, edge_alignment=None)
        rail = dict(index=0, kind="rail", source=dict(kind="entity", entity=edge), edge_condition="g1")
        result = dict(type="LoftFeature", document_id="a", document_name="Design", name="Transition", component_name="Root",
                      parametric=True, health="healthy", message=None, operation="new_body", is_solid=False,
                      is_closed=False, tangent_edges_merged=True, sections=dict(total=3, items=[first, last]),
                      guides=dict(total=1, items=[rail]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [line["ref"], sketch["ref"], ref, sketch["ref"], edge["ref"]])
        for change in (dict(is_closed=True), dict(is_closed=None), dict(parametric=False),
                       dict(sections=dict(total=3, items=[first | {"index": 1}, last])),
                       dict(sections=dict(total=3, items=[first | {"edge_alignment": "align_edges"}, last])),
                       dict(guides=dict(total=1, items=[rail | {"kind": "centerline"}])),
                       dict(guides=dict(total=1, items=[rail | {"source": path}])),
                       dict(guides=dict(total=1, items=[rail | {"source": dict(kind="entity", entity=edge | {
                           "ref": ref | {"document_id": "different"}})}]))):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        for path_keys in (("sections", "items", 0, "source", "path", "items", 0, "sketch"),
                          ("sections", "items", 1, "source", "profiles", "items", 0)):
            payload = deepcopy(result)
            row = payload
            for key in path_keys:
                row = row[key]
            row["ref"]["document_id"] = "different"
            self.assertFalse(valid_result("inspect_feature", payload, "a"), path_keys)
        tangent = first | dict(source=dict(kind="entity", entity=edge), edge_alignment="align_edges",
                               end_condition=dict(kind="tangent", angle=None, weight=None))
        self.assertTrue(valid_result("inspect_feature", result | dict(sections=dict(total=3, items=[tangent, last])), "a"))
        face = tangent | dict(source=dict(kind="entity", entity=edge | {"type": "BRepFace"}))
        self.assertTrue(valid_result("inspect_feature", result | dict(sections=dict(total=3, items=[face, last])), "a"))
        absent = dict(total=None, items=[])
        self.assertTrue(valid_result("inspect_feature", result | dict(parametric=False, operation=None, is_closed=None,
                         tangent_edges_merged=None, sections=absent, guides=absent), "a"))

    def test_sweep_validates_path_and_guide_refs_and_fraction_roles(self):
        ref = dict(document_id="a", entity_token="line")
        sketch = dict(type="Sketch", name="Route", ref=ref | {"entity_token": "sketch"})
        line = dict(index=0, type="SketchLine", name=None, ref=ref, sketch=sketch, opposes_source=True)
        edge = dict(index=0, type="BRepEdge", name=None, ref=ref | {"entity_token": "rail"},
                    sketch=None, opposes_source=False)
        path = dict(total=1, items=[line], closed=False)
        rail = dict(total=1, items=[edge], closed=False)
        travel = dict(name="d1", expression="travel", value=.8, unit="fraction")
        result = dict(type="SweepFeature", document_id="a", document_name="Design", name="Sweep",
                      component_name="Housing", parametric=True, health="rolled_back", message=None,
                      operation="new_body", is_solid=True, mode="guide_rail", profiles=dict(total=None, items=[]),
                      profile_path=None, solid_body=None, path=path, guide_rail=rail, guide_surfaces=None,
                      guide_extent="full_extents", guide_scaling="stretch", guide_chain=None, guide_direction_flipped=False,
                      orientation=None, aligned_axis=None, twist_axis=None, taper_angle=None, twist_angle=None,
                      distance_one=travel, distance_two=None, guide_distance=travel | {"value": 1})
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [ref, sketch["ref"], edge["ref"]])
        for change in (dict(distance_one=travel | {"value": 60}), dict(distance_one=travel | {"unit": "mm"}),
                       dict(distance_two=travel), dict(guide_extent="perpendicular_to_path"), dict(parametric=False),
                       dict(path=path | {"items": [line | {"sketch": sketch | {"ref": ref | {"document_id": "b"}}}]}),
                       dict(guide_rail=rail | {"items": [edge | {"ref": ref | {"document_id": "b"}}]})):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        self.assertTrue(valid_result("inspect_feature", result | {"path": None, "guide_rail": None}, "a"))
        guided_surface = dict(mode="guide_surface", guide_rail=None, guide_extent=None, guide_scaling=None,
                              guide_direction_flipped=None, guide_distance=None, distance_two=travel)
        self.assertTrue(valid_result("inspect_feature", result | guided_surface, "a"))
        self.assertFalse(valid_result("inspect_feature", result | guided_surface | {"guide_direction_flipped": True}, "a"))

    def test_mirror_validates_and_exposes_only_document_scoped_refs(self):
        plane = dict(type="ConstructionPlane", name="Center", ref=dict(document_id="a", entity_token="plane"))
        source = dict(index=0, type="Occurrence", name="Bracket:1", ref=dict(document_id="a", entity_token="source"))
        result = dict(type="MirrorFeature", document_id="a", document_name="Design", name="Mirror",
                      component_name="Frame", parametric=True, health="healthy", message=None,
                      plane=plane, combine_requested=None, inputs=dict(total=1, items=[source]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [plane["ref"], source["ref"]])
        foreign = source | {"ref": source["ref"] | {"document_id": "b"}}
        for change in (dict(plane=plane | {"type": "ConstructionAxis"}),
                       dict(plane=plane | {"ref": plane["ref"] | {"document_id": "b"}}),
                       dict(inputs=dict(total=1, items=[foreign])), dict(inputs=dict(total=None, items=[source])),
                       dict(parametric=False)):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        unavailable = dict(plane=None, inputs=dict(total=None, items=[]), combine_requested=None)
        self.assertTrue(valid_result("inspect_feature", result | unavailable | {"parametric": False}, "a"))
        self.assertTrue(valid_result("inspect_feature", result | unavailable | {
            "combine_requested": True, "health": "warning", "message": "Could not join, multiple bodies created."}, "a"))

    def test_revolve_validates_sections_axes_and_each_termination_reference(self):
        ref = dict(document_id="a", entity_token="axis")
        axis = dict(type="SketchLine", name=None, ref=ref)
        sketch = dict(type="Sketch", name="Section", ref=ref | {"entity_token": "section"})
        curve = dict(index=0, type="SketchArc", name=None, ref=ref | {"entity_token": "curve"}, sketch=sketch)
        target_one = dict(type="BRepFace", name=None, ref=ref | {"entity_token": "stop-face"})
        target_two = dict(type="ConstructionPlane", name="Stop", ref=ref | {"entity_token": "stop-plane"})
        extent = dict(kind="two_to_objects", target_one=target_one, target_two=target_two)
        path = dict(total=1, items=[curve])
        result = dict(type="RevolveFeature", document_id="a", document_name="Design", name="Collar",
                      component_name="Part", parametric=True, health="healthy", message=None, operation="new_body",
                      is_solid=False, axis=axis, projected_axis=True, profiles=dict(total=None, items=[]),
                      profile_path=path, extent=extent)
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)),
                         [ref, curve["ref"], sketch["ref"], target_one["ref"], target_two["ref"]])
        for change in (dict(axis=axis | {"type": "SketchCircle"}), dict(profiles=dict(total=0, items=[])),
                       dict(parametric=False), dict(profile_path=dict(total=1, items=[curve | {"type": "BRepEdge"}])),
                       dict(extent=extent | {"target_one": target_one | {"type": "Occurrence"}}),
                       dict(extent=dict(kind="to_object", target=target_one, match_shape=False)),
                       dict(extent=extent | {"target_two": target_two | {"ref": ref | {"document_id": "b"}}}),
                       dict(profile_path=dict(total=1, items=[curve | {"sketch": sketch | {"ref": ref | {"document_id": "b"}}}]))):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        direct = dict(parametric=False, projected_axis=None, axis=None, operation=None, extent=None, profile_path=None)
        self.assertTrue(valid_result("inspect_feature", result | direct, "a"))

    def test_pattern_settings_and_inputs_use_their_own_units_and_document_scope(self):
        axis_ref = dict(document_id="a", entity_token="z-axis")
        axis = dict(type="ConstructionAxis", name="Z axis", ref=axis_ref)
        body = dict(index=0, type="BRepBody", name="Seed", ref=axis_ref | {"entity_token": "seed"})
        qty = dict(name="d3", expression="repeatCount", value=5, unit="count")
        angle = dict(name="d4", expression="-120 deg", value=-120, unit="deg")
        length = dict(name="d4", expression="-30 mm", value=-30, unit="mm")
        common = dict(document_id="a", document_name="Design", name="Pattern", component_name="Plate",
                      parametric=True, health="rolled_back", message=None, input_kind="bodies",
                      inputs_at_feature_start=True, inputs=dict(total=1, items=[body]), position_count=5)
        circular = common | dict(type="CircularPatternFeature", quantity=qty, total_angle=angle, symmetric=True,
                                 axis=axis, suppressed_position_count=1)
        self.assertTrue(valid_result("inspect_feature", circular, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", circular)), [axis_ref, body["ref"]])
        for change in (dict(quantity=qty | {"value": 1.5}), dict(total_angle=length), dict(suppressed_position_count=6),
                       dict(position_count=None), dict(inputs_at_feature_start=False), dict(parametric=False),
                       dict(position_count=1001), dict(axis=axis | {"type": "Joint"}),
                       dict(axis=axis | {"type": "SketchPoint"}),
                       dict(inputs=dict(total=1, items=[body | {"type": "SketchPoint"}])),
                       dict(axis=axis | {"ref": axis_ref | {"document_id": "b"}})):
            self.assertFalse(valid_result("inspect_feature", circular | change, "a"), change)
        direction = dict(quantity=qty, distance=length, symmetric=False, entity=axis)
        rect = common | dict(type="RectangularPatternFeature", distance_mode="spacing", direction_one=direction,
                             direction_two=None, suppressed_position_count=1)
        self.assertTrue(valid_result("inspect_feature", rect, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", rect)), [axis_ref, body["ref"]])
        self.assertFalse(valid_result("inspect_feature", rect | {"suppressed_position_count": 6}, "a"))
        self.assertFalse(valid_result("inspect_feature", rect | {"direction_one": direction | {"distance": angle}}, "a"))

    def test_shell_validates_recorded_settings_history_and_scoped_geometry(self):
        ref = dict(document_id="a", entity_token="stock")
        body = dict(index=0, type="BRepBody", name="Closed stock", ref=ref)
        opening = dict(index=1, type="BRepFace", name=None, ref=ref | {"entity_token": "opening"})
        wall = dict(index=0, type="BRepFace", name=None, ref=ref | {"entity_token": "wall"})
        thickness = dict(name="d3", expression="wallThickness", value=2.5, unit="mm")
        start = dict(document_id="a", document_name="Design", type="ShellFeature", name="Housing shell",
                     component_name="Plate", parametric=True, health="rolled_back", message=None,
                     shell_type="sharp", is_tangent_chain=False, inside_thickness=thickness, outside_thickness=None,
                     inputs_at_feature_start=True, inputs=dict(total=2, items=[body, opening]),
                     generated_faces=dict(total=0, items=[]))
        self.assertTrue(valid_result("inspect_feature", start, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", start)), [body["ref"], opening["ref"]])
        end = start | dict(health="healthy", inputs_at_feature_start=False, inputs=dict(total=None, items=[]),
                           generated_faces=dict(total=1, items=[wall]))
        self.assertTrue(valid_result("inspect_feature", end, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", end)), [wall["ref"]])
        direct = end | dict(parametric=False, shell_type=None, is_tangent_chain=None, inside_thickness=None)
        self.assertTrue(valid_result("inspect_feature", direct, "a"))
        for change in (dict(parametric=False), dict(inputs_at_feature_start=False),
                       dict(inside_thickness=thickness | {"unit": "deg"}),
                       dict(outside_thickness=thickness | {"value": -1}),
                       dict(inputs=dict(total=1, items=[body | {"type": "BRepEdge"}])),
                       dict(inputs=dict(total=1, items=[body | {"ref": ref | {"document_id": "b"}}])),
                       dict(generated_faces=dict(total=1, items=[wall | {"ref": ref | {"document_id": "b"}}]))):
            self.assertFalse(valid_result("inspect_feature", start | change, "a"), change)

    def test_chamfer_requires_native_set_fields_and_document_scoped_refs(self):
        face = dict(index=0, type="BRepFace", name=None, ref=dict(document_id="a", entity_token="bevel"))
        edge = dict(index=0, role="edge", type="BRepEdge", name=None, ref=dict(document_id="a", entity_token="edge"))
        distance = dict(name="d3", expression="2 mm", value=2, unit="mm")
        angle = dict(name="d4", expression="35 deg", value=35, unit="deg")
        edge_set = dict(index=0, kind="distance_and_angle", distance=distance, angle=angle, is_flipped=True,
                        is_tangent_chain=False, inputs=dict(total=1, items=[edge]))
        result = dict(document_id="a", document_name="Design", type="ChamferFeature", name="Bevel",
                      component_name="Plate", parametric=True, health="rolled_back", message=None,
                      corner_type="miter", inputs_at_feature_start=True,
                      edge_sets=dict(total=1, items=[edge_set]), generated_faces=dict(total=1, items=[face]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [face["ref"], edge["ref"]])
        direct = result | dict(parametric=False, corner_type=None, inputs_at_feature_start=False,
                               edge_sets=dict(total=None, items=[]))
        self.assertTrue(valid_result("inspect_feature", direct, "a"))
        for change in (dict(parametric=False), dict(inputs_at_feature_start=False), dict(corner_type="unknown")):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)
        for bad in (edge_set | dict(angle=distance), edge_set | dict(distance=distance | dict(value=-1)),
                    edge_set | dict(kind="equal_distance"),
                    edge_set | dict(inputs=dict(total=1, items=[edge | {"ref": edge["ref"] | {"document_id": "b"}}]))):
            self.assertFalse(valid_result("inspect_feature", result | {"edge_sets": dict(total=1, items=[bad])}, "a"))

    def test_hole_feature_validates_termination_thread_and_position_semantics(self):
        target = dict(type="ConstructionPoint", name="Stop", ref=dict(document_id="a", entity_token="stop"))
        position = dict(type="SketchPointsHolePositionDefinition", sketch_point_count=2)
        extent = dict(kind="to_object", target=target, match_shape=False)
        thread = dict(standard="ISO Metric profile", designation="M6x1", thread_class="6H", right_handed=True,
                      tapered=False, modeled=False, full_length=True, length=None, offset=None)
        result = dict(document_id="a", document_name="Design", type="HoleFeature", name="Drill",
                      component_name="Plate", parametric=True, health="healthy", message=None,
                      hole_kind="simple", tap_kind="tapped", diameter_parameter=None, tip_angle=None,
                      counterbore=None, countersink=None, extent=extent, position_definition=position, thread=thread)
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        single = dict(type="SketchPointHolePositionDefinition", sketch_point_count=1)
        self.assertTrue(valid_result("inspect_feature", result | {"position_definition": single}, "a"))
        self.assertFalse(valid_result("inspect_feature", result | {
            "position_definition": single | {"sketch_point_count": 2}}, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [target["ref"]])
        for change in ({"parametric": False}, {"hole_kind": "counterbore"}, {"tap_kind": "simple"},
                       {"position_definition": position | {"type": "PointHolePositionDefinition"}},
                       {"extent": extent | {"target": target | {"ref": target["ref"] | {"document_id": "b"}}}},
                       {"extent": extent | {"target": target | {"type": "Occurrence"}}},
                       {"thread": thread | {"length": dict(name=None, expression=None, value=8, unit="mm")}}):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)

    def test_fillet_returns_only_evidenced_geometry_and_valid_native_station_units(self):
        face = dict(index=0, type="BRepFace", name=None, ref=dict(document_id="a", entity_token="face"))
        radius = dict(name="d3", expression="2 mm", value=2, unit="mm")
        fraction = dict(name="d4", expression="0.5", value=.5, unit="fraction")
        station = dict(index=0, position=fraction, radius=radius)
        edge_set = dict(index=0, kind="variable_radius", is_tangent_chain=False, continuity="g1",
                        start_radius=radius, end_radius=radius, stations=dict(total=1, items=[station]),
                        inputs=dict(total=None, items=[]))
        result = dict(document_id="a", document_name="Design", type="FilletFeature", name="Round", component_name="Plate",
                      parametric=True, health="healthy", message=None, fillet_kind="regular", rolling_ball_corner=True,
                      inputs_at_feature_start=False, edge_sets=dict(total=1, items=[edge_set]),
                      generated_faces=dict(total=1, items=[face]))
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [face["ref"]])
        for bad in (edge_set | {"inputs": dict(total=0, items=[])},
                    edge_set | {"stations": dict(total=1, items=[station | {"position": fraction | {"value": 1.1}}])}):
            self.assertFalse(valid_result("inspect_feature", result | {"edge_sets": dict(total=1, items=[bad])}, "a"))
        foreign = face | {"ref": face["ref"] | {"document_id": "b"}}
        self.assertFalse(valid_result("inspect_feature", result | {"generated_faces": dict(total=1, items=[foreign])}, "a"))

    def test_feature_scope_and_termination_definitions_are_checked(self):
        ref = {"document_id": "a", "entity_token": "extrude"}
        args = {"feature_ref": ref}
        self.assertEqual(validate_call("inspect_feature", args, {"a": "Design"}, {("a", "extrude")}, {}), "a")
        with self.assertRaises(ToolError):
            validate_call("inspect_feature", args, {"a": "Design"}, set(), {})
        target = dict(type="ConstructionPlane", name="Stop", ref=ref | {"entity_token": "stop"})
        termination = dict(kind="to_object", offset=dict(name="d4", expression="2 mm", value=2, unit="mm"), target=target,
                           is_chained=False, body_solution=None)
        result = dict(document_id="a", document_name="Design", type="ExtrudeFeature", name="Extrude",
                      component_name="Plate", operation="new_body", is_solid=True, parametric=True, health="healthy",
                      message=None, profiles=dict(total=1, items=[]), start={"kind": "profile_plane"},
                      extent_mode="one_sided", extent_one=termination, extent_two=None, taper_one=None, taper_two=None)
        self.assertTrue(valid_result("inspect_feature", result, "a"))
        self.assertEqual(list(returned_refs("inspect_feature", result)), [target["ref"]])
        for change in ({"document_id": "b"}, {"parametric": False}, {"extent_two": termination}, {"extent_mode": "symmetric"},
                       {"extent_one": termination | {"target": target | {"ref": ref | {"document_id": "b"}}}},
                       {"extent_one": termination | {"body_solution": "far"}},
                       {"profiles": {"total": 1, "items": [dict(index=0, type="Occurrence", name=None, ref=ref, sketch=None)]}},
                       {"extent_one": termination | {"distance": termination["offset"]}}):
            self.assertFalse(valid_result("inspect_feature", result | change, "a"), change)

    def test_sketch_page_rejects_inconsistent_health_and_unusable_continuation(self):
        args = {"target_document_id": "a", "filter": "underconstrained", "offset": 0}
        counts = dict(fully_constrained=0, underconstrained=1, empty=0, deferred=0, inactive=0, unverified=0)
        row = dict(name="Profile", component_name="Housing", constraint_status="underconstrained",
                   health="no_timeline", message=None, metadata_truncated=False)
        page = dict(document_name="Housing", filter=args["filter"], counts=counts, total=1,
                    timeline_status="no_timeline", unreadable_components=0, unreadable_sketches=0,
                    entries=[row], next_offset=None)
        self.assertTrue(valid_result("list_sketches", page, "a", args))
        for document_id, expected in (("a", True), ("b", False)):
            referenced = page | {"entries": [row | {"ref": {"document_id": document_id, "entity_token": "profile"}}]}
            self.assertIs(valid_result("list_sketches", referenced, "a", args), expected)
        self.assertFalse(valid_result("list_sketches", page | {"timeline_status": "rolled_back"}, "a", args))
        self.assertFalse(valid_result("list_sketches", page | {"entries": [row | {"health": "healthy"}]}, "a", args))
        huge_total = 2**53 + 1
        oversized = page | {"total": huge_total, "counts": counts | {"underconstrained": huge_total},
                            "next_offset": 2**53}
        self.assertFalse(valid_result("list_sketches", oversized, "a", args | {"offset": 2**53 - 1}))

    def test_sketch_entities_require_a_current_ref_and_consistent_evidence(self):
        tool = "list_sketch_entities"
        ref = {"document_id": "a", "entity_token": "layout"}
        args = {"sketch_ref": ref, "filter": "underconstrained", "offset": 0}
        self.assertEqual(validate_call(tool, args, {"a": "Housing"}, {("a", "layout")}, {}), "a")
        for changed in (args | {"filter": None}, args | {"offset": True}, args | {"include_relationships": 1},
                        args | {"sketch_ref": ref | {"document_id": "b"}}):
            with self.assertRaises(ToolError):
                validate_call(tool, changed, {"a": "Housing"}, {("a", "layout")}, {})

        sketch = dict(name="Layout", component_name="Housing", constraint_status="underconstrained",
                      health="healthy", message=None, metadata_truncated=False)
        row = dict(index=1, kind="point", type="SketchPoint", constraint_status="underconstrained",
                   fixed=False, linked=False, reference=False, position_mm=[10, 20, 0])
        page = dict(document_id="a", document_name="Housing", coordinate_frame="sketch_local", sketch=sketch,
                    compute_deferred=False, filter="underconstrained", text_count=0, total=2,
                    counts=dict(fully_constrained=1, underconstrained=1, unverified=0), entries=[row],
                    unavailable_collections=[], unreadable_entities=0, next_offset=None)
        self.assertTrue(valid_result(tool, page, "a", args))
        for change in ({"document_id": "b"}, {"compute_deferred": True}, {"unavailable_collections": ["point"]},
                       {"entries": [row | {"position_mm": [0, 1]}]}, {"entries": [row], "next_offset": 1}):
            self.assertFalse(valid_result(tool, page | change, "a", args), change)
        detail_args = args | {"include_relationships": True}
        attachments = {"constraints": {"total": 1, "items": ["CoincidentConstraint"]},
                       "dimensions": {"total": 0, "items": []}, "shared": True}
        detail = page | {"entries": [row | {"relationships": attachments}]}
        self.assertTrue(valid_result(tool, detail, "a", detail_args))
        self.assertFalse(valid_result(tool, detail, "a", args))
        self.assertFalse(valid_result(tool, page | {"entries": [row | {"relationships": None}]}, "a", args))
        self.assertFalse(valid_result(tool, page, "a", detail_args))
        invalid = attachments | {"constraints": {"total": 0, "items": ["CoincidentConstraint"]}}
        self.assertFalse(valid_result(tool, page | {"entries": [row | {"relationships": invalid}]}, "a", detail_args))

    def test_open_saved_design_requires_current_discovery_and_matching_result_identity(self):
        tool = "open_saved_design"
        arguments = {"file_id": "file"}
        for files in (None, {"file": "Inspected configuration source"}):
            with self.assertRaises(ToolError):
                validate_call(tool, arguments, {}, set(), {}, files=files)
        self.assertEqual(validate_call(tool, arguments, {}, set(), {}, catalogue_files={"file"}), "file")
        result = {"status": "opened", "file_id": "file", "document_id": "tab", "document_name": "Pulley",
                  "version": 2, "is_modified": False}
        self.assertTrue(valid_result(tool, result, args=arguments))
        for change in ({"file_id": "other"}, {"document_id": " "}, {"status": "pending"}, {"version": True}):
            self.assertFalse(valid_result(tool, result | change, args=arguments))

    def test_component_link_page_preserves_independent_status_and_continuation(self):
        tool = "list_component_links"
        args = {"target_document_id": "a", "filter": "attention", "offset": 0}
        row = {"occurrence_path": "Wide:1", "source_name": "Link", "configuration": "Wide", "linked_version": 1,
               "latest_version": 2, "source_status": "newer", "fusion_out_of_date": False, "metadata_omitted": False}
        result = {"document_name": "Assembly", "filter": "attention", "total_links": 3, "matching": 2,
                  "unreadable_occurrences": 1, "fusion_online": True, "entries": [row], "next_offset": 1}
        self.assertEqual(validate_call(tool, args | {"filter": None}, {"a": "Assembly"}, set(), {}), "a")
        for change in ({"offset": True}, {"offset": 2**53}, {"target_document_id": "b"}, {"filter": "issues"}):
            with self.subTest(change=change), self.assertRaises(ToolError):
                validate_call(tool, args | change, {"a": "Assembly"}, set(), {})
        self.assertTrue(valid_result(tool, result, "a", args))
        self.assertTrue(valid_result(tool, result | {"next_offset": 2}, "a", args))
        for change in ({"filter": "all"}, {"next_offset": 0}, {"total_links": 1}, {"entries": []}, {"fusion_online": False},
                       {"entries": [row | {"linked_version": 2}]}, {"entries": [row | {"metadata_omitted": True}]}):
            self.assertFalse(valid_result(tool, result | change, "a", args), change)
        self.assertTrue(valid_result(tool, result | {"entries": [row | {"source_status": "unverified",
                                                                         "fusion_out_of_date": None}]}, "a", args))
        self.assertFalse(valid_result(tool, result | {"fusion_online": False, "matching": 0,
                                                      "entries": [], "next_offset": None}, "a", args))
        self.assertTrue(valid_result(tool, result | {"fusion_online": False, "matching": 3, "entries": [
            row | {"source_status": "unverified", "latest_version": None}]}, "a", args))

    def test_constraint_health_requires_evidence_for_unreadable_counts(self):
        issue = {"source": "constraint", "index": 0, "reason": "health_unavailable"}
        report = {"complete": False, "checked_constraints": 0, "inactive_constraints": 0,
                  "unreadable_constraints": 1, "findings": [], "total_findings": 0, "omitted_findings": 0,
                  "issues": [issue], "total_issues": 1, "omitted_issues": 0}
        args = {"target_document_id": "a", "checks": ["constraint_health"]}

        def accepts(**changes):
            result = {"document_name": "Assembly", "checks": {"constraint_health": report | changes}}
            return valid_result("check_assembly", result, "a", args)

        self.assertTrue(accepts())
        self.assertFalse(accepts(unreadable_constraints=0))
        self.assertFalse(accepts(unreadable_constraints=99))
        self.assertFalse(accepts(issues=[{"source": "constraint", "index": None, "reason": "inventory_unavailable"}]))
        self.assertTrue(accepts(issues=[], omitted_issues=1))
        self.assertTrue(accepts(issues=[issue, issue | {"reason": "suppression_unavailable"}], total_issues=2))

    def test_bounding_box_page_binds_explicit_rows_to_requested_order(self):
        refs = [{"document_id": "a", "entity_token": token} for token in ("first", "second")]
        args = {"target_document_id": "a", "refs": refs, "offset": 0}
        self.assertEqual(validate_call("get_bounding_boxes", args, {"a": "Assembly"},
                                       {("a", "first"), ("a", "second")}, {}), "a")
        for bad in (args | {"offset": True}, args | {"refs": []}, args | {"refs": [refs[0] | {"document_id": "b"}]}):
            with self.assertRaises(ToolError):
                validate_call("get_bounding_boxes", bad, {"a": "Assembly"}, {("a", "first"), ("a", "second")}, {})
        rows = [{"kind": "body", "label": token, "assembly_path": None,
                 "ref": {"document_id": "a", "entity_token": "reissued-" + token},
                 "bounds": {"min": [0, 0, 0], "max": [2, 3, 4]}, "error": None,
                 "requested_token_hash": hashlib.sha256(token.encode()).hexdigest()}
                for token in ("first", "second")]
        result = {"document_id": "a", "document_name": "Assembly", "coordinate_frame": "design_root",
                  "unit": "mm", "scope": "targets", "items": rows, "next_offset": None}
        self.assertTrue(valid_result("get_bounding_boxes", result, "a", args))
        self.assertFalse(valid_result("get_bounding_boxes", result | {"items": rows[::-1]}, "a", args))
        self.assertFalse(valid_result("get_bounding_boxes", result | {"items": rows[:1]}, "a", args))
        self.assertTrue(valid_result("get_bounding_boxes", result | {"items": rows[:1], "next_offset": 1}, "a", args))

    def test_face_list_requires_current_ref_and_validates_scope_and_pagination(self):
        body = {"document_id": "a", "entity_token": "body"}
        face = {"document_id": "a", "entity_token": "face"}
        args = {"body_ref": body, "offset": 0}
        self.assertEqual(validate_call("list_body_faces", args, {"a": "Design"}, {("a", "body")}, {}), "a")
        for bad in (args | {"offset": True}, args | {"offset": 2**53},
                    args | {"body_ref": body | {"document_id": "b"}}):
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                validate_call("list_body_faces", bad, {"a": "Design"}, {("a", "body")}, {})
        item = {"ref": face, "surface_type": "Cylinder", "area_mm2": 22, "centroid_mm": [3, 4, 5]}
        result = {"items": [item], "document_id": "a", "coordinate_frame": "design_root",
                  "total": 2, "next_offset": 1}
        self.assertTrue(valid_result("list_body_faces", result, "a", args))
        self.assertEqual(list(returned_refs("list_body_faces", result)), [face])
        for invalid in (result | {"next_offset": None}, result | {"next_offset": 2},
                        result | {"items": [], "next_offset": None},
                        result | {"items": [item | {"ref": face | {"document_id": "b"}}]},
                        result | {"items": [item | {"area_mm2": -1}]},
                        result | {"items": [item | {"centroid_mm": [1, 2]}]}):
            self.assertFalse(valid_result("list_body_faces", invalid, "a", args))
        self.assertTrue(valid_result("list_body_faces", result | {"items": [], "next_offset": None},
                                     "a", args | {"offset": 3}))

    def test_hole_page_validates_geometry_and_reference_scope(self):
        body = {"document_id": "a", "entity_token": "body"}
        wall = {"document_id": "a", "entity_token": "wall"}
        args = {"body_ref": body, "offset": 0}
        tool = "list_body_holes"
        self.assertEqual(validate_call(tool, args, {"a": "Design"}, {("a", "body")}, {}), "a")
        with self.assertRaises(ToolError):
            validate_call(tool, args, {"a": "Design"}, set(), {})
        item = {"type": "through", "opening_centers_mm": [[3, 4, 5], [3, 4, 20]], "axis": [0, 0, 1],
                "diameter_mm": 14, "depth_mm": 15, "ref": wall}
        page = {"document_id": "a", "coordinate_frame": "design_root", "total": 1, "items": [item],
                "unclassified_walls": 2, "unreadable_faces": 0, "next_offset": None}
        self.assertTrue(valid_result(tool, page, "a", args))
        self.assertEqual(list(returned_refs(tool, page)), [wall])
        for change in ({"axis": [0, 0, 0]}, {"axis": [1, 0, 0]}, {"depth_mm": 14}, {"diameter_mm": 0},
                       {"ref": wall | {"document_id": "b"}}, {"type": "blind"}, {"opening_centers_mm": [[3, 4, 5]]}):
            self.assertFalse(valid_result(tool, page | {"items": [item | change]}, "a", args), change)
        self.assertFalse(valid_result(tool, page | {"unclassified_walls": -1}, "a", args))
        self.assertFalse(valid_result(tool, page | {"unreadable_faces": True}, "a", args))
        self.assertTrue(valid_result(tool, page | {"items": [item | {"type": "blind", "ref": None,
                                                                     "opening_centers_mm": [[3, 4, 5]]}]}, "a", args))

    def test_edge_list_validates_circular_measurements_and_only_accepts_current_scope(self):
        tool = "list_body_edges"
        body = {"document_id": "a", "entity_token": "body"}
        edge = {"document_id": "a", "entity_token": "rim"}
        args = {"body_ref": body, "offset": 1}
        self.assertEqual(validate_call(tool, args, {"a": "Assembly"}, {("a", "body")}, {}), "a")
        with self.assertRaises(ToolError):
            validate_call(tool, args | {"body_ref": {"file_id": "a", "entity_token": "body"}}, {}, set(), {})
        row = {"ref": edge, "curve_type": "Circle3D", "length_mm": 6.28, "start_mm": [0, 1, 2],
               "end_mm": [0, 1, 2], "center_mm": [0, 0, 2], "radius_mm": 1}
        result = {"document_id": "a", "coordinate_frame": "design_root", "total": 2,
                  "items": [row], "next_offset": None}
        self.assertTrue(valid_result(tool, result, "a", args))
        self.assertEqual(list(returned_refs(tool, result)), [edge])
        for invalid in ({"curve_type": "Line3D"}, {"radius_mm": -1}, {"length_mm": -1},
                        {"start_mm": [1, 2]}, {"ref": edge | {"document_id": "b"}}):
            self.assertFalse(valid_result(tool, result | {"items": [row | invalid]}, "a", args))
        self.assertFalse(valid_result(tool, result | {"next_offset": 2}, "a", args))

    def test_vertex_list_validates_document_scope_and_finite_xyz(self):
        tool = "list_body_vertices"
        body = {"document_id": "a", "entity_token": "body"}
        vertex = {"document_id": "a", "entity_token": "vertex"}
        args = {"body_ref": body, "offset": 0}
        self.assertEqual(validate_call(tool, args, {"a": "Assembly"}, {("a", "body")}, {}), "a")
        with self.assertRaises(ToolError):
            validate_call(tool, args, {"a": "Assembly"}, set(), {})
        row = {"ref": vertex, "position_mm": [0, 1, 2]}
        page = {"document_id": "a", "coordinate_frame": "design_root", "total": 2,
                "items": [row], "next_offset": 1}
        self.assertTrue(valid_result(tool, page, "a", args))
        self.assertEqual(list(returned_refs(tool, page)), [vertex])
        for bad in ({"position_mm": [False, 1, 2]}, {"position_mm": [0, 1]}, {"position_mm": [0, 1, float("inf")]},
                    {"ref": vertex | {"document_id": "b"}}):
            self.assertFalse(valid_result(tool, page | {"items": [row | bad]}, "a", args))
        self.assertFalse(valid_result(tool, page | {"next_offset": None}, "a", args))

    def test_assembly_checks_and_targeted_interference_validate_arguments(self):
        own = {"document_id": "a", "entity_token": "body"}
        foreign = {"document_id": "b", "entity_token": "body"}

        def validate(name, args):
            return validate_call(name, args, {"a": "Assembly", "b": "Other"}, {("a", "body"), ("b", "body")}, {})

        for checks in (None, ["interference"], ["suppressed_joints", "joint_health"]):
            self.assertEqual(validate("check_assembly", {"target_document_id": "a", "checks": checks}), "a")
        for checks in ([], "interference", ["floating"], [None], [{"check": "joint_health"}]):
            with self.subTest(checks=checks), self.assertRaises(ToolError):
                validate("check_assembly", {"target_document_id": "a", "checks": checks})
        for name in ("check_interference", "check_duplicate_placements"):
            with self.assertRaises(ToolError):
                validate(name, {"target_document_id": "a"})
        self.assertEqual(validate("check_target_interference", {"target_document_id": "a", "targets": [own]}), "a")
        for targets in ([], None, [foreign], [own | {"entity_token": "invented"}]):
            with self.subTest(targets=targets), self.assertRaises(ToolError):
                validate("check_target_interference", {"target_document_id": "a", "targets": targets})

    def test_assembly_results_validate_exact_requested_checks_counts_diagnostics_and_scopes(self):
        ref = {"document_id": "a", "entity_token": "peg"}
        row = {"source": "standard", "index": 0, "name": "Hinge", "assembly_path": None, "ref": None,
               "severity": "warning", "fusion_health": "warning", "diagnostic": "Fusion warning", "diagnostic_truncated": False,
               "endpoints": [{"state": "root", "path": None, "ref": None},
                             {"state": "occurrence", "path": "Peg:1", "ref": ref}]}
        report = {"checked_joints": 2, "complete": False, "findings": [row], "omitted_findings": 1,
                  "total_findings": 2, "issues": [], "omitted_issues": 1, "total_issues": 1}
        result = {"document_name": "Assembly", "checks": {"joint_health": report}}
        args = {"target_document_id": "a", "checks": ["joint_health"]}
        self.assertTrue(valid_result("check_assembly", result, "a", args))
        self.assertIn(ref, list(returned_refs("check_assembly", result)))
        self.assertFalse(valid_result("check_assembly", result, "b", args))
        self.assertFalse(valid_result("check_assembly", result, "a", args | {"checks": None}))
        self.assertFalse(valid_result("check_assembly", result, "a", args | {"checks": ["suppressed_joints"]}))
        for change in ({"complete": True}, {"total_findings": 1}, {"omitted_issues": 0},
                       {"findings": [row | {"severity": "error"}]}, {"findings": [row | {"endpoints": []}]}):
            with self.subTest(change=change):
                result["checks"]["joint_health"] = report | change
                self.assertFalse(valid_result("check_assembly", result, "a", args))
        foreign = deepcopy(report)
        foreign["findings"][0]["endpoints"][1]["ref"]["document_id"] = "b"
        result["checks"]["joint_health"] = foreign
        self.assertFalse(valid_result("check_assembly", result, "a", args))

    def test_targeted_interference_result_matches_scope_and_volume(self):
        tool = "check_target_interference"
        ref = {"document_id": "a", "entity_token": "peg"}
        args = {"target_document_id": "a", "targets": [ref]}
        pair = {"first": {"body": "Peg", "path": "Peg:1", "ref": ref},
                "second": {"body": "Base", "path": None, "ref": None}, "volume_mm3": 7.0}
        result = {"document_name": "Assembly", "scope": "target_vs_visible", "body_count": 2, "complete": True,
                  "issues": [], "omitted_issues": 0, "pairs": [pair], "omitted_pairs": 0}
        self.assertTrue(valid_result(tool, result, "a", args))
        self.assertIn(ref, list(returned_refs(tool, result)))
        self.assertFalse(valid_result(tool, result, "b", args))
        for scope in ("all_visible", "between_targets"):
            self.assertFalse(valid_result(tool, result | {"scope": scope}, "a", args))
        for volume in (-1, 0, float("inf")):
            self.assertFalse(valid_result(tool, result | {"pairs": [pair | {"volume_mm3": volume}]}, "a", args))

    def test_physical_properties_accepts_only_open_design_and_current_turn_occurrence_targets(self):
        ref = {"document_id": "a", "entity_token": "nested"}

        def validate(arguments):
            return validate_call("get_physical_properties", arguments, {"a": "Assembly", "b": "Other"},
                                 {("a", "nested")}, {}, files={"saved": "Saved"})

        self.assertEqual(validate({"target": {"document_id": "a"}}), "a")
        self.assertEqual(validate({"target": ref}), "a")
        for bad in ([], {}, {"file_id": "saved"}, {"document_id": "closed"}, ref | {"document_id": "b"},
                    ref | {"entity_token": "invented"}, ref | {"entity_token": None}, ref | {"extra": True}):
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                validate({"target": bad})

    def test_physical_properties_requires_target_scope_finite_measurements_and_explicit_units(self):
        tool = "get_physical_properties"
        document = {"target": {"document_id": "a"}}
        occurrence = {"target": {"document_id": "a", "entity_token": "nested"}}
        result = {"document_name": "Assembly", "occurrence_path": None, "mass": 0.25, "volume": 1000,
                  "center_of_mass": [4, -2, 0], "coordinate_frame": "design_root",
                  "units": {"mass": "kg", "volume": "mm3", "center_of_mass": "mm"}}
        placed = result | {"occurrence_path": "Parent:2+Part:1"}
        self.assertTrue(valid_result(tool, result, args=document))
        self.assertTrue(valid_result(tool, placed, args=occurrence))
        self.assertTrue(valid_result(tool, result | {"mass": 0, "center_of_mass": None}, args=document))
        self.assertFalse(valid_result(tool, result, args=occurrence))
        self.assertFalse(valid_result(tool, placed, args=document))
        for change in ({"mass": True}, {"mass": 0}, {"mass": -1}, {"volume": float("inf")},
                       {"center_of_mass": [4, -2]}, {"center_of_mass": None},
                       {"center_of_mass": [0, 0, "1"]}, {"units": result["units"] | {"volume": "cm3"}},
                       {"coordinate_frame": "component_definition"}):
            with self.subTest(change=change):
                self.assertFalse(valid_result(tool, result | change, args=document))

    def test_configuration_page_validates_saved_lineage_version_and_progress(self):
        tool = "list_design_configurations"
        args = {"file_id": "pulley", "offset": 0}
        self.assertEqual(validate_call(tool, args, {}, set(), {}, files={"pulley": "Pulley"}), "pulley")
        for bad in (args | {"file_id": "unknown"}, args | {"offset": True}, args | {"offset": 2**53},
                    args | {"version_id": "v3"}):
            with self.assertRaises(ToolError):
                validate_call(tool, bad, {}, set(), {}, files={"pulley": "Pulley"})
        row = {"name": "40 mm", "row_id": "row"}
        page = {"file_id": "pulley", "version": 3, "version_id": "v3", "name": "Pulley",
                "configured": True, "total": 2, "configurations": [row], "next_offset": 1}
        self.assertTrue(valid_result(tool, page, args=args))
        for change in ({"file_id": "other"}, {"configured": False}, {"configurations": []},
                       {"next_offset": None}, {"configurations": [row, row], "next_offset": None},
                       {"configurations": [row | {"row_id": " "}]}):
            self.assertFalse(valid_result(tool, page | change, args=args), change)
        continued = page | {"next_offset": None}
        self.assertTrue(valid_result(tool, continued, args=args | {"offset": 1, "expected_version_id": "v3"}))
        self.assertFalse(valid_result(tool, continued, args=args | {"offset": 1, "expected_version_id": "v2"}))
        empty = page | {"total": 0, "configurations": [], "next_offset": None}
        self.assertFalse(valid_result(tool, empty, args=args))
        self.assertTrue(valid_result(tool, empty | {"configured": False}, args=args))
        pin = args | {"offset": 1, "expected_version_id": "v3", "expected_version": 3, "expected_total": 2}
        self.assertFalse(valid_result(tool, empty | {"configured": False}, args=pin))
        self.assertFalse(valid_result(tool, continued | {"version": 4}, args=pin))
        self.assertFalse(valid_result(tool, continued | {"total": 3, "next_offset": 2}, args=pin))

    def test_configuration_switch_requires_exact_issued_placement_and_row(self):
        name = "switch_component_configuration"
        configuration = {"file_id": "source", "version_id": "v1", "row_id": "wide"}
        occurrence = {"document_id": "assembly", "entity_token": "placement"}
        args = {"occurrence_ref": occurrence, "configuration_ref": configuration}
        rows = {"source": ("v1", {"wide"})}

        def validates(call, tokens={("assembly", "placement")}):
            return validate_call(name, call, {"assembly": "Assembly"}, tokens, {}, configuration_rows=rows)

        self.assertEqual(validates(args), "assembly")
        for field, value in (("file_id", "another-file"), ("version_id", "v2"), ("row_id", "tiny")):
            with self.assertRaises(ToolError):
                validates(args | {"configuration_ref": configuration | {field: value}})
        with self.assertRaises(ToolError):
            validates(args, set())
        result = {"status": "switched", "occurrence_path": "Block:1", "previous_configuration": "Small",
                  "configuration": "Wide", "siblings_verified": 2, **configuration}
        self.assertTrue(valid_result(name, result, args=args))
        self.assertFalse(valid_result(name, result | {"row_id": "other"}, args=args))
        self.assertFalse(valid_result(name, result | {"status": "already_configured"}, args=args))

    def test_saved_scopes_require_discovered_file_and_exact_issued_reference(self):
        files = {"lineage": "Rotor"}
        document_refs = {("lineage", "doc-token")}
        file_refs = {("lineage", "file-token")}

        def validate(name, args):
            return validate_call(name, args, {"lineage": "Open Rotor"}, document_refs, {},
                                 versions={"version"}, files=files, file_refs=file_refs)

        self.assertEqual(validate("get_design_summary", {"target_document_id": "lineage"}), "lineage")
        self.assertEqual(validate("get_design_summary", {"file_id": "lineage", "target_document_id": None}), "lineage")
        for args in ({}, {"file_id": "version"}, {"file_id": "lineage", "target_document_id": "lineage"}):
            with self.assertRaises(ToolError):
                validate("get_design_summary", args)
        ref = {"file_id": "lineage", "entity_token": "file-token"}
        self.assertEqual(validate("inspect_entity", {"ref": ref}), "lineage")
        for bad in (ref | {"file_id": "foreign"}, ref | {"entity_token": "doc-token"},
                    ref | {"document_id": "lineage"}, {"document_id": "lineage", "entity_token": "file-token"}):
            with self.assertRaises(ToolError):
                validate("inspect_entity", {"ref": bad})
        with self.assertRaises(ToolError):
            validate("measure_distance", {"first": ref, "second": ref})

    def test_parameter_input_names_allow_legacy_rows_and_reject_invalid_types(self):
        row = {"name": "width", "expression": "2 * thickness", "value": 12, "unit": "mm", "owning_feature": None}
        for extra, valid in [({}, True), ({"depends_on": ["thickness"]}, True), ({"depends_on": None}, True),
                             ({"depends_on": "thickness"}, False), ({"depends_on": [1]}, False)]:
            with self.subTest(extra=extra):
                page = {"document_name": "Plate", "parameters": [row | extra], "next_offset": None}
                self.assertEqual(valid_result("list_parameters", page), valid)

    def test_reject_malformed_tool_results(self):
        doc = {"document_id": "a", "name": "Design"}
        empty = {"documents": [], "active_document_id": None}
        for value in (None, {}, {"name": "Design"}, {"documents": []},
                      {**empty, "extra": 1}, {**empty, "active_document_id": "closed"},
                      {**empty, "documents": {}}, {**empty, "documents": [doc, doc]}):
            with self.subTest(value=value):
                self.assertFalse(valid_result("list_open_documents", value))
        for item in ({"id": "a", "name": "wrong wire shape"}, {**doc, "name": None}, {**doc, "name": 2},
                     {**doc, "extra": 1}, {**doc, "document_id": ""}, {**doc, "document_id": 123},
                     {**doc, "is_modified": 1}, {**doc, "is_saved": "true"}, {}):
            with self.subTest(item=item):
                self.assertFalse(valid_result("list_open_documents", {**empty, "documents": [item]}))
        self.assertFalse(valid_result("get_active_document_name", empty))

    def test_summary_rejects_oversize_wrong_targets_and_inconsistent_counts(self):
        target = "a"
        p = {"path": "Bolt:1", "ref": {"document_id": target, "entity_token": "token"}}
        g = {"parent_path": None, "component_name": "Bolt", "count": 1, "placements": [p]}
        summary = {"name": "Box", "length_unit": "mm", "groups": [g], "bodies": [],
                   "omitted_groups": 0, "omitted_placements": 0, "omitted_bodies": 0}
        self.assertTrue(valid_result("get_design_summary", summary, target))
        self.assertFalse(valid_result("get_design_summary", summary, "other"))
        for change in ({"name": "齒" * 12000}, {"omitted_placements": 1}, {"omitted_groups": 1},
                       {"omitted_bodies": -1}, {"groups": [{**g, "count": 0}]}, {"extra": True}):
            with self.subTest(fields=list(change)):
                self.assertFalse(valid_result("get_design_summary", summary | change, target))

    def test_duplicate_placements_validate_coverage_counts_and_scoped_distinct_refs(self):
        positions = [{"path": f"齒:{i}", "ref": {"document_id": "a", "entity_token": f"token-{i}"}} for i in (1, 2)]
        group = {"component_name": "Gear", "configuration": None, "count": 3, "placements": positions}
        result = {"document_name": "Box", "checked_occurrences": 5, "complete": True, "groups": [group],
                  "omitted_groups": 1, "omitted_placements": 3, "issues": [], "omitted_issues": 0}
        self.assertTrue(valid_result("check_duplicate_placements", result, "a"))
        self.assertFalse(valid_result("check_duplicate_placements", result, "other"))
        saved_position = positions[1] | {"ref": {"file_id": "a", "entity_token": "token-2"}}
        variants = ({"complete": False}, {"omitted_issues": 1}, {"omitted_groups": 2}, {"omitted_placements": 4},
                    {"groups": [group | {"placements": positions[:1]}]}, {"groups": [group] * 2},
                    {"groups": [group | {"placements": [positions[0]] * 2}]},
                    {"groups": [group | {"placements": [positions[0], saved_position]}]},
                    {"groups": [group | {"placements": [positions[0], positions[1] | {"ref": None}]}]},
                    {"document_name": "齒" * 12000})
        for change in variants:
            with self.subTest(change=list(change)):
                self.assertFalse(valid_result("check_duplicate_placements", result | change, "a"))
        incomplete = result | {"complete": False, "issues": [{"path": positions[1]["path"], "reason": "reference_unavailable"}],
                               "groups": [group | {"placements": [positions[0], positions[1] | {"ref": None}]}]}
        self.assertTrue(valid_result("check_duplicate_placements", incomplete, "a"))

    def test_selection_validates_counts_document_and_nested_refs(self):
        item = {"type": "Face", "label": None, "ref": {"document_id": "a", "entity_token": "token"}}
        valid = {"document_id": "a", "document_name": "Gear", "items": [item], "omitted": 2, "total": 3}
        self.assertTrue(valid_result("get_selection", valid))
        empty = {"document_id": None, "document_name": None, "items": [], "omitted": 0, "total": 0}
        self.assertTrue(valid_result("get_selection", empty))
        for change in ({"total": True}, {"total": 1}, {"omitted": -1}, {"document_id": "other"},
                       {"document_id": None}, {"document_name": None}, {"document_name": "齒" * 11000},
                       {"items": [{**item, "ref": {"document_id": "a", "entity_token": ""}}]},
                       {"items": [{**item, "type": ""}]}, {"extra": "field"}):
            with self.subTest(change=list(change)):
                self.assertFalse(valid_result("get_selection", valid | change))
        self.assertFalse(valid_result("get_selection", empty | {"total": 1, "omitted": 1}))

    def test_inspection_rejects_foreign_references_invalid_counts_and_nonfinite_properties(self):
        item = {"label": "Body", "ref": {"document_id": "a", "entity_token": "opaque"}}
        group = {"items": [item], "total": 3, "omitted": 2}
        result = {"document_name": "Rotor", "type": "BRepFace", "label": None, "assembly_path": None,
                  "coordinate_frame": "design_root", "properties": {"area": {"value": 12, "unit": "mm²"}},
                  "relationships": {"edges": group}, "owning_body": item, "unavailable": []}
        self.assertTrue(valid_result("inspect_entity", result, "a"))
        saved = {"label": "Body", "ref": {"file_id": "a", "entity_token": "opaque"}}
        self.assertTrue(valid_result("inspect_entity", result | {"owning_body": saved, "relationships": {}}, file_id="a"))
        self.assertFalse(valid_result("inspect_entity", result | {"owning_body": saved}, file_id="a"))
        self.assertFalse(valid_result("inspect_entity", result | {"owning_body": saved}, "a"))
        foreign = {"label": None, "ref": {"document_id": "b", "entity_token": "unrelated"}}
        for change in ({"owning_body": foreign}, {"relationships": {"edges": group | {"items": [foreign]}}},
                       {"relationships": {"edges": group | {"total": 10}}},
                       {"properties": {"radius": {"value": float("nan"), "unit": "mm"}}},
                       {"label": "齒" * 12000}):
            self.assertFalse(valid_result("inspect_entity", result | change, "a"))

    def test_motion_evidence_must_match_the_requested_range(self):
        pos = {"position": 0, "complete": True, "pairs": [], "omitted_pairs": 0, "issues": [], "omitted_issues": 0}
        args = {"unit": "mm", "start": 10, "end": 0, "step": 6}
        result = {"unit": "mm", "baseline": pos, "samples": [pos | {"position": v} for v in (10, 4, 0)],
                  "requested_count": 3, "restored": True, "error": None, "failed_position": None}
        self.assertTrue(valid_result("check_motion", result, args=args))
        for change in ({"unit": "deg"}, {"samples": [pos] * 3}, {"requested_count": 2}):
            self.assertFalse(valid_result("check_motion", result | change, args=args))

    def test_motion_arguments_accept_one_sampling_form_and_require_fresh_placed_joint(self):
        joint = {"ref": {"document_id": "a", "entity_token": "slider"}, "assembly_path": "Frame:1", "unit": "mm"}
        range_args = {"start": 5, "end": 0, "step": 2}
        empty_range = dict.fromkeys(range_args)
        explicit = {"positions": [3, 0, 0, 6, 3]}

        def validate(args):
            return validate_call("check_motion", joint | args, {"a": "Assembly"}, set(), {},
                                 {("a", "slider", "Frame:1", "mm"): {}})

        for args in (range_args, range_args | {"positions": None}, explicit, empty_range | explicit):
            self.assertEqual(validate(args), "a")
        for args in ({}, range_args | explicit, empty_range | {"positions": None}, range_args | {"step": -2},
                     range_args | {"start": 0, "end": 101, "step": 1},
                     {"start": -(10**308), "end": 10**308, "step": 1},
                     {"start": -(10**308), "end": 10**308, "step": 10**308},
                     explicit | {"assembly_path": "Frame:2"}, {"positions": []}, {"positions": [True]},
                     {"positions": [float("inf")]}, {"positions": [10**1000]}, {"positions": [0] * 102}):
            with self.subTest(args=args), self.assertRaises(ToolError):
                validate(args)

    def test_ordered_motion_evidence_preserves_order_and_scoped_movement(self):
        pos = {"position": 5, "complete": True, "pairs": [], "omitted_pairs": 0, "issues": [], "omitted_issues": 0}
        still = pos | {"moved_placements": [], "omitted_moved_placements": 0, "no_movement": False}
        omitted = still | {"position": 10, "omitted_moved_placements": 1}
        unchanged = still | {"position": 3, "no_movement": True}
        samples = [still, omitted, still | {"position": 10}, unchanged]
        result = {"unit": "mm", "baseline": pos, "samples": samples, "requested_count": len(samples),
                  "restored": True, "error": None, "failed_position": None}
        args = {"unit": "mm", "positions": [5, 10, 10, 3]}
        self.assertTrue(valid_result("check_motion", result, args=args))
        for changed_samples in (samples[::-1], [pos] * 4,
                                [still | {"no_movement": True}, *samples[1:]],
                                [still, omitted | {"no_movement": True}, *samples[2:]],
                                [still, omitted | {"omitted_moved_placements": 0}, *samples[2:]],
                                [still, omitted | {"moved_placements": ["A:1", "A:1"]}, *samples[2:]],
                                [*samples[:3], unchanged | {"no_movement": False}]):
            with self.subTest(samples=changed_samples):
                self.assertFalse(valid_result("check_motion", result | {"samples": changed_samples}, args=args))

        partial = result | {"samples": samples[:2], "error": "Fusion could not verify the pose", "failed_position": 10}
        self.assertTrue(valid_result("check_motion", partial, args=args))
        self.assertFalse(valid_result("check_motion", partial | {"failed_position": 3}, args=args))

    def test_motion_flags_compare_setpoints_separately_from_position_readback(self):
        baseline = {"position": 5, "complete": True, "pairs": [], "omitted_pairs": 0, "issues": [], "omitted_issues": 0}
        positions = [5.0000001, 10, 10, 10.0000015]
        flags = [True, True, False, True]
        samples = [baseline | {"position": actual, "moved_placements": [], "omitted_moved_placements": 0,
                               "no_movement": no_movement}
                   for actual, no_movement in zip([positions[0], 10.00000075, 10.00000075, positions[-1]], flags)]
        result = {"unit": "mm", "baseline": baseline, "samples": samples, "requested_count": 4,
                  "restored": True, "error": None, "failed_position": None}
        args = {"unit": "mm", "positions": positions}
        self.assertTrue(valid_result("check_motion", result, args=args))
        for index, flag in enumerate(flags):
            incorrect = list(samples)
            incorrect[index] = incorrect[index] | {"no_movement": not flag}
            self.assertFalse(valid_result("check_motion", result | {"samples": incorrect}, args=args))
        range_args = {"unit": "mm", "start": -(10**308), "end": 10**308, "step": 1}
        self.assertFalse(valid_result("check_motion", result, args=range_args))
        nearby = math.nextafter(5, math.inf)
        starting = samples[0] | {"position": nearby, "no_movement": False}
        returning = starting | {"position": 5, "no_movement": True}
        roundoff = result | {"samples": [starting, returning], "requested_count": 2}
        self.assertTrue(valid_result("check_motion", roundoff, args={"unit": "mm", "positions": [nearby, 5]}))

    def test_limit_readback_matches_prior_read_requested_bounds_and_pose(self):
        before = {"minimum": None, "maximum": None}
        after = {"minimum": None, "maximum": 8}
        args = {"minimum": "keep", "maximum": 8, "unit": "mm", "expected": before}
        result = {"before": before, "after": after, "unit": "mm", "position": 2,
                  "status": "applied", "reason": None}
        self.assertTrue(valid_result("set_joint_limits", result, args=args))
        for change in ({"before": after}, {"position": 10}, {"after": before}):
            self.assertFalse(valid_result("set_joint_limits", result | change, args=args))

    def test_joints_reject_inconsistent_units_nonfinite_motion_and_invalid_paging(self):
        motion = {"unit": "deg", "value": 45, "maximum": None}
        row = {"name": "Axis", "source": "standard", "type": "revolute", "assembly_path": None,
               "occurrence_one": None, "occurrence_two": "Pin:1", "locked": True,
               "suppressed": False, "motion": motion}
        page = {"document_name": "Box", "total": 1, "joints": [row], "next_offset": None}
        self.assertTrue(valid_result("list_joints", page))
        for update in ({"next_offset": 1}, {"total": 0}, {"joints": [row | {"locked": 0}]},
                       {"joints": [row | {"motion": motion | {"unit": "mm"}}]},
                       {"joints": [row | {"motion": motion | {"value": float("inf")}}]}):
            self.assertFalse(valid_result("list_joints", page | update))

    def test_joint_position_accepts_optional_as_built_placement_explanation(self):
        motion = {"unit": "mm", "value": None, "minimum": -2}
        row = {"name": "Rail", "source": "as_built", "type": "slider", "assembly_path": "Frame:2+Rail:1",
               "occurrence_one": None, "occurrence_two": None, "locked": None,
               "suppressed": False, "motion": motion}

        def valid(source, reading):
            page = {"document_name": "Assembly", "total": 1,
                    "joints": [row | {"source": source, "motion": reading}], "next_offset": None}
            return valid_result("list_joints", page)

        self.assertTrue(valid("as_built", motion))
        for reason in ("Fusion can report a sibling placement's position.",
                       "Fusion could not verify a unique placement for this as-built joint."):
            reading = motion | {"value_unavailable_reason": reason}
            self.assertTrue(valid("as_built", reading))
            self.assertFalse(valid("as_built", reading | {"value": 0}))
            self.assertFalse(valid("standard", reading))
        for invalid in ("", 123, "x" * 257):
            self.assertFalse(valid("as_built", motion | {"value_unavailable_reason": invalid}))

    def test_joint_geometry_validates_origin_labels_axis_names_directions_and_nominal_dof(self):
        ref = {"document_id": "a", "entity_token": "joint"}
        origins = {"occurrence_one": None, "occurrence_two": [-15.2, 0, 32]}
        axis = {"name": "slide", "kind": "translation", "direction": [0.6, -0.8, 0]}
        row = {"name": "Track", "source": "standard", "type": "slider", "assembly_path": "Support:2",
               "occurrence_one": "Support:2+Track:1", "occurrence_two": None, "locked": True, "suppressed": True,
               "ref": ref, "motion": {"unit": "mm", "value": 3}, "origins_mm": origins, "motion_axes": [axis],
               "nominal_dof": 1}

        def valid(entry):
            page = {"document_name": "Assembly", "total": 1, "joints": [entry], "next_offset": None}
            return valid_result("list_joints", page, "a")

        self.assertTrue(valid(row))
        self.assertTrue(valid(row | {"source": "as_built", "origins_mm": {"as_built": None},
                                     "motion_axes": [axis | {"direction": None}]}))
        self.assertTrue(valid(row | {"type": "unknown", "nominal_dof": None, "motion_axes": [], "motion": None}))
        for change in (
            {"source": "as_built"},
            {"origins_mm": origins | {"occurrence_two": [1, 2]}},
            {"origins_mm": origins | {"occurrence_two": [0, 0, float("inf")]}},
            {"origins_mm": origins | {"as_built": None}},
            {"motion_axes": []},
            {"motion_axes": [axis | {"kind": "rotation"}]},
            {"motion_axes": [axis | {"name": "yaw"}]},
            {"motion_axes": [axis | {"direction": [1, 1, 0]}]},
            {"motion_axes": [axis | {"direction": [0, 0, float("nan")]}]},
            {"nominal_dof": 0},
            {"ref": ref | {"document_id": "foreign"}},
        ):
            with self.subTest(change=change):
                self.assertFalse(valid(row | change))
        self.assertFalse(valid({key: value for key, value in row.items() if key != "nominal_dof"}))

    def test_distance_result_requires_finite_distance_and_valid_optional_points(self):
        result = {"document_name": "A", "distance": 0, "unit": "mm", "coordinate_frame": "design_root",
                  "point_one": None, "point_two": [0, 0, 0]}
        self.assertTrue(valid_result("measure_distance", result))
        for change in ({"distance": -1}, {"distance": float("nan")}, {"point_one": [0, 0]},
                       {"unit": ""}, {"coordinate_frame": "unknown"}, {"point_two": [0, 0, float("inf")]}):
            with self.subTest(change=change):
                self.assertFalse(valid_result("measure_distance", result | change))

    def test_angle_result_and_arguments_require_degrees_and_exact_same_design_refs(self):
        first = {"document_id": "a", "entity_token": "edge"}
        second = {"document_id": "a", "entity_token": "face"}
        refs = {("a", "edge"), ("a", "face"), ("b", "face")}
        tool = "measure_angle"
        self.assertEqual(validate_call(tool, {"first": first, "second": second}, {"a": "Bracket"}, refs, {}), "a")
        for bad in (second | {"document_id": "b"}, second | {"entity_token": "other"},
                    {"file_id": "a", "entity_token": "face"}):
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                validate_call(tool, {"first": first, "second": bad}, {"a": "Bracket"}, refs, {})
        result = {"document_name": "Bracket", "angle": 120, "unit": "deg", "coordinate_frame": "design_root"}
        self.assertTrue(valid_result(tool, result))
        for change in ({"angle": -1}, {"angle": float("inf")}, {"angle": True},
                       {"unit": "rad"}, {"coordinate_frame": "component_definition"}):
            self.assertFalse(valid_result(tool, result | change))

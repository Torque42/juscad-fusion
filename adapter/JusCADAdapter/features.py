"""Read recorded Fusion feature settings without changing the design."""

from math import degrees, isfinite

from .inspection import InspectionError, READ_ERRORS, exact_entity_ref, resolve_entity
from .result_budget import ResultBudget, json_size


EXTRUDE_TYPE = "adsk::fusion::ExtrudeFeature"
REVOLVE_TYPE = "adsk::fusion::RevolveFeature"
SWEEP_TYPE = "adsk::fusion::SweepFeature"
LOFT_TYPE = "adsk::fusion::LoftFeature"
COMBINE_TYPE = "adsk::fusion::CombineFeature"
SPLIT_BODY_TYPE = "adsk::fusion::SplitBodyFeature"
THREAD_TYPE = "adsk::fusion::ThreadFeature"
THICKEN_TYPE = "adsk::fusion::ThickenFeature"
DRAFT_TYPE = "adsk::fusion::DraftFeature"
RIB_TYPE = "adsk::fusion::RibFeature"
WEB_TYPE = "adsk::fusion::WebFeature"
OFFSET_FACES_TYPE = "adsk::fusion::OffsetFacesFeature"
SCALE_TYPE = "adsk::fusion::ScaleFeature"
PIPE_TYPE = "adsk::fusion::PipeFeature"
FILLET_TYPE = "adsk::fusion::FilletFeature"
HOLE_TYPE = "adsk::fusion::HoleFeature"
CHAMFER_TYPE = "adsk::fusion::ChamferFeature"
SHELL_TYPE = "adsk::fusion::ShellFeature"
MIRROR_TYPE = "adsk::fusion::MirrorFeature"
RECTANGULAR_PATTERN_TYPE = "adsk::fusion::RectangularPatternFeature"
CIRCULAR_PATTERN_TYPE = "adsk::fusion::CircularPatternFeature"
PATTERN_TYPES = (RECTANGULAR_PATTERN_TYPE, CIRCULAR_PATTERN_TYPE)
SUPPORTED_FEATURE_TYPES = (EXTRUDE_TYPE, FILLET_TYPE, HOLE_TYPE, CHAMFER_TYPE, SHELL_TYPE, *PATTERN_TYPES,
                           REVOLVE_TYPE, MIRROR_TYPE, SWEEP_TYPE, LOFT_TYPE, COMBINE_TYPE, SPLIT_BODY_TYPE, THREAD_TYPE,
                           THICKEN_TYPE, DRAFT_TYPE, RIB_TYPE, WEB_TYPE, OFFSET_FACES_TYPE, SCALE_TYPE, PIPE_TYPE)
MAX_REF_BYTES = 3072
MAX_TEXT = 256
MAX_PARAMETER_TEXT = 160
MAX_PROFILES = 100
PROFILE_TYPES = ("Profile", "BRepFace")
START_TARGETS = ("ConstructionPlane", "BRepFace")
END_TARGETS = (*START_TARGETS, "Profile", "BRepBody", "BRepVertex")
LEGACY_TO_OBJECT_TARGETS = (*START_TARGETS, "BRepBody", "BRepVertex", "ConstructionPoint")
REVOLVE_AXIS_TYPES = ("SketchLine", "ConstructionAxis", "BRepEdge", "BRepFace")
REPLICATION_INPUT_TYPES = ("BRepFace", "BRepBody", "Occurrence", "ConstructionPoint", "ConstructionAxis", "ConstructionPlane")
PATTERN_DIRECTION_TYPES = ("BRepEdge", "ConstructionAxis", "SketchLine", "RectangularPatternFeature")
EDGE_SET_INPUT_BYTES = 4096
FILLET_STATION_BYTES = 4096
MAX_FEATURE_ITEMS = 100
MAX_PATTERN_SUPPRESSION_POSITIONS = 1000
MAX_SWEEP_PARAMETER_SCAN = 4096
SWEEP_RAIL_ROLES = {"AlongDistance": "AlongRailDistance", "AgainstDistance": "AgainstRailDistance"}
UNREADABLE = object()


def _read(get, default=None):
    try:
        return get()
    except READ_ERRORS:
        return default


def _text(value):
    return value[:MAX_TEXT] if isinstance(value, str) and value else None


def _bool(value):
    return value if type(value) is bool else None


def _type(entity):
    return _read(lambda: entity.objectType.split("::")[-1])


def bounded_ref(design, document_id, entity):
    ref = exact_entity_ref(design, document_id, entity)
    return ref if ref is not None and json_size(ref) <= MAX_REF_BYTES else None


def _parameter(parameter, unit):
    if parameter is None:
        return None
    raw = _read(lambda: parameter.value)
    value = None
    if type(raw) in (float, int) and isfinite(raw):
        converted = degrees(raw) if unit == "deg" else raw * 10 if unit == "mm" else raw
        if isfinite(converted):
            value = converted
    name = _read(lambda: parameter.name)
    expression = _read(lambda: parameter.expression)
    # An incomplete parameter name or expression cannot safely identify an edit.
    return {"name": name if isinstance(name, str) and 0 < len(name) <= MAX_PARAMETER_TEXT else None,
            "expression": expression if isinstance(expression, str) and 0 < len(expression) <= MAX_PARAMETER_TEXT else None,
            "value": value, "unit": unit}


def _entity_summary(design, document_id, entity, allowed_types):
    kind = _type(entity)
    if kind not in allowed_types:
        return None
    return _named_entity(design, document_id, entity, kind)


def _named_entity(design, document_id, entity, kind):
    return {"type": kind, "name": _text(_read(lambda: entity.name)), "ref": bounded_ref(design, document_id, entity)}


def _start(definition, design, document_id):
    kind = _type(definition)
    if kind == "ProfilePlaneStartDefinition":
        return {"kind": "profile_plane"}
    if kind == "OffsetStartDefinition":
        return {"kind": "offset", "offset": _parameter(_read(lambda: definition.offset), "mm")}
    if kind == "FromEntityStartDefinition":
        return {"kind": "from_object", "offset": _parameter(_read(lambda: definition.offset), "mm"),
                "target": _entity_summary(design, document_id, _read(lambda: definition.entity), START_TARGETS)}
    return {"kind": "unsupported", "type": kind} if kind else None


def _extent(definition, design, document_id, mode):
    kind = _type(definition)
    if kind == "DistanceExtentDefinition":
        return {"kind": "distance", "distance": _parameter(_read(lambda: definition.distance), "mm")}
    if kind == "SymmetricExtentDefinition":
        return {"kind": "symmetric", "distance": _parameter(_read(lambda: definition.distance), "mm"),
                "full_length": _bool(_read(lambda: definition.isFullLength))}
    if kind == "ThroughAllExtentDefinition":
        positive = _bool(_read(lambda: definition.isPositiveDirection)) if mode == "one_sided" else None
        return {"kind": "through_all", "positive_direction": positive}
    if kind == "ToEntityExtentDefinition":
        target = _entity_summary(design, document_id, _read(lambda: definition.entity), END_TARGETS)
        body_solution = None
        if target and target["type"] == "BRepBody":
            minimum = _bool(_read(lambda: definition.isMinimumSolution))
            if minimum is not None:
                body_solution = "near" if minimum else "far"
        return {"kind": "to_object", "offset": _parameter(_read(lambda: definition.offset), "mm"), "target": target,
                "is_chained": _bool(_read(lambda: definition.isChained)), "body_solution": body_solution}
    return {"kind": "unsupported", "type": kind} if kind else None


def _fill_profiles(result, source, design, document_id):
    profiles = result["profiles"]
    kind = _type(source)
    if not kind:
        return
    multiple = kind == "ObjectCollection"
    count = _read(lambda: source.count) if multiple else 1
    if count is None:
        return
    profiles["total"] = count
    budget = ResultBudget(result)
    for index in range(min(count, MAX_PROFILES)):
        entity = _read(lambda: source.item(index)) if multiple else source
        item = _entity_summary(design, document_id, entity, PROFILE_TYPES)
        if not item:
            continue
        sketch = _read(lambda: entity.parentSketch) if item["type"] == "Profile" else None
        item.update(index=index, sketch=_entity_summary(design, document_id, sketch, ("Sketch",)))
        if not budget.append(profiles["items"], item):
            break


def _feature_operation(feature):
    from adsk.fusion import FeatureOperations as Operation

    operations = {Operation.NewBodyFeatureOperation: "new_body", Operation.NewComponentFeatureOperation: "new_component",
                  Operation.JoinFeatureOperation: "join", Operation.CutFeatureOperation: "cut",
                  Operation.IntersectFeatureOperation: "intersect"}
    return operations.get(_read(lambda: feature.operation))


def _inspect_extrusion(result, feature, design, document_id):
    from adsk.fusion import FeatureExtentTypes as Mode

    modes = {Mode.OneSideFeatureExtentType: "one_sided", Mode.TwoSidesFeatureExtentType: "two_sided",
             Mode.SymmetricFeatureExtentType: "symmetric"}
    result.update(operation=_feature_operation(feature), is_solid=_bool(_read(lambda: feature.isSolid)),
                  profiles={"total": None, "items": []}, start=None, extent_mode=None,
                  extent_one=None, extent_two=None, taper_one=None, taper_two=None)
    if result["parametric"] is True:
        mode = modes.get(_read(lambda: feature.extentType))
        if mode == "symmetric":
            first = _read(lambda: feature.symmetricExtent)
            taper = _read(lambda: first.taperAngle)
        else:
            first = _read(lambda: feature.extentOne)
            taper = _read(lambda: feature.taperAngleOne)
        result.update(start=_start(_read(lambda: feature.startExtent), design, document_id), extent_mode=mode,
                      extent_one=_extent(first, design, document_id, mode), taper_one=_parameter(taper, "deg"))
        if mode == "two_sided":
            result.update(extent_two=_extent(_read(lambda: feature.extentTwo), design, document_id, mode),
                          taper_two=_parameter(_read(lambda: feature.taperAngleTwo), "deg"))
        _fill_profiles(result, _read(lambda: feature.profile), design, document_id)


def _fill_indexed_entities(collection, summary, budget, read_item):
    item_at = _read(lambda: collection.item)
    for index in range(min(summary["total"] or 0, MAX_FEATURE_ITEMS)):
        entity = _read(lambda: item_at(index) if callable(item_at) else collection[index])
        item = read_item(entity)
        if item is not None and not budget.append(summary["items"], {**item, "index": index}):
            break


def _fill_feature_geometry(result, feature, design, document_id, input_key, inputs, read_input):
    collections = (
        (input_key, inputs, read_input),
        ("associated_bodies", _read(lambda: feature.bodies),
         lambda body: _entity_summary(design, document_id, body, ("BRepBody",))),
        ("associated_faces", _read(lambda: feature.faces),
         lambda face: _entity_summary(design, document_id, face, ("BRepFace",))),
    )
    for key, collection, _ in collections:
        count = _read(lambda: collection.count)
        if type(count) is not int:
            count = _read(lambda: len(collection))
        result[key] = {"total": count if type(count) is int and count >= 0 else None, "items": []}
    budget = ResultBudget(result)
    for key, collection, reader in collections:
        _fill_indexed_entities(collection, result[key], budget, reader)


def _angle_extent(definition, kind):
    if kind == "AngleExtentDefinition":
        return {"kind": "angle", "angle": _parameter(_read(lambda: definition.angle), "deg"),
                "symmetric": _bool(_read(lambda: definition.isSymmetric))}
    if kind == "TwoSidesAngleExtentDefinition":
        return {"kind": "two_angles", "angle_one": _parameter(_read(lambda: definition.angleOne), "deg"),
                "angle_two": _parameter(_read(lambda: definition.angleTwo), "deg")}
    return {"kind": "unsupported", "type": kind} if kind else None


def _revolve_extent(definition, design, document_id):
    kind = _type(definition)
    if kind == "OneSideToExtentDefinition":
        # The legacy matchShape getter does not describe the effective revolve behavior.
        return {"kind": "to_object",
                "target": _entity_summary(design, document_id, _read(lambda: definition.toEntity), LEGACY_TO_OBJECT_TARGETS)}
    if kind == "TwoSidesToExtentDefinition":
        one = _entity_summary(design, document_id, _read(lambda: definition.toEntityOne), LEGACY_TO_OBJECT_TARGETS)
        two = _entity_summary(design, document_id, _read(lambda: definition.toEntityTwo), LEGACY_TO_OBJECT_TARGETS)
        return {"kind": "two_to_objects", "target_one": one, "target_two": two}
    return _angle_extent(definition, kind)


def _profile_path_curve(path_entity, design, document_id):
    from adsk.fusion import SketchCurve

    entity = _read(lambda: path_entity.entity)
    kind = _type(entity)
    if kind is None:
        return None
    sketch = None
    if kind != "BRepEdge":
        if _read(lambda: SketchCurve.cast(entity)) is None:
            return None
        sketch = _entity_summary(design, document_id, _read(lambda: entity.parentSketch), ("Sketch",))
    return {**_named_entity(design, document_id, entity, kind), "sketch": sketch}


def _inspect_revolve(result, feature, design, document_id):
    result.update(operation=None, is_solid=_bool(_read(lambda: feature.isSolid)), axis=None, projected_axis=None,
                  profiles={"total": None, "items": []}, profile_path=None, extent=None)
    if result["parametric"] is not True:
        return
    result.update(operation=_feature_operation(feature),
                  axis=_entity_summary(design, document_id, _read(lambda: feature.axis), REVOLVE_AXIS_TYPES),
                  projected_axis=_bool(_read(lambda: feature.isProjectAxis)),
                  extent=_revolve_extent(_read(lambda: feature.extentDefinition), design, document_id))
    section = _read(lambda: feature.profile)
    if _type(section) == "Path":
        path = result["profile_path"] = {"total": _read(lambda: section.count), "items": []}
        _fill_indexed_entities(section, path, ResultBudget(result),
                               lambda entity: _profile_path_curve(entity, design, document_id))
    else:
        _fill_profiles(result, section, design, document_id)


def _sweep_model_parameters(feature, component, roles):
    # Direct getters can require rollback. Model parameters identify their owning feature and purpose.
    collection = _read(lambda: component.modelParameters)
    count = _read(lambda: collection.count)
    if type(count) is not int or not 0 <= count <= MAX_SWEEP_PARAMETER_SCAN:
        return None
    matches = {}
    for index in range(count):
        parameter = _read(lambda: collection.item(index))
        role = _read(lambda: parameter.role)
        if not isinstance(role, str):
            return None
        if role not in roles:
            continue
        owned = _read(lambda: parameter.createdBy == feature)
        if owned is None:
            return None
        if not owned:
            continue
        unit = _read(lambda: parameter.unit)
        if not isinstance(unit, str):
            return None
        if unit == "":
            matches[role] = parameter if role not in matches else None
    return matches


def _path_fraction(parameter):
    setting = _parameter(parameter, "fraction")
    if setting is not None and setting["value"] is not None and not 0 <= setting["value"] <= 1:
        setting["value"] = None
    return setting


def _rail_sweep_distances(feature, component, guide_extent, first, second):
    full_extents = guide_extent == "full_extents"
    roles = (*SWEEP_RAIL_ROLES, *SWEEP_RAIL_ROLES.values()) if full_extents else SWEEP_RAIL_ROLES
    parameters = _sweep_model_parameters(feature, component, roles)
    complete = parameters is not None
    if not complete:
        parameters = {}
    for parameter in (first, second):
        role = _read(lambda: parameter.role)
        if isinstance(role, str) and role in SWEEP_RAIL_ROLES:
            parameters[role] = parameter
    path_roles = [role for role in SWEEP_RAIL_ROLES if role in parameters]
    flipped = None
    active_role = None
    if len(path_roles) == 1 and (complete or second is None):
        active_role = path_roles[0]
    elif all(parameters.get(role) is not None for role in SWEEP_RAIL_ROLES):
        # Fusion keeps both path parameters for a crossing path. Only the selected side is active.
        flipped = _bool(_read(lambda: feature.isDirectionFlipped))
        active_role = {True: "AlongDistance", False: "AgainstDistance"}.get(flipped)
    active = parameters.get(active_role)
    if guide_extent == "perpendicular_to_path" and first is not UNREADABLE:
        active = first
    elif active_role is None and len(path_roles) < 2 and second is None:
        active = first if first is not UNREADABLE else None
    return {"distance_one": _path_fraction(active), "guide_direction_flipped": flipped,
            "guide_distance": _path_fraction(parameters.get(SWEEP_RAIL_ROLES.get(active_role))) if full_extents else None}


def _sweep_distances(feature, component, mode, guide_extent):
    first = _read(lambda: feature.distanceOne, UNREADABLE)
    second = _read(lambda: feature.distanceTwo, UNREADABLE)
    if mode == "guide_rail":
        return _rail_sweep_distances(feature, component, guide_extent, first, second)
    if mode is None:
        # Without the mode, two recorded parameters can describe a rail with just one active side.
        return {"distance_one": _path_fraction(first) if first is not UNREADABLE and second is None else None,
                "distance_two": None}
    if first is UNREADABLE or second is UNREADABLE:
        parameters = _sweep_model_parameters(feature, component, SWEEP_RAIL_ROLES) or {}
        along = parameters.get("AlongDistance")
        against = parameters.get("AgainstDistance")
        if first is UNREADABLE:
            # A one-sided sweep uses distanceOne even if the path runs against the profile normal.
            first = against if "AlongDistance" not in parameters and (second is None or second is UNREADABLE) else along
        if second is UNREADABLE:
            first_role = _read(lambda: first.role)
            second = against if first_role == "AlongDistance" or (
                first_role != "AgainstDistance" and "AlongDistance" in parameters) else None
    return {"distance_one": _path_fraction(first), "distance_two": _path_fraction(second)}


def _ordered_path_summary(path):
    if _type(path) != "Path":
        return None
    count = _read(lambda: path.count)
    return {"total": count if type(count) is int and count >= 0 else None, "items": [],
            "closed": _bool(_read(lambda: path.isClosed))}


def _ordered_path_segment(segment, design, document_id):
    item = _profile_path_curve(segment, design, document_id)
    if item is not None:
        item["opposes_source"] = _bool(_read(lambda: segment.isOpposedToEntity))
    return item


def _inspect_sweep(result, feature, design, document_id, component):
    from adsk.fusion import SweepExtentTypes as Extent, SweepOrientationTypes as Orientation
    from adsk.fusion import SweepProfileScalingOptions as Scaling, SweepSolidOrientationTypes as SolidOrientation

    result.update(operation=None, is_solid=_bool(_read(lambda: feature.isSolid)), mode=None,
                  profiles={"total": None, "items": []}, profile_path=None, solid_body=None,
                  path=None, guide_rail=None, guide_surfaces=None, guide_extent=None, guide_scaling=None,
                  guide_chain=None, guide_direction_flipped=None, orientation=None, aligned_axis=None, twist_axis=None,
                  taper_angle=None, twist_angle=None, distance_one=None, distance_two=None, guide_distance=None)
    if result["parametric"] is not True:
        return

    section = _read(lambda: feature.profile)
    section_type = _type(section)
    body = section if section_type == "BRepBody" else _read(lambda: feature.solidBody, UNREADABLE)
    path = _read(lambda: feature.path)
    rail = _read(lambda: feature.guideRail, UNREADABLE)
    surfaces = _read(lambda: tuple(feature.guideSurfaces))
    extents = {Extent.PerpendicularToPathExtentType: "perpendicular_to_path", Extent.FullExtentsExtentType: "full_extents"}
    extent = extents.get(_read(lambda: feature.extent))

    if _type(body) == "BRepBody":
        mode = "solid_body"
    elif surfaces:
        mode = "guide_surface"
    elif (_type(rail) == "Path" or extent == "full_extents"
          or (rail is UNREADABLE and surfaces == () and extent == "perpendicular_to_path")):
        # A configured rail can withhold its path while its rail-only extent is readable.
        mode = "guide_rail"
    elif rail is None and surfaces == () and (body is None or section_type in (*PROFILE_TYPES, "Path", "ObjectCollection")):
        mode = "single_path"
    else:
        mode = None

    result.update(operation=_feature_operation(feature), mode=mode, path=_ordered_path_summary(path))
    axes = ("ConstructionAxis", "SketchLine", "BRepEdge")
    if mode == "solid_body":
        orientations = {SolidOrientation.PerpendicularSolidOrientationType: "perpendicular",
                        SolidOrientation.RigidSolidOrientationType: "parallel",
                        SolidOrientation.AlignedSolidOrientationType: "aligned"}
        orientation = orientations.get(_read(lambda: feature.solidOrientation))
        result.update(solid_body=_entity_summary(design, document_id, body, ("BRepBody",)), orientation=orientation,
                      twist_axis=_entity_summary(design, document_id, _read(lambda: feature.solidTwistAxis),
                                                 (*axes, "BRepFace")),
                      twist_angle=_parameter(_read(lambda: feature.twistAngle), "deg"))
        if orientation == "aligned":
            result["aligned_axis"] = _entity_summary(design, document_id, _read(lambda: feature.solidAlignedAxis), axes)
    elif mode == "single_path":
        orientations = {Orientation.PerpendicularOrientationType: "perpendicular", Orientation.ParallelOrientationType: "parallel"}
        result.update(orientation=orientations.get(_read(lambda: feature.orientation)),
                      taper_angle=_parameter(_read(lambda: feature.taperAngle), "deg"),
                      twist_angle=_parameter(_read(lambda: feature.twistAngle), "deg"))
    elif mode == "guide_rail":
        scales = {Scaling.SweepProfileScaleOption: "scale", Scaling.SweepProfileStretchOption: "stretch",
                  Scaling.SweepProfileNoScalingOption: "none"}
        result.update(guide_rail=_ordered_path_summary(rail), guide_extent=extent,
                      guide_scaling=scales.get(_read(lambda: feature.profileScaling)))
    elif mode == "guide_surface":
        result.update(guide_surfaces={"total": len(surfaces), "items": []},
                      guide_chain=_bool(_read(lambda: feature.isChainSelection)))

    result.update(_sweep_distances(feature, component, mode, result["guide_extent"]))
    if section_type == "Path":
        result["profile_path"] = _ordered_path_summary(section)
    elif mode != "solid_body":
        _fill_profiles(result, section, design, document_id)
    budget = ResultBudget(result)
    for key, source in (("path", path), ("profile_path", section), ("guide_rail", rail)):
        if result[key] is not None:
            _fill_indexed_entities(source, result[key], budget,
                                   lambda segment: _ordered_path_segment(segment, design, document_id))
    if mode == "guide_surface":
        for index, face in enumerate(surfaces[:MAX_FEATURE_ITEMS]):
            item = _entity_summary(design, document_id, face, ("BRepFace",))
            if item is not None and not budget.append(result["guide_surfaces"]["items"], {**item, "index": index}):
                break


def _loft_count(collection):
    count = _read(lambda: collection.count)
    return count if type(count) is int and count >= 0 else None


def _source_entity(entity, design, document_id, kind):
    item = _named_entity(design, document_id, entity, kind)
    sketch = _read(lambda: entity.parentSketch) if kind == "Profile" or kind.startswith("Sketch") else None
    return {**item, "sketch": _entity_summary(design, document_id, sketch, ("Sketch",))}


def _loft_source(entity, design, document_id, *, guide):
    from adsk.fusion import SketchCurve

    kind = _type(entity)
    if kind == "Path":
        return {"kind": "path", "path": _ordered_path_summary(entity)}
    if not guide and kind == "ObjectCollection":
        return {"kind": "profiles", "profiles": {"total": _loft_count(entity), "items": []}}
    allowed = ("Profile", "BRepEdge") if guide else ("Profile", "BRepFace", "BRepEdge", "SketchPoint", "ConstructionPoint")
    if kind in allowed or (kind and _read(lambda: SketchCurve.cast(entity)) is not None):
        return {"kind": "entity", "entity": _source_entity(entity, design, document_id, kind)}
    return None


def _loft_end_condition(condition):
    kinds = {"LoftFreeEndCondition": "free", "LoftDirectionEndCondition": "direction",
             "LoftTangentEndCondition": "tangent", "LoftSmoothEndCondition": "smooth",
             "LoftPointSharpEndCondition": "point_sharp", "LoftPointTangentEndCondition": "point_tangent"}
    kind = kinds.get(_type(condition))
    if kind is None:
        return None
    angle = _parameter(_read(lambda: condition.angle), "deg") if kind == "direction" else None
    weight = _parameter(_read(lambda: condition.weight), "unitless") if kind not in ("free", "point_sharp") else None
    if weight is not None and weight["value"] is not None and weight["value"] <= 0:
        weight["value"] = None
    return {"kind": kind, "angle": angle, "weight": weight}


def _loft_uses_edges(entity, source):
    if source is None:
        return False
    if source["kind"] == "entity":
        return source["entity"]["type"] == "BRepEdge"
    if source["kind"] != "path":
        return False
    count = source["path"]["total"]
    return count is not None and 0 < count <= MAX_FEATURE_ITEMS and all(
        _type(_read(lambda: entity.item(index).entity)) == "BRepEdge" for index in range(count))


def _inspect_loft(result, feature, design, document_id):
    from adsk.fusion import LoftEdgeAlignments as Alignment, LoftRailEdgeConditions as Continuity

    result.update(is_solid=_bool(_read(lambda: feature.isSolid)), operation=None,
                  is_closed=None, tangent_edges_merged=None,
                  sections={"total": None, "items": []}, guides={"total": None, "items": []})
    if result["parametric"] is not True:
        return

    sections = _read(lambda: feature.loftSections)
    guides = _read(lambda: feature.centerLineOrRails)
    section_count = _loft_count(sections)
    result.update(operation=_feature_operation(feature), is_closed=_bool(_read(lambda: feature.isClosed)),
                  tangent_edges_merged=_bool(_read(lambda: feature.isTangentEdgesMerged)))
    result["sections"]["total"] = section_count
    result["guides"]["total"] = _loft_count(guides)
    budget = ResultBudget(result)
    nested = []

    alignments = {Alignment.FreeEdgesLoftEdgeAlignment: "free_edges", Alignment.AlignEdgesLoftEdgeAlignment: "align_edges",
                  Alignment.AlignToSurfaceLoftEdgeAlignment: "align_to_surface"}
    for index in range(min(section_count or 0, MAX_FEATURE_ITEMS)):
        section = _read(lambda: sections.item(index))
        if section is None:
            continue
        entity = _read(lambda: section.entity)
        source = _loft_source(entity, design, document_id, guide=False)
        condition = None
        alignment = None
        if result["is_closed"] is False and index in (0, section_count - 1):
            condition = _loft_end_condition(_read(lambda: section.endCondition))
            if (condition and condition["kind"] in ("tangent", "smooth")
                    and (_type(entity) == "BRepFace" or _loft_uses_edges(entity, source))):
                native = (_read(lambda: feature.startLoftEdgeAlignment) if index == 0
                          else _read(lambda: feature.endLoftEdgeAlignment))
                alignment = alignments.get(native)
        row = {"index": index, "source": source, "end_condition": condition, "edge_alignment": alignment}
        if not budget.append(result["sections"]["items"], row):
            break
        nested.append((entity, source))

    edge_conditions = {Continuity.G0LoftRailEdgeCondition: "g0", Continuity.G1LoftRailEdgeCondition: "g1",
                       Continuity.G2LoftRailEdgeCondition: "g2"}
    centerline = _bool(_read(lambda: guides.isCenterLine))
    for index in range(min(result["guides"]["total"] or 0, MAX_FEATURE_ITEMS)):
        guide = _read(lambda: guides.item(index))
        if guide is None:
            continue
        guide_centerline = _bool(_read(lambda: guide.isCenterLine))
        if guide_centerline is None:
            guide_centerline = centerline
        kind = {True: "centerline", False: "rail"}.get(guide_centerline)
        entity = _read(lambda: guide.entity)
        source = _loft_source(entity, design, document_id, guide=True)
        continuity = None
        if kind == "rail" and _loft_uses_edges(entity, source):
            continuity = edge_conditions.get(_read(lambda: guide.edgeCondition))
        row = {"index": index, "kind": kind, "source": source, "edge_condition": continuity}
        if not budget.append(result["guides"]["items"], row):
            break
        nested.append((entity, source))

    for entity, source in nested:
        if source is None:
            continue
        if source["kind"] == "path":
            _fill_indexed_entities(entity, source["path"], budget,
                                   lambda segment: _ordered_path_segment(segment, design, document_id))
        elif source["kind"] == "profiles":
            _fill_indexed_entities(entity, source["profiles"], budget,
                                   lambda item: _source_entity(item, design, document_id, "Profile") if _type(item) == "Profile" else None)


def _edge_set_inputs(edge_set, design, document_id, *, before_feature, edges_only=False):
    from adsk.fusion import Feature

    # The native edges getter requires the marker immediately before this feature.
    # A matching token in the current design is not evidence for a historical input.
    collection = _read(lambda: edge_set.edges) if before_feature else None
    result = {"total": _read(lambda: collection.count), "items": []}

    def input_item(entity):
        kind = _type(entity)
        if not kind:
            return None
        role = {"BRepEdge": "edge", "BRepFace": "face"}.get(kind)
        if role is None and not edges_only and _read(lambda: Feature.cast(entity)) is not None:
            role = "feature"
        if role is None or edges_only and role != "edge":
            return None
        return {**_named_entity(design, document_id, entity, kind), "role": role}

    _fill_indexed_entities(collection, result, ResultBudget(result, max_bytes=EDGE_SET_INPUT_BYTES), input_item)
    return result


def _nonnegative_length(parameter):
    value = _parameter(parameter, "mm")
    if value and value["value"] is not None and value["value"] < 0:
        value["value"] = None
    return value


def _fillet_stations(edge_set):
    positions = _read(lambda: edge_set.midPositions)
    radii = _read(lambda: edge_set.midRadii)
    count = _read(lambda: positions.count)
    result = {"total": count if count == _read(lambda: radii.count) else None, "items": []}
    budget = ResultBudget(result, max_bytes=FILLET_STATION_BYTES)
    for index in range(min(result["total"] or 0, MAX_FEATURE_ITEMS)):
        position = _parameter(_read(lambda: positions.item(index)), "fraction")
        radius = _nonnegative_length(_read(lambda: radii.item(index)))
        if position and position["value"] is not None and not 0 <= position["value"] <= 1:
            position["value"] = None
        if not budget.append(result["items"], {"index": index, "position": position, "radius": radius}):
            break
    return result


def _fillet_set(edge_set, design, document_id, index, before_feature, continuities):
    native_type = _type(edge_set)
    if not native_type:
        return None
    kinds = {"ConstantRadiusFilletEdgeSet": "constant_radius", "VariableRadiusFilletEdgeSet": "variable_radius",
             "ChordLengthFilletEdgeSet": "chord_length"}
    kind = kinds.get(native_type, "unsupported")
    row = {"index": index, "kind": kind, "is_tangent_chain": _bool(_read(lambda: edge_set.isTangentChain)),
           "continuity": continuities.get(_read(lambda: edge_set.continuity))}
    if kind == "unsupported":
        return {**row, "type": native_type}
    row["inputs"] = _edge_set_inputs(edge_set, design, document_id, before_feature=before_feature,
                                    edges_only=kind == "variable_radius")
    if kind == "constant_radius":
        row["radius"] = _nonnegative_length(_read(lambda: edge_set.radius))
    elif kind == "variable_radius":
        row.update(start_radius=_nonnegative_length(_read(lambda: edge_set.startRadius)),
                   end_radius=_nonnegative_length(_read(lambda: edge_set.endRadius)), stations=_fillet_stations(edge_set))
    else:
        row["chord_length"] = _nonnegative_length(_read(lambda: edge_set.chordLength))
    return row


def _at_feature_start(design, timeline_item):
    marker = _read(lambda: design.timeline.markerPosition)
    if marker is None or marker < 0:
        return False
    index = _read(lambda: timeline_item.index)
    if index is not None and index >= 0:
        return marker == index
    # Fusion can expose the inputs of the first child at a collapsed group's start
    # even when it cannot report that child's individual timeline index.
    group = _read(lambda: timeline_item.parentGroup)
    return (_read(lambda: group.isCollapsed) is True and _read(lambda: group.index) == marker
            and _read(lambda: group.item(0) == timeline_item) is True)


def _fill_edge_feature(result, sets, faces, read_set, design, document_id):
    edge_sets = {"total": _read(lambda: sets.count), "items": []}
    generated_faces = {"total": _read(lambda: faces.count), "items": []}
    result.update(edge_sets=edge_sets, generated_faces=generated_faces)
    budget = ResultBudget(result)
    for index in range(min(edge_sets["total"] or 0, MAX_FEATURE_ITEMS)):
        row = read_set(_read(lambda: sets.item(index)), index)
        if row is not None and not budget.append(edge_sets["items"], row):
            break
    _fill_indexed_entities(faces, generated_faces, budget,
                           lambda entity: _entity_summary(design, document_id, entity, ("BRepFace",)))


def _inspect_fillet(result, feature, design, document_id, timeline_item):
    from adsk.fusion import FilletFeatureTypes as Type, SurfaceContinuityTypes as Continuity

    kinds = {Type.FilletFeatureType: "regular", Type.RuleFilletFeatureType: "rule",
             Type.FullRoundFilletFeatureType: "full_round"}
    continuities = {Continuity.ConnectedSurfaceContinuityType: "g0", Continuity.TangentSurfaceContinuityType: "g1",
                    Continuity.CurvatureSurfaceContinuityType: "g2"}
    kind = kinds.get(_read(lambda: feature.filletFeatureType))
    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    sets = _read(lambda: feature.edgeSets) if parametric and kind not in ("rule", "full_round") else None
    result.update(fillet_kind=kind, rolling_ball_corner=_bool(_read(lambda: feature.isRollingBallCorner)),
                  inputs_at_feature_start=before_feature)
    _fill_edge_feature(result, sets, _read(lambda: feature.faces),
                       lambda edge_set, index: _fillet_set(edge_set, design, document_id, index, before_feature, continuities),
                       design, document_id)


def _chamfer_set(edge_set, design, document_id, index, before_feature):
    native_type = _type(edge_set)
    if not native_type:
        return None
    kinds = {"EqualDistanceChamferEdgeSet": "equal_distance", "TwoDistancesChamferEdgeSet": "two_distances",
             "DistanceAndAngleChamferEdgeSet": "distance_and_angle"}
    kind = kinds.get(native_type, "unsupported")
    row = {"index": index, "kind": kind, "is_tangent_chain": _bool(_read(lambda: edge_set.isTangentChain))}
    if kind == "unsupported":
        return {**row, "type": native_type}
    row["inputs"] = _edge_set_inputs(edge_set, design, document_id, before_feature=before_feature)
    if kind == "two_distances":
        row.update(distance_one=_nonnegative_length(_read(lambda: edge_set.distanceOne)),
                   distance_two=_nonnegative_length(_read(lambda: edge_set.distanceTwo)))
    else:
        row["distance"] = _nonnegative_length(_read(lambda: edge_set.distance))
    if kind == "distance_and_angle":
        row["angle"] = _parameter(_read(lambda: edge_set.angle), "deg")
    if kind != "equal_distance":
        row["is_flipped"] = _bool(_read(lambda: edge_set.isFlipped))
    return row


def _inspect_chamfer(result, feature, design, document_id, timeline_item):
    from adsk.fusion import ChamferCornerTypes as Corner

    corners = {Corner.ChamferCornerType: "chamfer", Corner.MiterCornerType: "miter", Corner.BlendCornertype: "blend"}
    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    corner = corners.get(_read(lambda: feature.cornerType)) if parametric else None
    sets = _read(lambda: feature.edgeSets) if parametric else None
    result.update(corner_type=corner, inputs_at_feature_start=before_feature)
    _fill_edge_feature(result, sets, _read(lambda: feature.faces),
                       lambda edge_set, index: _chamfer_set(edge_set, design, document_id, index, before_feature),
                       design, document_id)


def _inspect_shell(result, feature, design, document_id, timeline_item):
    from adsk.fusion import ShellTypes as Type

    types = {Type.SharpOffsetShellType: "sharp", Type.RoundedOffsetShellType: "rounded"}
    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    inputs = _read(lambda: feature.inputEntities) if before_feature else None
    faces = _read(lambda: feature.faces)
    original_inputs = {"total": _read(lambda: inputs.count), "items": []}
    generated_faces = {"total": _read(lambda: faces.count), "items": []}
    result.update(shell_type=types.get(_read(lambda: feature.shellType)) if parametric else None,
                  is_tangent_chain=_bool(_read(lambda: feature.isTangentChain)) if parametric else None,
                  inside_thickness=_nonnegative_length(_read(lambda: feature.insideThickness)) if parametric else None,
                  outside_thickness=_nonnegative_length(_read(lambda: feature.outsideThickness)) if parametric else None,
                  inputs_at_feature_start=before_feature, inputs=original_inputs, generated_faces=generated_faces)
    budget = ResultBudget(result)
    _fill_indexed_entities(inputs, original_inputs, budget,
                           lambda entity: _entity_summary(design, document_id, entity, ("BRepFace", "BRepBody")))
    _fill_indexed_entities(faces, generated_faces, budget,
                           lambda entity: _entity_summary(design, document_id, entity, ("BRepFace",)))


def _pattern_quantity(parameter):
    setting = _parameter(parameter, "count")
    if setting is not None and setting["value"] is not None:
        value = setting["value"]
        setting["value"] = int(value) if value >= 1 and value == int(value) else None
    return setting


def _replication_input(design, document_id, entity):
    from adsk.fusion import Feature

    kind = _type(entity)
    if kind and (kind in REPLICATION_INPUT_TYPES or _read(lambda: Feature.cast(entity)) is not None):
        return _named_entity(design, document_id, entity, kind)
    return None


def _pattern_direction(feature, design, document_id, suffix):
    return {"quantity": _pattern_quantity(_read(lambda: getattr(feature, f"quantity{suffix}"))),
            "distance": _parameter(_read(lambda: getattr(feature, f"distance{suffix}")), "mm"),
            "symmetric": _bool(_read(lambda: getattr(feature, f"isSymmetricInDirection{suffix}"))),
            "entity": _entity_summary(design, document_id, _read(lambda: getattr(feature, f"direction{suffix}Entity")),
                                      PATTERN_DIRECTION_TYPES)}


def _pattern_axis(feature, design, document_id):
    from adsk.fusion import SketchCurve

    entity = _read(lambda: feature.axis)
    kind = _type(entity)
    if kind and (kind in ("BRepEdge", "BRepFace", "ConstructionAxis")
                 or _read(lambda: SketchCurve.cast(entity)) is not None):
        return _named_entity(design, document_id, entity, kind)
    return None


def _pattern_suppressed_count(elements, position_count):
    if position_count is None or position_count > MAX_PATTERN_SUPPRESSION_POSITIONS:
        return None
    # Fusion can retain suppressed IDs for positions removed by a quantity change.
    suppressed = 0
    for index in range(position_count):
        flag = _bool(_read(lambda: elements.item(index).isSuppressed))
        if flag is None:
            return None
        suppressed += flag
    return suppressed


def _inspect_pattern(result, feature, design, document_id, timeline_item, *, rectangular):
    from adsk.fusion import PatternDistanceType as Distance, PatternEntityTypes as Entity

    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    inputs = _read(lambda: feature.inputEntities) if before_feature else None
    originals = {"total": _read(lambda: inputs.count), "items": []}
    elements = _read(lambda: feature.patternElements)
    position_count = _read(lambda: elements.count)
    if type(position_count) is not int or position_count < 0:
        position_count = None
    types = {Entity.FacesPatternType: "faces", Entity.FeaturesPatternType: "features",
             Entity.BodiesPatternType: "bodies", Entity.OccurrencesPatternType: "occurrences"}
    construction_type = getattr(Entity, "ConstructionGeometryPatternType", None)
    if construction_type is not None:
        types[construction_type] = "construction_geometry"
    result.update(input_kind=types.get(_read(lambda: feature.patternEntityType)) if parametric else None,
                  inputs_at_feature_start=before_feature, inputs=originals, position_count=position_count,
                  suppressed_position_count=_pattern_suppressed_count(elements, position_count) if parametric else None)
    if rectangular:
        distance_modes = {Distance.ExtentPatternDistanceType: "extent", Distance.SpacingPatternDistanceType: "spacing"}
        result.update(distance_mode=distance_modes.get(_read(lambda: feature.patternDistanceType)) if parametric else None,
                      direction_one=_pattern_direction(feature, design, document_id, "One") if parametric else None,
                      direction_two=_pattern_direction(feature, design, document_id, "Two") if parametric else None)
    else:
        result.update(quantity=_pattern_quantity(_read(lambda: feature.quantity)) if parametric else None,
                      total_angle=_parameter(_read(lambda: feature.totalAngle), "deg") if parametric else None,
                      symmetric=_bool(_read(lambda: feature.isSymmetric)) if parametric else None,
                      axis=_pattern_axis(feature, design, document_id) if parametric else None)
    _fill_indexed_entities(inputs, originals, ResultBudget(result),
                           lambda entity: _replication_input(design, document_id, entity))


def _inspect_mirror(result, feature, design, document_id, timeline_item):
    originals = {"total": None, "items": []}
    result.update(plane=None, combine_requested=None, inputs=originals)
    if result["parametric"] is not True:
        return
    result.update(plane=_entity_summary(design, document_id, _read(lambda: feature.mirrorPlane),
                                        ("ConstructionPlane", "BRepFace")),
                  combine_requested=_bool(_read(lambda: feature.isCombine)))
    before_feature = _at_feature_start(design, timeline_item)
    inputs = _read(lambda: feature.inputEntities)
    count = _read(lambda: inputs.count)
    if type(count) is not int or count < 0:
        return
    originals["total"] = count

    def read_input(entity):
        if before_feature:
            return _replication_input(design, document_id, entity)
        # Fusion also exposes original occurrence inputs after computing the mirror.
        return _entity_summary(design, document_id, entity, ("Occurrence",))

    _fill_indexed_entities(inputs, originals, ResultBudget(result), read_input)
    if not before_feature and not originals["items"]:
        originals["total"] = None


def _inspect_combine(result, feature, design, document_id, timeline_item):
    tools = {"total": None, "items": []}
    result.update(operation=None, keep_tools=None, new_component=None, inputs_at_feature_start=False,
                  target_body=None, tool_bodies=tools)
    if result["parametric"] is not True:
        return

    operation = _feature_operation(feature)
    result.update(operation=operation if operation in ("join", "cut", "intersect") else None,
                  keep_tools=_bool(_read(lambda: feature.isKeepToolBodies)),
                  new_component=_bool(_read(lambda: feature.isNewComponent)))
    if not _at_feature_start(design, timeline_item):
        return

    result["inputs_at_feature_start"] = True
    result["target_body"] = _entity_summary(design, document_id, _read(lambda: feature.targetBody), ("BRepBody",))
    _fill_body_inputs(result, tools, _read(lambda: feature.toolBodies), design, document_id)


def _fill_body_inputs(result, inputs, collection, design, document_id):
    count = _read(lambda: collection.count)
    if type(count) is int and count >= 0:
        inputs["total"] = count
        _fill_indexed_entities(collection, inputs, ResultBudget(result),
                               lambda body: _entity_summary(design, document_id, body, ("BRepBody",)))


def _inspect_split_body(result, feature, design, document_id, timeline_item):
    from adsk.fusion import SketchCurve

    bodies = {"total": None, "items": []}
    result.update(extend_splitting_tool=None, inputs_at_feature_start=False, splitting_tool=None, split_bodies=bodies)
    if result["parametric"] is not True:
        return

    result["extend_splitting_tool"] = _bool(_read(lambda: feature.isSplittingToolExtended))
    if not _at_feature_start(design, timeline_item):
        return

    result["inputs_at_feature_start"] = True
    tool = _read(lambda: feature.splittingTool)
    kind = _type(tool)
    if kind in ("BRepBody", "BRepFace", "ConstructionPlane", "Profile") or (
            kind and _read(lambda: SketchCurve.cast(tool)) is not None):
        summary = _source_entity(tool, design, document_id, kind)
        summary["is_solid"] = _bool(_read(lambda: tool.isSolid)) if kind == "BRepBody" else None
        result["splitting_tool"] = summary
    _fill_body_inputs(result, bodies, _read(lambda: feature.splitBodies), design, document_id)


def _hole_extent(definition, design, document_id):
    from adsk.fusion import ExtentDirections as Direction

    kind = _type(definition)
    if kind == "DistanceExtentDefinition":
        return {"kind": "distance", "distance": _parameter(_read(lambda: definition.distance), "mm")}
    if kind == "AllExtentDefinition":
        direction = _read(lambda: definition.direction)
        positive = {Direction.PositiveExtentDirection: True, Direction.NegativeExtentDirection: False}.get(direction)
        return {"kind": "through_all", "positive_direction": positive}
    if kind == "ThroughAllExtentDefinition":
        return {"kind": "through_all", "positive_direction": _bool(_read(lambda: definition.isPositiveDirection))}
    if kind == "OneSideToExtentDefinition":
        target = _entity_summary(design, document_id, _read(lambda: definition.toEntity), LEGACY_TO_OBJECT_TARGETS)
        return {"kind": "to_object", "target": target, "match_shape": _bool(_read(lambda: definition.matchShape))}
    return {"kind": "unsupported", "type": kind} if kind else None


def _thread_settings(definition, thread):
    full_length = _bool(_read(lambda: thread.isFullLength))
    return {"standard": _text(_read(lambda: definition.threadType)),
            "designation": _text(_read(lambda: definition.threadDesignation)),
            "thread_class": _text(_read(lambda: definition.threadClass)),
            "right_handed": _bool(_read(lambda: definition.isRightHanded)),
            "tapered": _bool(_read(lambda: definition.isTapered)),
            "modeled": _bool(_read(lambda: thread.isModeled)), "full_length": full_length,
            "length": _parameter(_read(lambda: thread.threadLength), "mm") if full_length is False else None,
            "offset": _parameter(_read(lambda: thread.threadOffset), "mm") if full_length is False else None}


def _hole_thread(feature):
    definition = _read(lambda: feature.tappedHoleInfo)
    companion = _read(lambda: feature.thread)
    return _thread_settings(definition, companion) if definition is not None or companion is not None else None


def _inspect_thread(result, feature, design, document_id, timeline_item):
    from adsk.fusion import ThreadLocations

    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    hole = _read(lambda: feature.hole, UNREADABLE)
    from_hole = None if hole is UNREADABLE else hole is not None
    inputs = _read(lambda: feature.inputCylindricalFaces) if before_feature and from_hole is not True else None
    definition = _read(lambda: feature.threadInfo)
    thread = _thread_settings(definition, feature)
    pitch = _read(lambda: definition.threadPitch)
    pitch_mm = pitch * 10 if type(pitch) in (int, float) else None
    reference_end = None
    if thread["full_length"] is False and from_hole is False:
        locations = {ThreadLocations.LowEndThreadLocation: "low", ThreadLocations.HighEndThreadLocation: "high"}
        reference_end = locations.get(_read(lambda: feature.threadLocation))
    thread.update(nominal_size=_text(_read(lambda: definition.threadSize)),
                  internal=_bool(_read(lambda: definition.isInternal)),
                  pitch_mm=pitch_mm if pitch_mm is not None and isfinite(pitch_mm) and pitch_mm > 0 else None,
                  reference_end=reference_end)

    result.update(thread=thread, from_tapped_hole=from_hole, inputs_at_feature_start=before_feature)
    _fill_feature_geometry(result, feature, design, document_id, "input_cylindrical_faces", inputs,
                           lambda face: _entity_summary(design, document_id, face, ("BRepFace",)))


def _inspect_thicken(result, feature, design, document_id, timeline_item):
    from adsk.fusion import ThickenTypes

    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    result.update(thickness=None, is_symmetric=None, operation=None, is_tangent_chain=None, corner_type=None,
                  inputs_at_feature_start=before_feature)
    if parametric:
        corners = {ThickenTypes.SharpThickenType: "sharp", ThickenTypes.RoundedThickenType: "rounded"}
        result.update(thickness=_parameter(_read(lambda: feature.thickness), "mm"),
                      is_symmetric=_bool(_read(lambda: feature.isSymmetric)),
                      operation=_feature_operation(feature),
                      is_tangent_chain=_bool(_read(lambda: feature.isChainSelection)),
                      corner_type=corners.get(_read(lambda: feature.thickenType)))
    inputs = _read(lambda: feature.inputFaces) if before_feature else None
    _fill_feature_geometry(result, feature, design, document_id, "inputs", inputs,
                           lambda entity: _entity_summary(design, document_id, entity, ("BRepFace", "BRepBody")))


def _inspect_draft(result, feature, design, document_id, timeline_item):
    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    result.update(definition=None, pull_reference=None, is_direction_flipped=None, is_tangent_chain=None,
                  inputs_at_feature_start=before_feature)
    if parametric:
        definition = _read(lambda: feature.draftDefinition)
        pull_reference = _read(lambda: feature.plane)
        result.update(definition=_angle_extent(definition, _type(definition)),
                      pull_reference=_entity_summary(design, document_id, pull_reference, START_TARGETS),
                      is_direction_flipped=_bool(_read(lambda: feature.isDirectionFlipped)),
                      is_tangent_chain=_bool(_read(lambda: feature.isTangentChain)))
    inputs = _read(lambda: feature.inputFaces) if before_feature else None
    _fill_feature_geometry(result, feature, design, document_id, "inputs", inputs,
                           lambda face: _entity_summary(design, document_id, face, ("BRepFace",)))


def _inspect_rib_or_web(result, feature, design, document_id, timeline_item):
    from adsk import fusion

    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    result.update(thickness=None, is_symmetric=None, is_direction_flipped=None, extent_type=None, depth=None,
                  inputs_at_feature_start=before_feature)
    if result["type"] == "WebFeature":
        result["extend_curves"] = _bool(_read(lambda: feature.isExtended)) if parametric else None
    if parametric:
        native_extents = _read(lambda: fusion.RibWebExtentTypes)
        extent_type = None
        if native_extents is not None:
            extents = {native_extents.DistanceRibWebExtentType: "distance", native_extents.ToNextRibWebExtentType: "to_next"}
            extent_type = _read(lambda: extents.get(feature.extentType))
        result.update(thickness=_parameter(_read(lambda: feature.thickness), "mm"),
                      is_symmetric=_bool(_read(lambda: feature.isSymmetric)),
                      is_direction_flipped=_bool(_read(lambda: feature.isFlipped)),
                      extent_type=extent_type,
                      depth=_parameter(_read(lambda: feature.depth), "mm") if extent_type == "distance" else None)

    def read_curve(entity):
        kind = _type(entity)
        if kind and _read(lambda: fusion.SketchCurve.cast(entity)) is not None:
            return _source_entity(entity, design, document_id, kind)
        return None

    curves = _read(lambda: feature.curves) if before_feature else None
    _fill_feature_geometry(result, feature, design, document_id, "profile_curves", curves, read_curve)


def _inspect_offset_faces(result, feature, design, document_id, timeline_item):
    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    result.update(distance=_parameter(_read(lambda: feature.distance), "mm") if parametric else None,
                  inputs_at_feature_start=before_feature)
    inputs = _read(lambda: feature.inputFaces) if before_feature else None
    _fill_feature_geometry(result, feature, design, document_id, "inputs", inputs,
                           lambda face: _entity_summary(design, document_id, face, ("BRepFace",)))


def _inspect_scale(result, feature, design, document_id, timeline_item):
    parametric = result["parametric"] is True
    before_feature = parametric and _at_feature_start(design, timeline_item)
    uniform = _bool(_read(lambda: feature.isUniform)) if parametric else None
    pivot = _read(lambda: feature.point) if before_feature else None
    result.update(is_uniform=uniform, scale_factor=None, x_scale=None, y_scale=None, z_scale=None,
                  inputs_at_feature_start=before_feature,
                  pivot=_entity_summary(design, document_id, pivot, ("ConstructionPoint", "BRepVertex", "SketchPoint")))
    if uniform is True:
        result["scale_factor"] = _parameter(_read(lambda: feature.scaleFactor), "ratio")
    elif uniform is False:
        result.update(x_scale=_parameter(_read(lambda: feature.xScale), "ratio"),
                      y_scale=_parameter(_read(lambda: feature.yScale), "ratio"),
                      z_scale=_parameter(_read(lambda: feature.zScale), "ratio"))
    inputs = _read(lambda: feature.inputEntities) if before_feature else None
    _fill_feature_geometry(result, feature, design, document_id, "inputs", inputs,
                           lambda entity: _entity_summary(design, document_id, entity, ("BRepBody", "Sketch", "TSplineBody")))


def _inspect_pipe(result, feature, design, document_id, timeline_item):
    from adsk.fusion import PipeSectionTypes as Section

    before_feature = _at_feature_start(design, timeline_item)
    path = _read(lambda: feature.path) if before_feature else None
    path_summary = _ordered_path_summary(path)
    hollow = _bool(_read(lambda: feature.isHollow))
    sections = {Section.CircularPipeSectionType: "circular", Section.SquarePipeSectionType: "square",
                Section.TriangularPipeSectionType: "triangular"}
    result.update(operation=_feature_operation(feature), section_type=sections.get(_read(lambda: feature.sectionType)),
                  section_size=_parameter(_read(lambda: feature.sectionSize), "mm"), is_hollow=hollow,
                  wall_thickness=_parameter(_read(lambda: feature.sectionThickness), "mm") if hollow is True else None,
                  distance_one=_path_fraction(_read(lambda: feature.distanceOne)),
                  distance_two=_path_fraction(_read(lambda: feature.distanceTwo))
                  if path_summary is None or path_summary["closed"] is not False else None,
                  inputs_at_feature_start=before_feature, path=path_summary)
    if path_summary is not None:
        _fill_indexed_entities(path, path_summary, ResultBudget(result),
                               lambda segment: _ordered_path_segment(segment, design, document_id))


def _inspect_hole(result, feature, design, document_id):
    from adsk.fusion import HoleTapTypes as Tap, HoleTypes as Type

    result.update(hole_kind=None, tap_kind=None, diameter_parameter=None, tip_angle=None, counterbore=None,
                  countersink=None, extent=None, position_definition=None, thread=None)
    if result["parametric"] is not True:
        return
    kinds = {Type.SimpleHoleType: "simple", Type.CounterboreHoleType: "counterbore", Type.CountersinkHoleType: "countersink"}
    tap_kinds = {Tap.SimpleHoleTapType: "simple", Tap.ClearanceHoleTapType: "clearance", Tap.TappedHoleTapType: "tapped",
                 Tap.TaperTappedHoleTapType: "taper_tapped"}
    kind = kinds.get(_read(lambda: feature.holeType))
    tap_kind = tap_kinds.get(_read(lambda: feature.holeTapType))
    position = _read(lambda: feature.holePositionDefinition)
    position_type = _type(position)
    if position_type:
        count = None
        if position_type == "SketchPointsHolePositionDefinition":
            count = _read(lambda: position.sketchPoints.count)
        elif position_type == "SketchPointHolePositionDefinition" and _type(_read(lambda: position.sketchPoint)) == "SketchPoint":
            count = 1
        result["position_definition"] = {"type": position_type, "sketch_point_count": count}
    result.update(hole_kind=kind, tap_kind=tap_kind,
                  diameter_parameter=_parameter(_read(lambda: feature.holeDiameter), "mm"),
                  tip_angle=_parameter(_read(lambda: feature.tipAngle), "deg"),
                  extent=_hole_extent(_read(lambda: feature.extentDefinition), design, document_id))
    if kind == "counterbore":
        result["counterbore"] = {"diameter": _parameter(_read(lambda: feature.counterboreDiameter), "mm"),
                                 "depth": _parameter(_read(lambda: feature.counterboreDepth), "mm")}
    elif kind == "countersink":
        result["countersink"] = {"diameter": _parameter(_read(lambda: feature.countersinkDiameter), "mm"),
                                 "angle": _parameter(_read(lambda: feature.countersinkAngle), "deg")}
    if tap_kind in ("tapped", "taper_tapped"):
        result["thread"] = _hole_thread(feature)


def inspect_feature(doc, document_id, token):
    from adsk.fusion import FeatureHealthStates as Health

    design = doc.design
    feature = resolve_entity(design, token)
    feature_type = _read(lambda: feature.objectType)
    if feature_type not in SUPPORTED_FEATURE_TYPES:
        raise InspectionError("expected_supported_feature")
    native = _read(lambda: feature.nativeObject)
    if native is not None:
        feature = native
    parametric = _bool(_read(lambda: feature.isParametric))
    if feature_type == PIPE_TYPE and parametric is not True:
        raise InspectionError("expected_supported_feature")
    component = _read(lambda: feature.parentComponent)
    if _read(lambda: component.parentDesign) != design:
        raise InspectionError("expected_feature_owned_by_target_design")

    health_states = {Health.HealthyFeatureHealthState: "healthy", Health.WarningFeatureHealthState: "warning",
                     Health.ErrorFeatureHealthState: "error", Health.SuppressedFeatureHealthState: "suppressed",
                     Health.RolledBackFeatureHealthState: "rolled_back"}
    health = health_states.get(_read(lambda: feature.healthState), "unknown")
    timeline_item = _read(lambda: feature.timelineObject) if parametric is True else None
    if _read(lambda: timeline_item.isSuppressed) is True:
        health = "suppressed"
    elif _read(lambda: timeline_item.isRolledBack) is True:
        health = "rolled_back"
    result = {"document_id": document_id, "document_name": _text(doc.name), "type": feature_type.split("::")[-1],
              "name": _text(_read(lambda: feature.name)), "component_name": _text(_read(lambda: component.name)),
              "parametric": parametric, "health": health,
              "message": _text(_read(lambda: feature.errorOrWarningMessage)) if health in ("warning", "error") else None}
    if feature_type == EXTRUDE_TYPE:
        _inspect_extrusion(result, feature, design, document_id)
    elif feature_type == REVOLVE_TYPE:
        _inspect_revolve(result, feature, design, document_id)
    elif feature_type == SWEEP_TYPE:
        _inspect_sweep(result, feature, design, document_id, component)
    elif feature_type == LOFT_TYPE:
        _inspect_loft(result, feature, design, document_id)
    elif feature_type == FILLET_TYPE:
        _inspect_fillet(result, feature, design, document_id, timeline_item)
    elif feature_type == CHAMFER_TYPE:
        _inspect_chamfer(result, feature, design, document_id, timeline_item)
    elif feature_type == SHELL_TYPE:
        _inspect_shell(result, feature, design, document_id, timeline_item)
    elif feature_type == MIRROR_TYPE:
        _inspect_mirror(result, feature, design, document_id, timeline_item)
    elif feature_type == COMBINE_TYPE:
        _inspect_combine(result, feature, design, document_id, timeline_item)
    elif feature_type == SPLIT_BODY_TYPE:
        _inspect_split_body(result, feature, design, document_id, timeline_item)
    elif feature_type == THREAD_TYPE:
        _inspect_thread(result, feature, design, document_id, timeline_item)
    elif feature_type == THICKEN_TYPE:
        _inspect_thicken(result, feature, design, document_id, timeline_item)
    elif feature_type == DRAFT_TYPE:
        _inspect_draft(result, feature, design, document_id, timeline_item)
    elif feature_type in (RIB_TYPE, WEB_TYPE):
        _inspect_rib_or_web(result, feature, design, document_id, timeline_item)
    elif feature_type == OFFSET_FACES_TYPE:
        _inspect_offset_faces(result, feature, design, document_id, timeline_item)
    elif feature_type == SCALE_TYPE:
        _inspect_scale(result, feature, design, document_id, timeline_item)
    elif feature_type == PIPE_TYPE:
        _inspect_pipe(result, feature, design, document_id, timeline_item)
    elif feature_type in PATTERN_TYPES:
        _inspect_pattern(result, feature, design, document_id, timeline_item,
                         rectangular=feature_type == RECTANGULAR_PATTERN_TYPE)
    else:
        _inspect_hole(result, feature, design, document_id)
    return result

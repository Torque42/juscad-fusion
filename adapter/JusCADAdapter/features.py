"""Read recorded parametric extrusion settings without changing Fusion state."""

from math import degrees, isfinite

from .inspection import InspectionError, READ_ERRORS, exact_entity_ref, resolve_entity
from .result_budget import ResultBudget, json_size


EXTRUDE_TYPE = "adsk::fusion::ExtrudeFeature"
MAX_REF_BYTES = 3072
MAX_TEXT = 256
MAX_PARAMETER_TEXT = 160
MAX_PROFILES = 100
PROFILE_TYPES = ("Profile", "BRepFace")
START_TARGETS = ("ConstructionPlane", "BRepFace")
END_TARGETS = (*START_TARGETS, "Profile", "BRepBody", "BRepVertex")


def _read(get):
    try:
        return get()
    except READ_ERRORS:
        return None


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
        converted = degrees(raw) if unit == "deg" else raw * 10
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
    return {"type": kind, "name": _text(_read(lambda: entity.name)),
            "ref": bounded_ref(design, document_id, entity)}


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


def inspect_feature(doc, document_id, token):
    from adsk.fusion import FeatureExtentTypes as Mode, FeatureHealthStates as Health, FeatureOperations as Operation

    design = doc.design
    feature = resolve_entity(design, token)
    if _read(lambda: feature.objectType) != EXTRUDE_TYPE:
        raise InspectionError("expected_supported_feature")
    native = _read(lambda: feature.nativeObject)
    if native is not None:
        feature = native
    component = _read(lambda: feature.parentComponent)
    if _read(lambda: component.parentDesign) != design:
        raise InspectionError("expected_feature_owned_by_target_design")

    operations = {Operation.NewBodyFeatureOperation: "new_body", Operation.NewComponentFeatureOperation: "new_component",
                  Operation.JoinFeatureOperation: "join", Operation.CutFeatureOperation: "cut",
                  Operation.IntersectFeatureOperation: "intersect"}
    health_states = {Health.HealthyFeatureHealthState: "healthy", Health.WarningFeatureHealthState: "warning",
                     Health.ErrorFeatureHealthState: "error", Health.SuppressedFeatureHealthState: "suppressed",
                     Health.RolledBackFeatureHealthState: "rolled_back"}
    modes = {Mode.OneSideFeatureExtentType: "one_sided", Mode.TwoSidesFeatureExtentType: "two_sided",
             Mode.SymmetricFeatureExtentType: "symmetric"}
    health = health_states.get(_read(lambda: feature.healthState), "unknown")
    parametric = _bool(_read(lambda: feature.isParametric))
    if parametric is True:
        timeline_item = _read(lambda: feature.timelineObject)
        if _read(lambda: timeline_item.isSuppressed) is True:
            health = "suppressed"
        elif _read(lambda: timeline_item.isRolledBack) is True:
            health = "rolled_back"
    result = {"document_id": document_id, "document_name": _text(doc.name), "type": "ExtrudeFeature",
              "name": _text(_read(lambda: feature.name)), "component_name": _text(_read(lambda: component.name)),
              "operation": operations.get(_read(lambda: feature.operation)), "is_solid": _bool(_read(lambda: feature.isSolid)),
              "parametric": parametric, "health": health,
              "message": _text(_read(lambda: feature.errorOrWarningMessage)) if health in ("warning", "error") else None,
              "profiles": {"total": None, "items": []}, "start": None, "extent_mode": None,
              "extent_one": None, "extent_two": None, "taper_one": None, "taper_two": None}
    if parametric is True:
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
    return result

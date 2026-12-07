"""Read Fusion's recorded sketch constraint status without solving or activating a design."""

from math import degrees, isfinite

from .body_topology import point_mm
from .inspection import InspectionError, READ_ERRORS, exact_entity_ref, resolve_entity
from .result_budget import ResultBudget


SKETCH_FILTERS = ("all", "underconstrained")
PAGE_SIZE = 100
STATES = ("fully_constrained", "underconstrained", "empty", "deferred", "inactive", "unverified")
ENTITY_STATES = ("fully_constrained", "underconstrained", "unverified")
MAX_METADATA_LENGTH = 512
RELATIONSHIP_LIST_BYTES = 3 * 1024
RELATIONSHIP_LIST_ITEMS = 32
DIMENSION_TEXT_LENGTH = 160
DISTANCE_DIMENSIONS = {
    "SketchConcentricCircleDimension", "SketchDiameterDimension", "SketchDistanceBetweenLineAndPlanarSurfaceDimension",
    "SketchDistanceBetweenPointAndSurfaceDimension", "SketchEllipseMajorRadiusDimension", "SketchEllipseMinorRadiusDimension",
    "SketchLinearDiameterDimension", "SketchLinearDimension", "SketchOffsetCurvesDimension", "SketchOffsetDimension",
    "SketchRadialDimension", "SketchTangentDistanceDimension",
}
POINT_ROLES = (("start", "startSketchPoint"), ("end", "endSketchPoint"), ("center", "centerSketchPoint"))


def _read(get):
    try:
        return get()
    except READ_ERRORS:
        return None


def _bool_or_none(value):
    return value if type(value) is bool else None


def _is_empty(sketch):
    curves = _read(lambda: sketch.sketchCurves.count)
    if curves:
        return False
    texts = _read(lambda: sketch.sketchTexts.count)
    if texts:
        return False
    points = _read(lambda: sketch.sketchPoints.count)
    if points is not None and points > 1:
        return False
    if None in (curves, texts, points):
        return None
    if points == 0:
        return True
    first = _read(lambda: sketch.sketchPoints.item(0))
    origin = _read(lambda: sketch.originPoint)
    if first is not None and origin is not None:
        return _read(lambda: first == origin)
    return None


def _constraint_status(sketch, health, deferred):
    if health in ("suppressed", "rolled_back"):
        return "inactive"
    if deferred is True:
        return "deferred"
    if deferred is not False or health in ("error", "unknown"):
        return "unverified"
    empty = _is_empty(sketch)
    if empty is not False:
        return "empty" if empty is True else "unverified"
    constrained = _read(lambda: sketch.isFullyConstrained)
    if type(constrained) is bool:
        return "fully_constrained" if constrained else "underconstrained"
    return "unverified"


def _entry(sketch, component, status, health):
    metadata = {"name": _read(lambda: sketch.name), "component_name": _read(lambda: component.name),
                "message": _read(lambda: sketch.errorOrWarningMessage) if health in ("warning", "error") else None}
    truncated = any(isinstance(value, str) and len(value) > MAX_METADATA_LENGTH for value in metadata.values())
    row = {key: value[:MAX_METADATA_LENGTH] if isinstance(value, str) else None for key, value in metadata.items()}
    return {**row, "constraint_status": status, "health": health, "metadata_truncated": truncated}


def _timeline_status(design):
    timeline = design.timeline
    marker, count = timeline.markerPosition, timeline.count
    if not 0 <= marker <= count:
        return "unavailable"
    return "rolled_back" if marker < count else "at_end"


def _health_labels(design):
    from adsk.fusion import DesignTypes, FeatureHealthStates as State

    if design.designType == DesignTypes.DirectDesignType:
        # Fusion exposes the constraint flag in direct mode, but rejects the health read.
        return None
    return {State.HealthyFeatureHealthState: "healthy", State.WarningFeatureHealthState: "warning",
            State.ErrorFeatureHealthState: "error", State.SuppressedFeatureHealthState: "suppressed",
            State.RolledBackFeatureHealthState: "rolled_back"}


def _health(sketch, labels):
    return "no_timeline" if labels is None else labels.get(_read(lambda: sketch.healthState), "unknown")


def _fit_page(result, rows, matched, offset, *, drop_large_ref=False):
    # Reserve room for the largest possible continuation before fitting any rows.
    result["next_offset"] = max(1000, matched)
    entries = result["entries"]
    budget = ResultBudget(result)
    for row in rows:
        if budget.append(entries, row):
            continue
        if not entries and drop_large_ref:
            row["ref"] = None
            if budget.append(entries, row):
                continue
        break
    end = offset + len(entries)
    if end < matched and not entries:
        raise ValueError("Required sketch metadata exceeds the tool result budget")
    result["next_offset"] = end if end < matched else None
    return result


def list_sketches(doc, view, offset, document_id, *, include_refs=False):
    design = doc.design
    labels = _health_labels(design)
    timeline_status = "no_timeline" if labels is None else _read(lambda: _timeline_status(design)) or "unavailable"
    components = design.allComponents
    counts = dict.fromkeys(STATES, 0)
    result = {"document_name": doc.name, "filter": view, "counts": counts, "total": 0,
              "timeline_status": timeline_status,
              "unreadable_components": 0, "unreadable_sketches": 0, "entries": [], "next_offset": None}
    rows = []
    matched = 0
    for index in range(components.count):
        component = _read(lambda: components.item(index))
        owner = _read(lambda: component.parentDesign)
        if owner is None:
            result["unreadable_components"] += 1
            continue
        if owner != design:
            continue
        sketches = _read(lambda: component.sketches)
        count = _read(lambda: sketches.count)
        if count is None:
            result["unreadable_components"] += 1
            continue
        for sketch_index in range(count):
            sketch = _read(lambda: sketches.item(sketch_index))
            if sketch is None:
                result["unreadable_sketches"] += 1
                continue
            health = _health(sketch, labels)
            status = _constraint_status(sketch, health, _read(lambda: sketch.isComputeDeferred))
            counts[status] += 1
            if view == "all" or status == view:
                if matched >= offset and len(rows) < PAGE_SIZE:
                    row = _entry(sketch, component, status, health)
                    if include_refs:
                        row["ref"] = exact_entity_ref(design, document_id, sketch)
                    rows.append(row)
                matched += 1

    result["total"] = sum(counts.values())
    return _fit_page(result, rows, matched, offset, drop_large_ref=include_refs)


def _entity_entry(entity, index, kind, status):
    name = _read(lambda: entity.objectType.split("::")[-1])
    row = {"index": index, "kind": kind, "type": name, "constraint_status": status,
           "fixed": _bool_or_none(_read(lambda: entity.isFixed)),
           "linked": _bool_or_none(_read(lambda: entity.isLinked)),
           "reference": _bool_or_none(_read(lambda: entity.isReference))}
    if kind == "point":
        return {**row, "position_mm": _read(lambda: point_mm(entity.geometry))}
    row.update(construction=_bool_or_none(_read(lambda: entity.isConstruction)),
               start_mm=_read(lambda: point_mm(entity.startSketchPoint.geometry)),
               end_mm=_read(lambda: point_mm(entity.endSketchPoint.geometry)), center_mm=None, radius_mm=None)
    row["center_mm"] = _read(lambda: point_mm(entity.centerSketchPoint.geometry))
    if name in ("SketchArc", "SketchCircle"):
        radius = _read(lambda: entity.radius * 10)
        if radius is not None and isfinite(radius) and radius > 0:
            row["radius_mm"] = radius
    return row


def _short_type(entity):
    return entity.objectType.split("::")[-1]


def _dimension_entry(item):
    kind = _short_type(item)
    driving = _bool_or_none(_read(lambda: item.isDriving))
    unit = "deg" if kind == "SketchAngularDimension" else "mm" if kind in DISTANCE_DIMENSIONS else None
    value = _read(lambda: item.value) if unit else None
    if value is not None:
        value = degrees(value) if unit == "deg" else value * 10
        if not isfinite(value):
            value = None
    parameter = _read(lambda: item.parameter)
    name = _read(lambda: parameter.name)
    expression = _read(lambda: parameter.expression)
    # Keep the exact parameter name usable, and never present a clipped expression as an exact one.
    truncated = any(isinstance(text, str) and len(text) > DIMENSION_TEXT_LENGTH for text in (name, expression))
    return {"type": kind, "driving": driving, "value": value, "unit": unit,
            "parameter_name": name if isinstance(name, str) and len(name) <= DIMENSION_TEXT_LENGTH else None,
            "expression": expression if isinstance(expression, str) and len(expression) <= DIMENSION_TEXT_LENGTH else None,
            "metadata_omitted": truncated}


def _attachment_list(collection, read_item):
    total = _read(lambda: collection.count)
    result = {"total": total, "items": []}
    if total is None:
        return result
    budget = ResultBudget(result, max_bytes=RELATIONSHIP_LIST_BYTES)
    for index in range(min(total, RELATIONSHIP_LIST_ITEMS)):
        item = _read(lambda: read_item(collection.item(index)))
        if item is not None and not budget.append(result["items"], item):
            break
    return result


def _attachments(entity):
    return {"constraints": _attachment_list(_read(lambda: entity.geometricConstraints), _short_type),
            "dimensions": _attachment_list(_read(lambda: entity.sketchDimensions), _dimension_entry)}


def _point_key(point):
    position = _read(lambda: point_mm(point.geometry))
    return tuple(position) if position is not None else None


def _is_shared(point):
    return point.connectedEntities.count > 1


def _point_identity(point, origin, points_by_position):
    implicit_origin = _bool_or_none(_read(lambda: point == origin)) if origin is not None else None
    key = _point_key(point)
    index = next((index for index, candidate in points_by_position.get(key, ())
                  if _read(lambda: candidate == point) is True), None)

    return {"point_index": index, "implicit_origin": implicit_origin, "shared": _read(lambda: _is_shared(point))}


def _with_relationships(row, entity, origin, points_by_position):
    relationships = _attachments(entity)
    if row["kind"] == "curve":
        points = []
        for role, property_name in POINT_ROLES:
            point = _read(lambda: getattr(entity, property_name))
            if point is not None:
                points.append({"role": role, **_point_identity(point, origin, points_by_position), **_attachments(point)})
        relationships["points"] = points
    else:
        relationships["shared"] = _read(lambda: _is_shared(entity))
    return {**row, "relationships": relationships}


def list_sketch_entities(doc, document_id, token, view, offset, *, include_relationships=False):
    design = doc.design
    sketch = resolve_entity(design, token)
    if sketch.objectType != "adsk::fusion::Sketch":
        raise InspectionError("expected_sketch")
    native = _read(lambda: sketch.nativeObject)
    if native is not None:
        sketch = native
    component = _read(lambda: sketch.parentComponent)
    if _read(lambda: component.parentDesign) != design:
        raise InspectionError("expected_sketch_owned_by_target_design")

    health = _health(sketch, _health_labels(design))
    deferred = _bool_or_none(_read(lambda: sketch.isComputeDeferred))
    sketch_status = _constraint_status(sketch, health, deferred)
    counts = dict.fromkeys(ENTITY_STATES, 0)
    result = {"document_id": document_id, "document_name": doc.name, "filter": view, "coordinate_frame": "sketch_local",
              "sketch": _entry(sketch, component, sketch_status, health), "compute_deferred": deferred,
              "text_count": _read(lambda: sketch.sketchTexts.count),
              "counts": counts, "total": 0, "unavailable_collections": [], "unreadable_entities": 0,
              "entries": [], "next_offset": None}
    rows = []
    points_by_position = {}
    matched = 0
    origin = _read(lambda: sketch.originPoint)
    allow_status = sketch_status in ("fully_constrained", "underconstrained")
    for kind, collection in (("curve", _read(lambda: sketch.sketchCurves)), ("point", _read(lambda: sketch.sketchPoints))):
        count = _read(lambda: collection.count)
        if count is None or (kind == "point" and count and origin is None):
            result["unavailable_collections"].append(kind)
            continue
        # The curve rows for this page are already known when the point scan starts.
        needed_positions = set()
        if include_relationships and kind == "point":
            needed_positions = {tuple(row[f"{role}_mm"]) for row, _ in rows for role, _ in POINT_ROLES
                                if row[f"{role}_mm"] is not None}
        for index in range(count):
            entity = _read(lambda: collection.item(index))
            is_origin = _read(lambda: entity == origin) if kind == "point" else False
            if entity is None or is_origin is None:
                result["unreadable_entities"] += 1
                continue
            if is_origin:
                continue
            if needed_positions and (key := _point_key(entity)) in needed_positions:
                # Coordinates narrow the search. Fusion object equality establishes identity.
                points_by_position.setdefault(key, []).append((index, entity))
            flag = _read(lambda: entity.isFullyConstrained) if allow_status else None
            status = "unverified"
            if type(flag) is bool:
                status = "fully_constrained" if flag else "underconstrained"
            counts[status] += 1
            if view == "all" or status == view:
                if matched >= offset and len(rows) < PAGE_SIZE:
                    row = _entity_entry(entity, index, kind, status)
                    rows.append((row, entity))
                matched += 1

    result["total"] = sum(counts.values())
    entries = (_with_relationships(row, entity, origin, points_by_position) if include_relationships else row
               for row, entity in rows)
    return _fit_page(result, entries, matched, offset)

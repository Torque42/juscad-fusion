"""Read Fusion's recorded sketch constraint status without solving or activating a design."""

from math import isfinite

from .body_topology import point_mm
from .inspection import InspectionError, READ_ERRORS, exact_entity_ref, resolve_entity
from .result_budget import ResultBudget


SKETCH_FILTERS = ("all", "underconstrained")
PAGE_SIZE = 100
STATES = ("fully_constrained", "underconstrained", "empty", "deferred", "inactive", "unverified")
ENTITY_STATES = ("fully_constrained", "underconstrained", "unverified")
MAX_METADATA_LENGTH = 512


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


def list_sketch_entities(doc, document_id, token, view, offset):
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
    matched = 0
    origin = _read(lambda: sketch.originPoint)
    allow_status = sketch_status in ("fully_constrained", "underconstrained")
    for kind, collection in (("curve", _read(lambda: sketch.sketchCurves)), ("point", _read(lambda: sketch.sketchPoints))):
        count = _read(lambda: collection.count)
        if count is None or (kind == "point" and count and origin is None):
            result["unavailable_collections"].append(kind)
            continue
        for index in range(count):
            entity = _read(lambda: collection.item(index))
            is_origin = _read(lambda: entity == origin) if kind == "point" else False
            if entity is None or is_origin is None:
                result["unreadable_entities"] += 1
                continue
            if is_origin:
                continue
            flag = _read(lambda: entity.isFullyConstrained) if allow_status else None
            status = "unverified"
            if type(flag) is bool:
                status = "fully_constrained" if flag else "underconstrained"
            counts[status] += 1
            if view == "all" or status == view:
                if matched >= offset and len(rows) < PAGE_SIZE:
                    rows.append(_entity_entry(entity, index, kind, status))
                matched += 1

    result["total"] = sum(counts.values())
    return _fit_page(result, rows, matched, offset)

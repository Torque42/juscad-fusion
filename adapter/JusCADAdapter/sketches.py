"""Read Fusion's recorded sketch constraint status without solving or activating a design."""

from .inspection import READ_ERRORS
from .result_budget import ResultBudget


SKETCH_FILTERS = ("all", "underconstrained")
PAGE_SIZE = 100
STATES = ("fully_constrained", "underconstrained", "empty", "deferred", "inactive", "unverified")
MAX_METADATA_LENGTH = 512


def _read(get):
    try:
        return get()
    except READ_ERRORS:
        return None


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


def _constraint_status(sketch, health):
    if health in ("suppressed", "rolled_back"):
        return "inactive"
    deferred = _read(lambda: sketch.isComputeDeferred)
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


def list_sketches(doc, view, offset):
    from adsk.fusion import DesignTypes, FeatureHealthStates as State

    labels = {State.HealthyFeatureHealthState: "healthy", State.WarningFeatureHealthState: "warning",
              State.ErrorFeatureHealthState: "error", State.SuppressedFeatureHealthState: "suppressed",
              State.RolledBackFeatureHealthState: "rolled_back"}
    design = doc.design
    direct = design.designType == DesignTypes.DirectDesignType
    timeline_status = "no_timeline" if direct else _read(lambda: _timeline_status(design)) or "unavailable"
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
            # Fusion exposes the constraint flag in direct mode, but rejects the health read.
            health = "no_timeline" if direct else labels.get(_read(lambda: sketch.healthState), "unknown")
            status = _constraint_status(sketch, health)
            counts[status] += 1
            if view == "all" or status == view:
                if matched >= offset and len(rows) < PAGE_SIZE:
                    rows.append(_entry(sketch, component, status, health))
                matched += 1

    result["total"] = sum(counts.values())
    # Reserve room for the largest possible continuation before fitting any rows.
    result["next_offset"] = max(1000, matched)
    budget = ResultBudget(result)
    for row in rows:
        if not budget.append(result["entries"], row):
            break
    end = offset + len(result["entries"])
    if end < matched and not result["entries"]:
        raise ValueError("Required sketch metadata exceeds the tool result budget")
    result["next_offset"] = end if end < matched else None
    return result

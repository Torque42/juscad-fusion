"""Inspect recorded timeline health without moving the marker or recomputing the design."""

from .features import EXTRUDE_TYPE, bounded_ref
from .inspection import READ_ERRORS
from .result_budget import MAX_BYTES, json_size


PAGE_SIZE = 100


def _read(get):
    try:
        return get()
    except READ_ERRORS:
        return None


def _page_row(item, index, child, health, design, document_id, feature_ref_types):
    entity = _read(lambda: item.entity)
    row = {"index": index, "group_index": child, "name": _read(lambda: item.name),
           "type": _read(lambda: entity.objectType), "health": health, "message": None}
    if health in ("warning", "error"):
        row["message"] = _read(lambda: item.errorOrWarningMessage)
    if document_id is not None and row["type"] in feature_ref_types:
        row["ref"] = bounded_ref(design, document_id, entity)
    return row


def _fit_first_row(row, budget):
    # A long diagnostic should not prevent the page from advancing. Preserve the
    # name and type whenever shortening the diagnostic is sufficient.
    row["truncated"] = True
    for key in ("message", "name", "type"):
        while row[key] and json_size(row) > budget:
            row[key] = row[key][:len(row[key]) // 2]
    size = json_size(row)
    if size > budget:
        raise ValueError("Required timeline metadata exceeds the result size limit")
    return size


def list_timeline(doc, view, offset, *, ref_document_id=None, feature_ref_types=(EXTRUDE_TYPE,)):
    from adsk.fusion import DesignTypes, FeatureHealthStates as State, TimelineGroup

    labels = {State.HealthyFeatureHealthState: "healthy", State.WarningFeatureHealthState: "warning",
              State.ErrorFeatureHealthState: "error", State.SuppressedFeatureHealthState: "suppressed",
              State.RolledBackFeatureHealthState: "rolled_back"}
    result = {"document_name": doc.name, "filter": view, "timeline_status": "available",
              "total": 0, "warnings": 0, "errors": 0, "unknown_health": 0, "unreadable_groups": 0,
              "entries": [], "next_offset": None}
    design = _read(lambda: doc.design)
    if _read(lambda: design.designType) == DesignTypes.DirectDesignType:
        result["timeline_status"] = "no_timeline"
        return result
    timeline = _read(lambda: design.timeline)
    count = _read(lambda: timeline.count)
    if count is None:
        result.update(timeline_status="unreadable", total=None)
        return result

    # Allow for five counts and the continuation to grow to 64-bit integers.
    budget = MAX_BYTES - json_size(result) - 160
    rows = result["entries"]
    matched = 0

    def visit(item, index, child):
        nonlocal matched, budget
        health = labels.get(_read(lambda: item.healthState), "unknown")
        result["total"] += 1
        if health == "warning":
            result["warnings"] += 1
        elif health == "error":
            result["errors"] += 1
        elif health == "unknown":
            result["unknown_health"] += 1
        if view == "issues" and health not in ("warning", "error"):
            return
        matched += 1
        if matched <= offset or result["next_offset"] is not None:
            return
        if len(rows) == PAGE_SIZE:
            result["next_offset"] = matched - 1
            return
        row = _page_row(item, index, child, health, design, ref_document_id, feature_ref_types)
        size = json_size(row) + bool(rows)
        if rows and size > budget:
            result["next_offset"] = matched - 1
            return
        if size > budget:
            size = _fit_first_row(row, budget)
        rows.append(row)
        budget -= size

    for index in range(count):
        item = _read(lambda: timeline.item(index))
        if _read(lambda: item.isGroup):
            # Collapsed groups occupy one timeline position. Their children's native indices
            # are -1, so retain the enclosing position and the offset within the group.
            group = _read(lambda: TimelineGroup.cast(item))
            children = _read(lambda: group.count)
            if children is None:
                result["unreadable_groups"] += 1
                continue
            for child in range(children):
                visit(_read(lambda: group.item(child)), index, child)
        else:
            visit(item, index, None)
    return result

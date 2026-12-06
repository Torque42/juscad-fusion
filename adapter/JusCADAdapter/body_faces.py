"""Read ordered pages of faces in the design-root frame."""

import math

from .bounding_boxes import MAX_OFFSET
from .distance import root_geometry
from .inspection import InspectionError, READ_ERRORS, exact_entity_ref, resolve_entity, xyz
from .result_budget import ResultBudget


PAGE_SIZE = 100


def valid_face_arguments(args):
    return (isinstance(args, dict) and set(args) == {"entity_token", "offset"}
            and isinstance(args["entity_token"], str) and bool(args["entity_token"].strip())
            and type(args["offset"]) is int and 0 <= args["offset"] <= MAX_OFFSET)


def _read_shape(row, face):
    try:
        if row["surface_type"] is None:
            row["surface_type"] = face.geometry.objectType.split("::")[-1] or None
    except READ_ERRORS:
        pass
    try:
        if row["area_mm2"] is None:
            area = face.area * 100  # Fusion uses cm internally.
            if math.isfinite(area) and area >= 0:
                row["area_mm2"] = area
    except READ_ERRORS:
        pass


def _face_row(design, document_id, faces, index, placement):
    row = {"ref": None, "surface_type": None, "area_mm2": None, "centroid_mm": None}
    try:
        source = faces.item(index)
    except READ_ERRORS:
        return row
    if source is None:
        return row

    face = source
    try:
        if placement is not None and face.assemblyContext != placement:
            face = (face.nativeObject or face).createForAssemblyContext(placement)
            if face is not None and face.assemblyContext != placement:
                face = None
    except READ_ERRORS:
        face = None

    if face is not None:
        _read_shape(row, face)
    if face is not source:
        _read_shape(row, source)
    if face is None:
        return row

    row["ref"] = exact_entity_ref(design, document_id, face)
    try:
        point = [axis * 10 for axis in xyz(face.centroid)]
        if all(math.isfinite(axis) for axis in point):
            row["centroid_mm"] = point
    except READ_ERRORS:
        pass
    return row


def list_body_faces(doc, document_id, token, offset):
    design = doc.design
    entity = resolve_entity(design, token)
    if entity.objectType.split("::")[-1] != "BRepBody":
        raise InspectionError("expected_body")
    try:
        body = root_geometry(entity, design.rootComponent)
        placement = body.assemblyContext
        faces = body.faces
        total = faces.count
    except READ_ERRORS as exc:
        raise InspectionError("face_inventory_unavailable") from exc

    result = {"document_id": document_id, "coordinate_frame": "design_root",
              "total": total, "items": [], "next_offset": MAX_OFFSET}
    try:
        budget = ResultBudget(result)
    except ValueError as exc:
        raise InspectionError("face_result_budget_exceeded") from exc
    items = result["items"]
    for index in range(offset, min(total, offset + PAGE_SIZE)):
        row = _face_row(design, document_id, faces, index, placement)
        if budget.append(items, row):
            continue
        if items:
            break
        # A very long reference must not block this page or subsequent faces.
        row["ref"] = None
        if not budget.append(items, row):
            raise InspectionError("face_result_budget_exceeded")
    end = offset + len(items)
    result["next_offset"] = end if end < total else None
    return result

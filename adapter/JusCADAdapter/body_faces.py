"""Read ordered pages of faces in the design-root frame."""

import math

from .body_topology import point_mm, read_topology_page
from .inspection import READ_ERRORS, exact_entity_ref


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


def _face_row(design, document_id, source, face):
    row = {"ref": None, "surface_type": None, "area_mm2": None, "centroid_mm": None}
    if face is not None:
        _read_shape(row, face)
    if face is not source:
        _read_shape(row, source)
    if face is None:
        return row

    row["ref"] = exact_entity_ref(design, document_id, face)
    try:
        row["centroid_mm"] = point_mm(face.centroid)
    except READ_ERRORS:
        pass
    return row


def list_body_faces(doc, document_id, token, offset):
    return read_topology_page(doc, document_id, token, offset, "faces", _face_row)

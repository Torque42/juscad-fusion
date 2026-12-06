"""Read bounded edge measurements in the design-root frame."""

import math

from .body_topology import point_mm, read_topology_page
from .inspection import READ_ERRORS, exact_entity_ref


CIRCULAR_CURVES = {"Circle3D", "Arc3D"}


def _length_mm(length):
    value = length * 10  # Fusion uses cm internally.
    return value if math.isfinite(value) and value >= 0 else None


def _read_shape(row, edge):
    try:
        if row["length_mm"] is None:
            row["length_mm"] = _length_mm(edge.length)
    except READ_ERRORS:
        pass
    try:
        geometry = edge.geometry
        kind = geometry.objectType.split("::")[-1] or None
    except READ_ERRORS:
        return None
    if row["curve_type"] is None:
        row["curve_type"] = kind
    if kind in CIRCULAR_CURVES and kind == row["curve_type"]:
        try:
            if row["radius_mm"] is None:
                row["radius_mm"] = _length_mm(geometry.radius)
        except READ_ERRORS:
            pass
        return geometry
    return None


def _point_or_none(point):
    try:
        return point_mm(point)
    except READ_ERRORS:
        return None


def _read_endpoints(row, edge):
    for key, attr in (("start_mm", "startVertex"), ("end_mm", "endVertex")):
        try:
            row[key] = point_mm(getattr(edge, attr).geometry)
        except READ_ERRORS:
            pass
    if row["start_mm"] is not None and row["end_mm"] is not None:
        return
    try:
        ok, start, end = edge.evaluator.getEndPoints()
    except READ_ERRORS:
        return
    if ok:
        if row["start_mm"] is None:
            row["start_mm"] = _point_or_none(start)
        if row["end_mm"] is None:
            row["end_mm"] = _point_or_none(end)


def _edge_row(design, document_id, source, edge):
    row = dict.fromkeys(("ref", "curve_type", "length_mm", "start_mm", "end_mm", "center_mm", "radius_mm"))
    geometry = _read_shape(row, edge) if edge is not None else None
    if edge is not source:
        _read_shape(row, source)
    if source is not None and (row["length_mm"] is None or row["curve_type"] is None
                               or (row["curve_type"] in CIRCULAR_CURVES and row["radius_mm"] is None)):
        try:
            native = source.nativeObject
        except READ_ERRORS:
            native = None
        if native is not None:
            _read_shape(row, native)
    if edge is None:
        return row

    row["ref"] = exact_entity_ref(design, document_id, edge)
    _read_endpoints(row, edge)
    if geometry is not None:
        try:
            row["center_mm"] = point_mm(geometry.center)
        except READ_ERRORS:
            pass
    return row


def list_body_edges(doc, document_id, token, offset):
    return read_topology_page(doc, document_id, token, offset, "edges", _edge_row)

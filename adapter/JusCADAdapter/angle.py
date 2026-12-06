"""Measure Fusion's native angle between planar faces or straight edges."""

import math

from .distance import root_geometry
from .inspection import InspectionError, READ_ERRORS, resolve_entity


ANGLE_GEOMETRY = {"BRepFace": "Plane", "BRepEdge": "Line3D"}


def measure_angle(doc, manager, first_token, second_token):
    try:
        design = doc.design
        entities = [resolve_entity(design, token) for token in (first_token, second_token)]
        for entity in entities:
            expected = ANGLE_GEOMETRY.get(entity.objectType.split("::")[-1])
            if expected is None or entity.geometry.objectType.split("::")[-1] != expected:
                raise InspectionError("angle_requires_planar_faces_or_straight_edges")
        geometry = [root_geometry(entity, design.rootComponent) for entity in entities]
        if any(entity is None for entity in geometry):
            raise InspectionError("measurement_placement_required")
        measurement = manager.measureAngle(*geometry)
        if measurement is None or not measurement.isValid:
            raise InspectionError("angle_unavailable")
        angle = math.degrees(measurement.value)
        if not math.isfinite(angle) or angle < 0:
            raise ValueError("Invalid angle")
    except READ_ERRORS as exc:
        raise InspectionError("angle_unavailable") from exc
    return {"document_name": doc.name, "angle": angle, "unit": "deg", "coordinate_frame": "design_root"}

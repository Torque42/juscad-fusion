"""Recognize simple cylindrical holes from solid B-Rep geometry."""

import math

from .body_topology import MAX_OFFSET, PAGE_SIZE, placed_entity, point_mm
from .distance import root_geometry
from .inspection import InspectionError, READ_ERRORS, exact_entity_ref, resolve_entity, xyz
from .result_budget import ResultBudget


LINEAR_TOLERANCE_CM = 1e-6
NORMAL_ALIGNMENT = 0.999999


def _kind(geometry):
    return geometry.objectType.rsplit("::", 1)[-1]


def _difference(first, second):
    return [a - b for a, b in zip(first, second)]


def _dot(first, second):
    return sum(a * b for a, b in zip(first, second))


def _cross(first, second):
    x, y, z = first
    u, v, w = second
    return [y * w - z * v, z * u - x * w, x * v - y * u]


def _unit(vector):
    length = math.hypot(*vector)
    if not math.isfinite(length) or length == 0:
        raise ValueError("Invalid direction")
    return [coordinate / length for coordinate in vector]


def _radial(vector, axis):
    axial_distance = _dot(vector, axis)
    return [coordinate - axial_distance * direction for coordinate, direction in zip(vector, axis)]


def _normal(face, point):
    found, normal = face.evaluator.getNormalAtPoint(point)
    if not found:
        raise ValueError("Fusion could not evaluate a face normal")
    return _unit(xyz(normal))


def _other_face(edge, face):
    others = [neighbor for neighbor in edge.faces if neighbor != face]
    return others[0] if len(others) == 1 else None


def _plane_loops(plane_face, cache):
    key = plane_face.tempId
    if key not in cache:
        roles = {}
        outer_coedges = []
        loops = plane_face.loops
        for loop in loops:
            coedges = loop.coEdges
            if loop.isOuter:
                outer_coedges.extend(coedges)
            if coedges.count == 1:
                edge = coedges.item(0).edge
                if not loop.isOuter:
                    roles[edge.tempId] = "opening"
                elif loops.count == 1:
                    roles[edge.tempId] = "cap"
        cache[key] = roles, outer_coedges
    return cache[key]


def _outward_edge_normal(coedge, point, plane_normal):
    edge = coedge.edge
    curve = edge.geometry
    if _kind(curve) == "Circle3D" and math.isclose(edge.length, math.tau * curve.radius, abs_tol=LINEAR_TOLERANCE_CM):
        # A full outer circle has an unambiguous radial direction even across the periodic seam.
        return _unit(_radial(_difference(xyz(point), xyz(curve.center)), plane_normal))
    evaluator = curve.evaluator
    found, parameter = evaluator.getParameterAtPoint(point)
    if not found:
        raise ValueError("Fusion could not locate a boundary point")
    found, tangent = evaluator.getTangent(parameter)
    if not found:
        raise ValueError("Fusion could not evaluate a boundary tangent")
    direction = _unit(xyz(tangent))
    if coedge.isOpposedToEdge != edge.isParamReversed:
        direction = [-coordinate for coordinate in direction]
    # Move from the underlying curve direction to the coedge, with the face on its left.
    return _cross(direction, plane_normal)


def _opening_is_exposed(plane_face, plane_normal, plane_cache, exposure_cache):
    key = plane_face.tempId
    if key in exposure_cache:
        return exposure_cache[key]
    pending = [plane_face]
    visited = set()
    while pending:
        face = pending.pop()
        if face.tempId in visited:
            continue
        visited.add(face.tempId)
        _, outer_coedges = _plane_loops(face, plane_cache)
        for coedge in outer_coedges:
            edge = coedge.edge
            neighbor = _other_face(edge, face)
            if neighbor is None or edge.isDegenerate:
                continue
            sample = edge.pointOnEdge
            adjacent_normal = _normal(neighbor, sample)
            outward = _outward_edge_normal(coedge, sample, plane_normal)
            alignment = _dot(adjacent_normal, outward)
            if alignment > 1e-6:
                exposure_cache[key] = True
                return True
            if alignment < -1e-6:
                continue
            # A tangent exterior blend curves away below the rim. A coplanar imprint
            # has no physical step, so continue across it to find the actual boundary.
            neighbor_point = neighbor.pointOnFace
            height = _dot(_difference(xyz(neighbor_point), xyz(sample)), plane_normal)
            if height < -LINEAR_TOLERANCE_CM:
                exposure_cache[key] = True
                return True
            if (_kind(neighbor.geometry) == "Plane" and abs(height) <= LINEAR_TOLERANCE_CM
                    and _dot(adjacent_normal, plane_normal) >= NORMAL_ALIGNMENT):
                pending.append(neighbor)
    exposure_cache[key] = False
    return False


def _rim(face, edge, cylinder, origin, axis, plane_cache, exposure_cache):
    curve = edge.geometry
    if _kind(curve) != "Circle3D" or not math.isclose(curve.radius, cylinder.radius, abs_tol=LINEAR_TOLERANCE_CM):
        return None
    if not math.isclose(edge.length, math.tau * curve.radius, abs_tol=LINEAR_TOLERANCE_CM):
        return None
    center = xyz(curve.center)
    radial_error = math.hypot(*_radial(_difference(center, origin), axis))
    if radial_error > LINEAR_TOLERANCE_CM or abs(_dot(_unit(xyz(curve.normal)), axis)) < NORMAL_ALIGNMENT:
        return None
    neighbor = _other_face(edge, face)
    if neighbor is None or _kind(neighbor.geometry) != "Plane":
        return None
    normal = _normal(neighbor, neighbor.pointOnFace)
    if abs(_dot(normal, axis)) < NORMAL_ALIGNMENT:
        return None
    roles, _ = _plane_loops(neighbor, plane_cache)
    role = roles.get(edge.tempId)
    if role == "cap" or (role == "opening" and _opening_is_exposed(neighbor, normal, plane_cache, exposure_cache)):
        return role, curve.center, normal
    return None


def _simple_hole(face, cylinder, origin, axis, plane_cache, exposure_cache):
    # Fusion normally represents an untrimmed periodic wall with two circular edges.
    # Also allow a seam belonging only to that wall if the imported topology includes one.
    rims = []
    for edge in face.edges:
        if edge.faces.count == 1 and edge.faces.item(0) == face and _kind(edge.geometry) == "Line3D":
            continue
        rim = _rim(face, edge, cylinder, origin, axis, plane_cache, exposure_cache)
        if rim is None:
            return None
        rims.append(rim)
    if len(rims) != 2:
        return None
    rims.sort(key=lambda rim: (rim[0] != "opening", *xyz(rim[1])))
    (first_role, first, first_normal), (second_role, second, second_normal) = rims
    if first_role != "opening":
        return None
    delta = _difference(xyz(second), xyz(first))
    depth_cm = math.hypot(*delta)
    if not math.isfinite(depth_cm) or depth_cm <= LINEAR_TOLERANCE_CM:
        return None
    direction = _unit(delta)
    second_sign = 1 if second_role == "opening" else -1
    if (_dot(first_normal, direction) > -NORMAL_ALIGNMENT
            or second_sign * _dot(second_normal, direction) < NORMAL_ALIGNMENT):
        return None
    openings = [point_mm(center) for role, center, _ in rims if role == "opening"]
    diameter_mm = cylinder.radius * 20
    depth_mm = depth_cm * 10
    if any(center is None for center in openings) or not all(math.isfinite(value) for value in (diameter_mm, depth_mm)):
        return None
    return {"type": "through" if second_role == "opening" else "blind",
            "opening_centers_mm": openings, "axis": direction, "diameter_mm": diameter_mm, "depth_mm": depth_mm}


def list_body_holes(doc, document_id, token, offset):
    design = doc.design
    entity = resolve_entity(design, token)
    if _kind(entity) != "BRepBody":
        raise InspectionError("expected_body")
    try:
        body = root_geometry(entity, design.rootComponent)
        if not body.isSolid:
            raise InspectionError("expected_solid_body")
        faces = body.faces
        placement = body.assemblyContext
        face_count = faces.count
    except READ_ERRORS as exc:
        raise InspectionError("hole_inventory_unavailable") from exc

    result = {"document_id": document_id, "coordinate_frame": "design_root", "total": 0,
              "unclassified_walls": 0, "unreadable_faces": 0, "items": [], "next_offset": MAX_OFFSET}
    # Reserve the largest possible byte counts for metadata as we learn the totals.
    metadata = result | dict.fromkeys(("total", "unclassified_walls", "unreadable_faces"), face_count)
    try:
        budget = ResultBudget(metadata)
    except ValueError as exc:
        raise InspectionError("hole_result_budget_exceeded") from exc

    items = result["items"]
    plane_cache = {}  # Fusion's topology IDs are valid for this body throughout the read.
    exposure_cache = {}
    page_full = False
    for index in range(face_count):
        try:
            source = faces.item(index)
            if _kind(source.geometry) != "Cylinder":
                continue
            face = placed_entity(source, placement)
            if face.shell.isVoid:
                continue
            cylinder = face.geometry
            if not math.isfinite(cylinder.radius) or cylinder.radius <= 0:
                raise ValueError("Invalid cylinder radius")
            origin, axis = xyz(cylinder.origin), _unit(xyz(cylinder.axis))
            point = face.pointOnFace
            radial = _unit(_radial(_difference(xyz(point), origin), axis))
            alignment = _dot(_normal(face, point), radial)
            if alignment >= NORMAL_ALIGNMENT:
                continue
            row = (_simple_hole(face, cylinder, origin, axis, plane_cache, exposure_cache)
                   if alignment <= -NORMAL_ALIGNMENT else None)
        except READ_ERRORS:
            result["unreadable_faces"] += 1
            continue
        if row is None:
            result["unclassified_walls"] += 1
            continue
        result["total"] += 1
        if result["total"] <= offset or page_full or len(items) >= PAGE_SIZE:
            continue
        row["ref"] = exact_entity_ref(design, document_id, face)
        if budget.append(items, row):
            continue
        if items:
            page_full = True
        else:
            row["ref"] = None
            if not budget.append(items, row):
                raise InspectionError("hole_result_budget_exceeded")

    end = offset + len(items)
    result["next_offset"] = end if end < result["total"] else None
    return result

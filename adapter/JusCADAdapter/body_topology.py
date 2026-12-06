"""Read bounded pages of a body's topology in its exact assembly placement."""

import math

from .bounding_boxes import MAX_OFFSET
from .distance import root_geometry
from .inspection import InspectionError, READ_ERRORS, exact_entity_ref, resolve_entity, xyz
from .result_budget import ResultBudget


PAGE_SIZE = 100
BODY_TOPOLOGY_TOOLS = ("list_body_faces", "list_body_edges", "list_body_vertices", "list_body_holes")


def valid_topology_arguments(args):
    return (isinstance(args, dict) and set(args) == {"entity_token", "offset"}
            and isinstance(args["entity_token"], str) and bool(args["entity_token"].strip())
            and type(args["offset"]) is int and 0 <= args["offset"] <= MAX_OFFSET)


def point_mm(point):
    coordinates = [axis * 10 for axis in xyz(point)]
    return coordinates if all(math.isfinite(axis) for axis in coordinates) else None


def placed_entity(source, placement):
    if source is None:
        return None
    try:
        if source.assemblyContext == placement:
            return source
        if placement is not None:
            proxy = (source.nativeObject or source).createForAssemblyContext(placement)
            if proxy is not None and proxy.assemblyContext == placement:
                return proxy
    except READ_ERRORS:
        pass
    return None


def read_topology_page(doc, document_id, token, offset, collection_name, read_item):
    design = doc.design
    entity = resolve_entity(design, token)
    if entity.objectType.split("::")[-1] != "BRepBody":
        raise InspectionError("expected_body")
    kind = "vertex" if collection_name == "vertices" else collection_name[:-1]
    try:
        body = root_geometry(entity, design.rootComponent)
        placement = body.assemblyContext
        collection = getattr(body, collection_name)
        total = collection.count
    except READ_ERRORS as exc:
        raise InspectionError(f"{kind}_inventory_unavailable") from exc

    result = {"document_id": document_id, "coordinate_frame": "design_root",
              "total": total, "items": [], "next_offset": MAX_OFFSET}
    try:
        budget = ResultBudget(result)
    except ValueError as exc:
        raise InspectionError(f"{kind}_result_budget_exceeded") from exc
    items = result["items"]
    for index in range(offset, min(total, offset + PAGE_SIZE)):
        try:
            source = collection.item(index)
        except READ_ERRORS:
            source = None
        row = read_item(design, document_id, source, placed_entity(source, placement))
        if budget.append(items, row):
            continue
        if items:
            break
        # A very long reference must not block this page or subsequent entities.
        row["ref"] = None
        if not budget.append(items, row):
            raise InspectionError(f"{kind}_result_budget_exceeded")
    end = offset + len(items)
    result["next_offset"] = end if end < total else None
    return result


def _vertex_row(design, document_id, _source, vertex):
    row = {"ref": None, "position_mm": None}
    if vertex is not None:
        row["ref"] = exact_entity_ref(design, document_id, vertex)
        try:
            row["position_mm"] = point_mm(vertex.geometry)
        except READ_ERRORS:
            pass
    return row


def list_body_vertices(doc, document_id, token, offset):
    return read_topology_page(doc, document_id, token, offset, "vertices", _vertex_row)

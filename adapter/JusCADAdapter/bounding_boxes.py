"""Return bounded pages of B-Rep envelopes in the root assembly frame."""

import hashlib
import math
from itertools import islice

from .distance import root_geometry
from .inspection import InspectionError, READ_ERRORS, exact_entity_ref, resolve_entity, xyz
from .result_budget import MAX_BYTES, json_size
from .selection import optional_text


PAGE_SIZE = 100
MAX_OFFSET = 2**53 - 1


def valid_box_arguments(args):
    if not isinstance(args, dict) or set(args) != {"tokens", "offset"}:
        return False
    tokens, offset = args["tokens"], args["offset"]
    return (type(offset) is int and 0 <= offset <= MAX_OFFSET
            and (tokens is None or (isinstance(tokens, list) and bool(tokens)
                 and all(isinstance(token, str) and token.strip() for token in tokens))))


def _visible_bodies(root):
    yield from (body for body in root.bRepBodies if body.isVisible)
    for placement in root.allOccurrences:
        if placement.isVisible:
            yield from (body for body in placement.bRepBodies if body.isVisible)


def _placed_bodies(placement):
    stack = [placement]
    while stack:
        current = stack.pop()
        yield from current.bRepBodies
        stack.extend(current.childOccurrences)


def _body_bounds(body):
    box = body.preciseBoundingBox
    low = [v * 10 for v in xyz(box.minPoint)]  # Fusion's internal length unit is cm.
    high = [v * 10 for v in xyz(box.maxPoint)]
    if not all(math.isfinite(a) and math.isfinite(b) and a <= b for a, b in zip(low, high)):
        raise ValueError("Invalid box")
    return low, high


def _bounds(entity, kind, root):
    bodies = iter((entity,)) if kind == "body" else (root_geometry(body, root) for body in _placed_bodies(entity))
    first = next(bodies, None)
    if first is None:
        raise InspectionError("no_brep_bodies")
    low, high = _body_bounds(first)
    for body in bodies:
        lo, hi = _body_bounds(body)
        low = [min(a, b) for a, b in zip(low, lo)]
        high = [max(a, b) for a, b in zip(high, hi)]
    return {"min": low, "max": high}


def _scan_inputs(root, tokens, offset):
    if tokens is not None:
        yield from tokens[offset:]
        return
    try:
        # Skip geometry and refs for earlier pages. Iteration still checks visibility.
        yield from islice(_visible_bodies(root), offset, None)
    except READ_ERRORS as exc:
        raise InspectionError("bounding_box_inventory_unavailable") from exc


def _read_box(design, document_id, item, by_ref):
    root = design.rootComponent
    row = {"kind": None, "label": None, "assembly_path": None, "ref": None, "bounds": None, "error": None}
    if by_ref:
        # Fusion can reissue a different token when we resolve a placed entity.
        row["requested_token_hash"] = hashlib.sha256(item.encode()).hexdigest()
    try:
        entity = resolve_entity(design, item) if by_ref else item
        kind = {"BRepBody": "body", "Occurrence": "occurrence"}.get(entity.objectType.split("::")[-1])
        if kind is None:
            raise InspectionError("expected_body_or_occurrence")
        entity = root_geometry(entity, root)
        row["kind"] = kind
        row["label"] = optional_text(entity, "name")
        placement = entity if kind == "occurrence" else entity.assemblyContext
        row["assembly_path"] = optional_text(placement, "fullPathName") if placement else None
        row["ref"] = exact_entity_ref(design, document_id, entity)
        row["bounds"] = _bounds(entity, kind, root)
    except InspectionError as exc:
        row["error"] = str(exc)
    except READ_ERRORS:
        row["error"] = "bounding_box_unavailable"
    return row


def get_bounding_boxes(doc, document_id, tokens, offset):
    result = {"document_id": document_id, "document_name": doc.name, "coordinate_frame": "design_root",
              "unit": "mm", "scope": "visible_bodies" if tokens is None else "targets",
              "items": [], "next_offset": None}
    rows = result["items"]
    # Reserve space for a numeric continuation in place of null.
    remaining = MAX_BYTES - json_size(result) - len(str(MAX_OFFSET))
    if remaining < 0:
        raise InspectionError("bounding_box_result_budget_exceeded")
    for item in _scan_inputs(doc.design.rootComponent, tokens, offset):
        if len(rows) == PAGE_SIZE:
            result["next_offset"] = offset + len(rows)
            break
        row = _read_box(doc.design, document_id, item, tokens is not None)
        size = json_size(row) + bool(rows)
        if size > remaining and rows:
            result["next_offset"] = offset + len(rows)
            break
        if size > remaining:
            # Keep a usable measurement and allow continuation past unusually large metadata.
            row.update(ref=None, label=None, assembly_path=None, metadata_omitted=True)
            size = json_size(row)
            if size > remaining:
                raise InspectionError("bounding_box_result_budget_exceeded")
        rows.append(row)
        remaining -= size
    return result

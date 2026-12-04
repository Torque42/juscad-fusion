"""Read the ordinary Fusion UI selection, preserving order and assembly-context tokens."""

from .result_budget import ResultBudget


def optional_text(entity, attribute):
    # Some Fusion types expose a property that raises for transient geometry.
    try:
        value = getattr(entity, attribute, None)
    except RuntimeError:
        return None
    return value if isinstance(value, str) and value else None


def read_selection(document_id, document_name, selections, *, status=None):
    count = selections.count if selections is not None else 0
    result = {"document_id": document_id, "document_name": document_name, "total": count,
              "items": [], "omitted": count}
    if status is not None:
        result["status"] = status
    budget = ResultBudget(result)
    for index in range(count):
        entity = selections.item(index).entity
        token = optional_text(entity, "entityToken")
        entry = {
            "type": entity.objectType,
            "label": optional_text(entity, "fullPathName") or optional_text(entity, "name"),
            "ref": {"document_id": document_id, "entity_token": token} if token else None,
        }
        if not budget.append(result["items"], entry, "omitted"):
            break
    return result

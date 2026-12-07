"""Enter or exit Fusion's native occurrence isolation in the active design."""

from .diagnostics import event
from .inspection import InspectionError, resolve_entity
from .select_entities import require_context


NOT_STARTED = "Component isolation change did not start"


def valid_arguments(args):
    if not isinstance(args, dict) or set(args) != {"entity_token"}:
        return False
    token = args["entity_token"]
    return token is None or isinstance(token, str) and bool(token.strip())


def _isolated(occurrences):
    isolated = []
    for occurrence in occurrences:
        state = occurrence.isIsolated
        if type(state) is not bool or not occurrence.isValid:
            raise ValueError("Fusion did not provide a complete isolation state.")
        if state:
            isolated.append(occurrence)
    if len(isolated) > 1:
        raise ValueError("Fusion reports multiple isolated placements. Exit isolation in Fusion first.")
    return isolated[0] if isolated else None


def set_component_isolation(doc, ui, args):
    token = args["entity_token"]
    isolating = token is not None
    try:
        require_context(doc, ui, action="changing isolation")
        design = doc.design
        root = design.rootComponent
        occurrences = list(root.allOccurrences)
        active = _isolated(occurrences)
        if isolating:
            target = resolve_entity(design, token)
            if target not in occurrences or not target.isValid:
                raise ValueError("Choose one exact component placement in the active design.")
            if active is not None and active != target:
                raise ValueError(f"{active.fullPathName} is already isolated. Exit isolation before choosing another placement.")
            if target.isVisible is not True:
                raise ValueError("Show the placement in Fusion before isolating it.")
        else:
            if active is None:
                return {"status": "not_isolated", "occurrence_path": None}
            target = active
            token = target.entityToken
            if not token or resolve_entity(design, token) != target:
                raise ValueError("Fusion did not provide an exact reference for the isolated placement.")
        path = target.fullPathName
        if not isinstance(path, str) or not path.strip():
            raise ValueError("Fusion did not provide the placement path.")
        if isolating and active is not None:
            return {"status": "already_isolated", "occurrence_path": path}
        require_context(doc, ui, action="changing isolation")
    except Exception as exc:
        raise InspectionError(f"{NOT_STARTED}: {exc}") from exc

    event("component_isolation.write", isolate=isolating)
    target.isIsolated = isolating
    require_context(doc, ui, action="changing isolation")
    resolved = resolve_entity(design, token)
    current = list(root.allOccurrences)
    observed = _isolated(current)
    if (resolved != target or not resolved.isValid or resolved not in current or resolved.fullPathName != path
            or (observed != resolved if isolating else observed is not None)
            or isolating and resolved.isVisible is not True):
        raise RuntimeError("Fusion did not confirm the requested isolation state.")
    event("component_isolation.verify", isolated=isolating)
    return {"status": "isolated" if isolating else "exited", "occurrence_path": path}

"""Change one top-level occurrence's display state in the active Fusion design."""

from .diagnostics import event
from .inspection import InspectionError, resolve_entity
from .select_entities import require_context


NOT_STARTED = "Component visibility change did not start"


def valid_arguments(args):
    return (isinstance(args, dict) and set(args) == {"entity_token", "visible"}
            and isinstance(args["entity_token"], str) and bool(args["entity_token"].strip())
            and type(args["visible"]) is bool)


def visibility(occurrence):
    light, effective = occurrence.isLightBulbOn, occurrence.isVisible
    if type(light) is not bool or type(effective) is not bool:
        raise ValueError("Fusion did not supply the occurrence's display state.")
    if effective and not light:
        raise ValueError("Fusion reported inconsistent component visibility.")
    return light, effective


def set_component_visibility(doc, ui, args):
    token, requested = args["entity_token"], args["visible"]
    try:
        require_context(doc, ui, action="changing visibility")
        design = doc.design
        root = design.rootComponent
        target = resolve_entity(design, token)
        occurrences = list(root.occurrences)
        if not target.isValid or target not in occurrences:
            raise ValueError("Choose an exact top-level component placement in the active design.")
        path = target.fullPathName
        if not isinstance(path, str) or not path.strip():
            raise ValueError("Fusion did not provide a placement path.")
        light, effective = visibility(target)
        response = {"status": "already_set", "occurrence_path": path,
                    "light_bulb_on": light, "visible": effective}
        if light == requested:
            return response
        siblings = [(occ.fullPathName, occ, visibility(occ)) for occ in occurrences if occ != target]
        if len({occ.fullPathName for occ in occurrences}) != len(occurrences):
            raise ValueError("Fusion did not provide unique placement paths.")
        require_context(doc, ui, action="changing visibility")
    except Exception as exc:
        raise InspectionError(f"{NOT_STARTED}: {exc}") from exc

    event("component_visibility.write", visible=requested)
    target.isLightBulbOn = requested

    require_context(doc, ui, action="changing visibility")
    current = {occ.fullPathName: occ for occ in root.occurrences}
    resolved = resolve_entity(design, token)
    if resolved != target or not resolved.isValid:
        raise RuntimeError("Fusion could not verify the original component placement.")
    if (len(current) != len(occurrences) or current.get(path) != resolved
            or any(current.get(name) != occ or visibility(current[name]) != before for name, occ, before in siblings)):
        raise RuntimeError("Fusion could not verify that the other component placements kept their visibility.")
    light, effective = visibility(resolved)
    if light != requested:
        raise RuntimeError("Fusion did not confirm the requested component visibility.")
    event("component_visibility.verify", visible=effective)
    return {**response, "status": "changed", "light_bulb_on": light, "visible": effective}

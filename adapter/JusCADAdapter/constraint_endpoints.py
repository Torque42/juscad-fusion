"""Resolve independently readable constraint endpoints in the assembly frame."""

from .assembly_joints import geometry_owner
from .inspection import READ_ERRORS


UNKNOWN_NODE = object()


def occurrence_path(occurrence):
    if occurrence is None or not occurrence.isValid:
        raise ValueError("Occurrence identity unavailable")
    path = occurrence.fullPathName
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Occurrence identity unavailable")
    return path


def observe_node(get):
    try:
        return get()
    except READ_ERRORS:
        return UNKNOWN_NODE


def constraint_nodes(definition, placement, root, placement_node):
    first = observe_node(lambda: getattr(definition, "entityOne", None))
    if first is None:
        nodes = centered_constraint_nodes(definition, placement, root, placement_node)
        if UNKNOWN_NODE in nodes:
            # Keep any independently readable direct endpoint. The alternate
            # geometry still determines whether the full scope was verified.
            nodes.append(observe_node(lambda: geometry_node(definition.entityTwo, placement, root, placement_node)))
    else:
        nodes = [observe_node(lambda: geometry_node(first, placement, root, placement_node)),
                 observe_node(lambda: geometry_node(definition.entityTwo, placement, root, placement_node))]
    reference = observe_node(lambda: getattr(definition, "angleReferenceEntity", None))
    if reference is not None:
        nodes.append(observe_node(lambda: geometry_node(reference, placement, root, placement_node)))
    return nodes


def centered_constraint_nodes(definition, placement, root, placement_node):
    nodes = []
    for end in ("componentOneGeometry", "componentTwoGeometry"):
        side = observe_node(lambda: getattr(definition, end))
        plane = observe_node(lambda: getattr(side, "planeOne", None))
        if plane is None:
            nodes.append(observe_node(lambda: geometry_node(side, placement, root, placement_node)))
        else:
            nodes.append(observe_node(lambda: geometry_node(plane, placement, root, placement_node)))
            nodes.append(observe_node(lambda: geometry_node(side.planeTwo, placement, root, placement_node)))
    return nodes


def geometry_node(entity, placement, root, placement_node):
    if not entity.isValid:
        raise ValueError("Relationship geometry unavailable")
    occurrence = entity.assemblyContext
    if occurrence is not None:
        return placement_node(occurrence, placement)
    owner = root if placement is None else placement.component
    if geometry_owner(entity) != owner:
        raise ValueError("Relationship geometry owner unavailable")
    return None if placement is None else placement_node(placement, None)

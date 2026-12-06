"""Read Fusion's assembly-constraint health without changing the timeline."""

from .constraint_endpoints import UNKNOWN_NODE, constraint_nodes, observe_node, occurrence_path
from .inspection import READ_ERRORS
from .joints import placed_endpoint, read
from .selection import optional_text


def constraint_inventory(root, issues):
    # The flat constraint inventory includes nested placements and set members.
    # The separate set inventory contributes diagnostics for the containers.
    for source, attribute, local_attribute in (
            ("constraint", "allAssemblyConstraints", "assemblyConstraints"),
            ("constraint_set", "allAssemblyConstraintSets", "assemblyConstraintSets")):
        try:
            collection = getattr(root, attribute)
        except AttributeError:
            if source == "constraint_set":
                continue
            collection = None
        except READ_ERRORS:
            collection = None
        items = read(lambda: tuple(collection))
        if items is None:
            issues.append({"source": source, "index": None, "reason": "inventory_unavailable"})
            # Older Fusion builds can fail the flattened read when a
            # subassembly has constraints. The root's direct entries are
            # still useful and the inventory issue preserves the coverage gap.
            items = read(lambda: tuple(getattr(root, local_attribute))) or ()
        for index, item in enumerate(items):
            yield source, index, item


def read_health(item, state):
    known = (state.HealthyFeatureHealthState, state.WarningFeatureHealthState, state.ErrorFeatureHealthState,
             state.SuppressedFeatureHealthState, state.RolledBackFeatureHealthState)
    health = read(lambda: item.healthState)
    if health in known:
        return health, None
    timeline = read(lambda: item.timelineObject)
    health = read(lambda: timeline.healthState)
    return (health if health in known else None), timeline


def constraint_member_nodes(definition, placement, root, placement_node):
    geometry = read(lambda: definition.definition)
    if geometry is not None:
        return constraint_nodes(geometry, placement, root, placement_node)
    relationships = read(lambda: tuple(definition.geometricRelationships))
    if not relationships:
        return [UNKNOWN_NODE]
    return [node for relationship in relationships
            for node in constraint_nodes(relationship, placement, root, placement_node)]


def constraint_set_nodes(definition, placement, root, placement_node, state):
    nodes = [observe_node(lambda: placement_node(definition.primaryOccurrence, placement))]
    secondaries = read(lambda: tuple(definition.secondaryOccurrences))
    if not secondaries:
        nodes.append(UNKNOWN_NODE)
    else:
        nodes.extend(observe_node(lambda: placement_node(member, placement)) for member in secondaries)
    members = read(lambda: tuple(definition.assemblyConstraints))
    if not members:
        return [*nodes, UNKNOWN_NODE]
    inactive = (state.SuppressedFeatureHealthState, state.RolledBackFeatureHealthState)
    for member in members:
        if read(lambda: member.isValid) is not True:
            nodes.append(UNKNOWN_NODE)
            continue
        if read(lambda: member.isSuppressed) is True:
            continue
        health, _ = read_health(member, state)
        if health in inactive:
            continue
        # An angle constraint can reference a third placement outside the
        # set's primary and secondary occurrence list.
        nodes.extend(constraint_member_nodes(member, placement, root, placement_node))
    return nodes


def constraint_evidence(root, item, source, state):
    try:
        placement = item.assemblyContext
        if placement is not None and placement.isValid is not True:
            return None, [], False
    except READ_ERRORS:
        return None, [], False
    assembly_path = read(lambda: occurrence_path(placement)) if placement is not None else None

    def placement_node(occurrence, context):
        return occurrence_path(placed_endpoint(occurrence, context))

    definition = read(lambda: item.nativeObject) if placement is not None else item
    if source == "constraint_set":
        nodes = constraint_set_nodes(definition, placement, root, placement_node, state)
    else:
        nodes = constraint_member_nodes(definition, placement, root, placement_node)
        if UNKNOWN_NODE in nodes:
            parent = read(lambda: definition.parentAssemblyConstraintSet)
            if read(lambda: parent.isValid) is True:
                # Every member uses the set's primary placement. A unique
                # secondary applies to every member as well.
                nodes.append(observe_node(lambda: placement_node(parent.primaryOccurrence, placement)))
                secondaries = read(lambda: tuple(parent.secondaryOccurrences))
                if secondaries is not None and len(secondaries) == 1:
                    nodes.append(observe_node(lambda: placement_node(secondaries[0], placement)))
    paths = list(dict.fromkeys(node for node in nodes if isinstance(node, str)))
    return assembly_path, paths, bool(nodes) and UNKNOWN_NODE not in nodes


def constraint_health(doc):
    from adsk.fusion import FeatureHealthStates as State

    root = read(lambda: doc.design.rootComponent)
    coverage = {"checked_constraints": 0, "inactive_constraints": 0, "unreadable_constraints": 0}
    findings, issues = [], []
    severity = {State.WarningFeatureHealthState: "warning", State.ErrorFeatureHealthState: "error"}
    inactive = (State.SuppressedFeatureHealthState, State.RolledBackFeatureHealthState)
    for source, index, item in constraint_inventory(root, issues):
        identity = {"source": source, "index": index}
        if read(lambda: item.isValid) is not True:
            coverage["unreadable_constraints"] += 1
            issues.append({**identity, "reason": "constraint_unavailable"})
            continue
        suppressed = read(lambda: item.isSuppressed)
        if suppressed is True:
            coverage["inactive_constraints"] += 1
            continue
        health, timeline = read_health(item, State)
        if health in inactive:
            coverage["inactive_constraints"] += 1
            continue
        unreadable = health is None or suppressed is not False
        coverage["unreadable_constraints" if unreadable else "checked_constraints"] += 1
        if health is None:
            issues.append({**identity, "reason": "health_unavailable"})
        if suppressed is not False:
            issues.append({**identity, "reason": "suppression_unavailable"})
        level = severity.get(health)
        if level is None:
            continue
        name = read(lambda: optional_text(item, "name"))
        if name is None:
            issues.append({**identity, "reason": "name_unavailable"})
        diagnostic = read(lambda: optional_text(item, "errorOrWarningMessage"))
        diagnostic_source = "constraint"
        if not diagnostic or not diagnostic.strip():
            if timeline is None:
                timeline = read(lambda: item.timelineObject)
            diagnostic = read(lambda: optional_text(timeline, "errorOrWarningMessage"))
            diagnostic_source = "timeline"
        if not diagnostic or not diagnostic.strip():
            diagnostic = diagnostic_source = None
            issues.append({**identity, "reason": "diagnostic_unavailable"})
        assembly_path, paths, paths_complete = constraint_evidence(root, item, source, State)
        findings.append({**identity, "name": name, "severity": level, "assembly_path": assembly_path,
                         "known_placement_paths": paths, "paths_complete": paths_complete,
                         "diagnostic": diagnostic[:1024] if diagnostic else None,
                         "diagnostic_source": diagnostic_source,
                         "diagnostic_truncated": diagnostic is not None and len(diagnostic) > 1024})
    return coverage, findings, issues

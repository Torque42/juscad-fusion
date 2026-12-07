"""Switch one independent placement within its linked configuration table."""

from .constraint_endpoints import occurrence_path
from .diagnostics import event
from .grounding import GroundingGraph
from .inspection import InspectionError, resolve_entity
from .replacement import check_independent, pose, reference, same_pose


SWITCH_NOT_STARTED = "Configuration switch did not start"


def _check_constraints(design, target):
    from adsk.fusion import FeatureHealthStates

    graph = GroundingGraph(design, None)
    graph.register_occurrences()
    graph.check_other_relationships(FeatureHealthStates, include_inactive=True)
    stack = [target]
    paths = set()
    while stack:
        occurrence = stack.pop()
        paths.add(occurrence_path(occurrence))
        stack.extend(occurrence.childOccurrences)
    if graph.global_uncertainty or any(paths.intersection(edge) for edge in graph.uncertain_edges):
        raise ValueError("Attached assembly constraints or tangent relationships could not be ruled out")


def _sibling_reference(occurrence):
    row = occurrence.configurationRow.id if occurrence.isReferencedComponent and occurrence.isConfiguration else None
    return reference(occurrence), row


def _confirmed_row(occurrence):
    row = occurrence.configurationRow
    variant = occurrence.documentReference.dataFile
    if (not row or not row.id or not row.name or not variant or not variant.isComplete or not variant.isConfiguration
            or variant.configurationRowId != row.id):
        raise ValueError("Fusion could not confirm the linked configuration row")
    return row


def _take_occurrence(design, remaining, token):
    occurrence = resolve_entity(design, token)
    if remaining.pop(occurrence.fullPathName, None) != occurrence:
        raise RuntimeError("An occurrence could not be uniquely verified")
    return occurrence


def switch_component_configuration(doc, args):
    from adsk.fusion import ConfigurationTopTable

    token = args["entity_token"]
    try:
        design = doc.design
        root = design.rootComponent
        occurrences = list(root.occurrences)
        target = resolve_entity(design, token)
        if target not in occurrences or not target.isReferencedComponent or not target.isConfiguration:
            raise ValueError("Choose a top-level externally linked configured occurrence")
        source = target.configuredDataFile
        if not source or source.id != args["file_id"]:
            raise ValueError("Choose a row from the configured source design linked by this occurrence")
        if source.versionId != args["version_id"]:
            raise ValueError("The linked source version differs from discovery. Update the link in Fusion, then retry")
        table = ConfigurationTopTable.cast(source.configurationTable)
        row = table.rows.itemById(args["row_id"]) if table else None
        if not row or row.id != args["row_id"] or not row.name:
            raise ValueError("The requested row is unavailable in the linked configuration table")
        current = _confirmed_row(target)
        result = {"status": "already_configured", "occurrence_path": occurrence_path(target),
                  "previous_configuration": current.name, "configuration": row.name,
                  "file_id": source.id, "version_id": source.versionId, "row_id": row.id, "siblings_verified": 0}
        if current.id == row.id:
            return result

        check_independent(root, target)
        _check_constraints(design, target)
        target_pose = pose(target)
        siblings = []
        for sibling in occurrences:
            if sibling != target:
                sibling_token = sibling.entityToken
                if resolve_entity(design, sibling_token) != sibling:
                    raise ValueError("A sibling's occurrence identity is unavailable")
                siblings.append((sibling_token, _sibling_reference(sibling), pose(sibling)))
    except Exception as exc:
        raise InspectionError(f"{SWITCH_NOT_STARTED}: {exc}") from exc

    event("configuration_switch.write")
    if not target.switchConfiguration(row) or not design.computeAll():
        raise RuntimeError("Fusion did not confirm the configuration switch and recomputation")
    event("configuration_switch.verify", sibling_count=len(siblings))
    after = list(root.occurrences)
    remaining = {occurrence_path(occurrence): occurrence for occurrence in after}
    if len(remaining) != len(after) or len(after) != len(occurrences):
        raise RuntimeError("The assembly's top-level occurrence inventory changed")
    switched = _take_occurrence(design, remaining, token)
    if (not switched.isReferencedComponent or not switched.isConfiguration or not same_pose(switched, target_pose)
            or switched.configuredDataFile.id != args["file_id"]
            or switched.configuredDataFile.versionId != args["version_id"]):
        raise RuntimeError("The target configuration and original placement could not both be verified")
    actual_row = _confirmed_row(switched)
    if actual_row.id != args["row_id"]:
        raise RuntimeError("Fusion linked a different configuration row")
    for sibling_token, old_reference, old_pose in siblings:
        sibling = _take_occurrence(design, remaining, sibling_token)
        if _sibling_reference(sibling) != old_reference or not same_pose(sibling, old_pose):
            raise RuntimeError("A sibling's reference, configuration, or placement changed")
    return {**result, "status": "switched", "occurrence_path": switched.fullPathName,
            "configuration": actual_row.name, "siblings_verified": len(siblings)}

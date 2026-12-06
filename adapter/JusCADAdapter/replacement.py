"""Replace one independent external placement and verify the assembly afterwards."""

import math

from .diagnostics import event
from .inspection import InspectionError, resolve_entity


def check_independent(root, target):
    # A parent-level joint can attach to geometry in a child of the target.
    blockers = set()
    stack = [target]
    while stack:
        placement = stack.pop()
        for collection in (placement.joints, placement.asBuiltJoints, placement.rigidGroups):
            blockers.update(item.name for item in collection)
        stack.extend(placement.childOccurrences)
    if blockers:
        raise ValueError("Attached joints or rigid groups: " + ", ".join(sorted(blockers)))
    from adsk.fusion import PatternEntityTypes

    for feature in root.features:
        if not hasattr(type(feature), "patternElements"):
            continue
        try:
            kind = getattr(feature, "patternEntityType", None)
            if kind is not None and kind != PatternEntityTypes.OccurrencesPatternType:
                continue
            # Element zero includes the seed on an occurrence pattern. Reading
            # inputEntities instead can require rolling back the timeline.
            seed_seen = False
            for element in feature.patternElements:
                members = element.occurrences
                if members is None:
                    if kind is not None:
                        raise ValueError("Occurrence membership is unavailable")
                    continue
                members = list(members)
                if target in members:
                    raise InspectionError(f"Placement belongs to pattern {feature.name}")
                if element.id == 0 and members:
                    seed_seen = True
            if not seed_seen:
                # Mirrors need not expose a seed element. Verify their inputs
                # when available, otherwise decline without moving the timeline.
                inputs = list(feature.inputEntities)
                if not inputs or target in inputs:
                    raise ValueError("Independent placement could not be established")
        except (RuntimeError, ValueError, TypeError) as exc:
            raise ValueError(f"Cannot verify membership in pattern {feature.name}: {exc}") from exc


def pose(occurrence):
    values = tuple(occurrence.transform2.asArray())
    if len(values) != 16 or not all(math.isfinite(v) for v in values):
        raise ValueError("Invalid placement transform")
    return values


def same_pose(occurrence, before):
    return all(math.isclose(a, b, rel_tol=0, abs_tol=1e-7) for a, b in zip(pose(occurrence), before))


def reference(occurrence):
    if occurrence.isReferencedComponent:
        return occurrence.documentReference.dataFile.versionId
    return occurrence.component


def replace_component(data, doc, args):
    design = doc.design
    root = design.rootComponent
    version = args["replacement_version_id"]
    try:
        target = resolve_entity(design, args["entity_token"])
        if target not in list(root.occurrences) or not target.isReferencedComponent:
            raise ValueError("Select a top-level externally referenced occurrence")
        check_independent(root, target)
        original = target.documentReference.dataFile
        candidate = data.findFileById(version)
        if (not candidate or candidate.versionId != version or not candidate.isComplete
                or candidate.fileExtension.casefold() != "f3d"):
            raise ValueError("Replacement must identify a fully processed Fusion design at the requested version")
        hub = doc.dataFile.parentProject.parentHub if doc.isSaved else original.parentProject.parentHub
        if candidate.parentProject.parentHub.id != hub.id:
            raise ValueError("Choose a replacement from the assembly’s hub")
        if original.versionId == version:
            raise ValueError("Placement already references this version")
        before = target.fullPathName
        original_pose = pose(target)
        siblings = [(o.entityToken, reference(o), pose(o)) for o in root.occurrences if o != target]
    except Exception as exc:
        raise InspectionError(f"Replacement did not start: {exc}") from exc

    # Fusion may invalidate the original wrapper or change the occurrence name.
    # Identify the new placement by eliminating every verified pre-existing sibling.
    event("replacement.write")
    if not target.replace(candidate, False) or not design.computeAll():
        raise RuntimeError("Fusion did not confirm replacement and recomputation")
    event("replacement.verify", sibling_count=len(siblings))
    remaining = {o.fullPathName: o for o in root.occurrences}
    for token, old_ref, old_pose in siblings:
        matches = design.findEntityByToken(token)
        if len(matches) != 1:
            raise RuntimeError("Sibling identity changed")
        sibling = remaining.pop(matches[0].fullPathName)
        if reference(sibling) != old_ref or not same_pose(sibling, old_pose):
            raise RuntimeError("Sibling reference or placement changed")
    if len(remaining) != 1:
        raise RuntimeError("Unable to identify the replaced occurrence")
    new = next(iter(remaining.values()))
    if reference(new) != version or not same_pose(new, original_pose):
        raise RuntimeError("Replacement reference or placement could not be verified")
    return {"before": before, "after": new.fullPathName, "version_id": version,
            "siblings_verified": len(siblings)}

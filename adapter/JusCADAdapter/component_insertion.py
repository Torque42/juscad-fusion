"""Insert one externally linked occurrence from a saved Fusion design."""

import math
from collections import Counter

from .diagnostics import event
from .inspection import InspectionError
from .replacement import reference, same_pose


NOT_STARTED = "Component insertion did not start"


def valid_arguments(arguments):
    if not isinstance(arguments, dict) or set(arguments) != {"source_version_id", "offset_mm"}:
        return False
    version = arguments["source_version_id"]
    offset = arguments["offset_mm"]
    if not isinstance(version, str) or not version.strip():
        return False
    try:
        return offset is None or (
            isinstance(offset, list) and len(offset) == 3
            and all(type(value) in (int, float) and math.isfinite(value) for value in offset))
    except OverflowError:
        return False


def insert_linked_component(data, doc, arguments):
    from adsk.core import Matrix3D, Vector3D
    from adsk.fusion import DesignIntentTypes

    try:
        if not doc.isSaved or not doc.dataFile:
            raise ValueError("Save the target assembly in Fusion first.")
        assembly = doc.dataFile
        if assembly.isReadOnly:
            raise ValueError("The target assembly is read-only.")
        design = doc.design
        if design.designIntent == DesignIntentTypes.PartDesignIntentType:
            raise ValueError("Choose an Assembly or Hybrid design. Part designs cannot contain occurrences.")
        version = arguments["source_version_id"]
        source = data.findFileById(version)
        if (not source or source.versionId != version or not source.isComplete
                or source.fileExtension.casefold() != "f3d"):
            raise ValueError("Choose a fully processed Fusion design at the discovered version.")
        if source.parentProject.id != assembly.parentProject.id:
            raise ValueError("Choose a source design in the same Fusion project as the assembly.")
        if source.id == assembly.id:
            raise ValueError("A design cannot link to itself.")
        if source.isConfiguredDesign and not source.isConfiguration:
            raise ValueError("Choose an existing configuration file rather than a configuration table.")
        offset = arguments["offset_mm"] or [0, 0, 0]
        transform = Matrix3D.create()
        # Fusion's internal length unit is centimeters.
        transform.translation = Vector3D.create(*(value / 10 for value in offset))
        requested_pose = tuple(transform.asArray())
        source_name = source.name
        occurrences = design.rootComponent.occurrences
        before = Counter(item.fullPathName for item in occurrences)
    except Exception as exc:
        raise InspectionError(f"{NOT_STARTED}: {exc}") from exc

    event("insertion.write")
    inserted = occurrences.addByInsert(source, transform, True)
    if not inserted or not design.computeAll():
        raise RuntimeError("Fusion did not confirm insertion and recomputation.")
    event("insertion.verify", existing_occurrence_count=sum(before.values()))
    path = inserted.fullPathName
    after = list(occurrences)
    before[path] += 1
    if (not inserted.isValid or inserted not in after or Counter(item.fullPathName for item in after) != before
            or not inserted.isReferencedComponent
            or reference(inserted) != version or not same_pose(inserted, requested_pose)):
        raise RuntimeError("The inserted occurrence, linked version, or placement could not be verified.")
    return {"occurrence_path": path, "source_name": source_name, "source_version_id": version, "offset_mm": offset}

"""Find repeated part placements in the root assembly without changing Fusion state."""

from collections import defaultdict
from itertools import chain

from .inspection import READ_ERRORS, InspectionError, resolve_entity, xyz
from .result_budget import ResultBudget
from .selection import optional_text


# These absolute tolerances absorb arithmetic noise when Fusion composes nested
# transforms. Translation is in Fusion's internal centimeters, axes are unitless.
POSE_TOLERANCE = (1e-9,) * 3 + (1e-10,) * 9
POSE_BINS_PER_UNIT = (500_000_000,) * 3 + (5_000_000_000,) * 9


def _required_text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing text")
    return value


def _part_source(occurrence):
    configuration_id, configuration = None, None
    while occurrence is not None:
        if configuration_id is None and occurrence.isConfiguration:
            row = occurrence.configurationRow
            configuration_id = _required_text(row.id)
            configuration = _required_text(row.name)
        if occurrence.isReferencedComponent:
            # Embedded parts can inherit configuration from their linked
            # assembly. An independently linked part has its own source.
            revision = _required_text(occurrence.documentReference.dataFile.versionId)
            return revision, configuration_id, configuration
        occurrence = occurrence.assemblyContext
    return None, configuration_id, configuration


def _pose_bins(pose):
    # Each bin spans twice the tolerance. Use exact bin boundaries even when
    # the pose and the comparison tolerance have very different magnitudes.
    for value, scale in zip(pose, POSE_BINS_PER_UNIT):
        numerator, denominator = value.as_integer_ratio()
        yield numerator * scale // denominator


def _nearby_groups(keys, indexes):
    fewest = None
    for key, bins in zip(keys, indexes):
        neighbors = [bins.get(k, ()) for k in range(key - 1, key + 2)]
        count = sum(map(len, neighbors))
        if fewest is None or count < fewest:
            fewest, candidates = count, neighbors
            if count <= 1:
                break
    return chain.from_iterable(candidates)


def _coincident_groups(placements):
    if len(placements) < 2:
        return
    placements.sort(key=lambda item: (item[0], item[1]))
    indexes = [defaultdict(list) for _ in POSE_TOLERANCE]
    groups = []
    for pose, path, occurrence in placements:
        keys = tuple(_pose_bins(pose))
        # A group's original pose is within tolerance on every axis. Search
        # the sparsest neighborhood so one crowded axis cannot dominate the work.
        for low, high, members in _nearby_groups(keys, indexes):
            if all(v - lo <= tol and hi - v <= tol for v, lo, hi, tol in zip(pose, low, high, POSE_TOLERANCE)):
                # Compare against the whole group's range so close pairs cannot chain
                # into a group whose endpoints are measurably different.
                low[:] = map(min, low, pose)
                high[:] = map(max, high, pose)
                members.append((path, occurrence))
                break
        else:
            group = (list(pose), list(pose), [(path, occurrence)])
            groups.append(group)
            for key, bins in zip(keys, indexes):
                bins[key].append(group)
    yield from (members for _, _, members in groups if len(members) >= 2)


def _bounded_result(name, checked, groups, issues):
    result = {
        "document_name": name, "checked_occurrences": checked, "complete": not issues,
        "groups": [], "omitted_groups": len(groups),
        "omitted_placements": sum(g["count"] for g in groups),
        "issues": [], "omitted_issues": len(issues),
    }
    budget = ResultBudget(result)
    extras = []
    for group in groups:
        # Reserve evidence for at least two placements before showing a group.
        # Include more groups before filling out the details of large groups.
        first = {**group, "placements": group["placements"][:2]}
        if budget.append(result["groups"], first, "omitted_groups"):
            result["omitted_placements"] -= 2
            # This edit can only shorten the counter, so the running budget is safe.
            extras.append((first["placements"], group["placements"][2:]))
    for issue in issues:
        budget.append(result["issues"], issue, "omitted_issues")
    for available, remaining in extras:
        for placement in remaining:
            budget.append(available, placement, "omitted_placements")
    return result


def check_duplicate_placements(doc, document_id):
    checked = 0
    parts = defaultdict(list)
    groups = []
    issues = []
    try:
        design = doc.design
        occurrences = design.rootComponent.allOccurrences
        count = occurrences.count
        if type(count) is not int or count < 0:
            raise ValueError("Invalid occurrence count")
    except READ_ERRORS:
        return _bounded_result(doc.name, checked, groups, [{"reason": "inventory_unavailable", "path": None}])

    for index in range(count):
        path = None
        reason = "occurrence_unavailable"
        try:
            occurrence = occurrences.item(index)
            path = optional_text(occurrence, "fullPathName")
            if not occurrence.isValid:
                raise ValueError("Invalid occurrence")
            reason = "part_type_unavailable"
            if occurrence.childOccurrences.count:
                continue
            reason = "path_unavailable"
            path = _required_text(path)

            reason = "part_identity_unavailable"
            component = occurrence.component
            component_id = _required_text(component.id)
            revision, configuration_id, configuration = _part_source(occurrence)

            reason = "transform_unavailable"
            origin, x, y, z = occurrence.transform2.getAsCoordinateSystem()
            pose = tuple(xyz(origin) + xyz(x) + xyz(y) + xyz(z))
            reason = "part_identity_unavailable"
            definitions = parts[component_id, revision, configuration_id]
            # Component IDs are unique within a source. For local components,
            # compare the live definitions as well.
            data = next((items for definition, _, items in definitions
                         if revision is not None or definition == component), None)
            if data is None:
                data = []
                definitions.append((component, configuration, data))
            data.append((pose, path, occurrence))
            checked += 1
        except READ_ERRORS:
            issues.append({"path": path, "reason": reason})

    for definitions in parts.values():
        for component, configuration, data in definitions:
            for members in _coincident_groups(data):
                placements = []
                for path, occurrence in sorted(members, key=lambda member: member[0]):
                    ref = None
                    try:
                        token = _required_text(occurrence.entityToken)
                        if resolve_entity(design, token) != occurrence:
                            raise ValueError("The reference identifies another occurrence")
                        ref = {"document_id": document_id, "entity_token": token}
                    except (*READ_ERRORS, InspectionError):
                        issues.append({"path": path, "reason": "reference_unavailable"})
                    placements.append({"path": path, "ref": ref})
                groups.append({"component_name": optional_text(component, "name"),
                               "configuration": configuration,
                               "count": len(members), "placements": placements})
    return _bounded_result(doc.name, checked, groups, issues)

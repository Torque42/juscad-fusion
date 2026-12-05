"""Build a bounded, read-only inventory in the target design's assembly context."""

from .component_suppression import suppressed_occurrences
from .result_budget import ResultBudget


def occurrences(root):
    """Yield siblings in Fusion order, maintaining a separate identity index per parent."""
    stack = [(None, iter(root.occurrences), {})]
    while stack:
        parent, siblings, groups = stack[-1]
        occ = next(siblings, None)
        if occ is None:
            stack.pop()
            continue
        component = occ.component
        # Linked copies/revisions can share component.id. Compare actual Fusion objects
        # within this small bucket rather than merging different component definitions.
        bucket = groups.setdefault(component.id, [])
        group = next((row for existing, row in bucket if existing == component), None)
        if group is None:
            group = {"parent_path": parent, "component_name": component.name, "count": 0, "placements": []}
            bucket.append((component, group))
        group["count"] += 1
        yield group, occ
        children = occ.childOccurrences
        if children.count:
            stack.append((occ.fullPathName, iter(children), {}))


def design_summary(doc, document_id, *, file_id=None):
    design = doc.design
    root = design.rootComponent
    groups = []
    placements = []
    body_sets = [(None, root.bRepBodies)]
    for group, occ in occurrences(root):
        if group["count"] == 1:
            groups.append(group)
        placements.append((group, occ))
        bodies = occ.bRepBodies
        if bodies.count:
            body_sets.append((occ.fullPathName, bodies))

    scope = {"file_id": file_id} if file_id is not None else {"document_id": document_id}
    suppressed, unavailable = suppressed_occurrences(design, scope)
    result = {
        "name": doc.name, "length_unit": design.unitsManager.defaultLengthUnits,
        "groups": [], "bodies": [], "omitted_groups": len(groups),
        "omitted_placements": len(placements), "omitted_bodies": sum(b.count for _, b in body_sets),
        "suppressed_occurrences": [], "omitted_suppressed_occurrences": len(suppressed),
        "unavailable_suppression_records": unavailable,
    }
    budget = ResultBudget(result)
    included = set()
    for group in groups:
        if budget.append(result["groups"], group, "omitted_groups"):
            included.add(id(group))

    def reference(entity):
        return {**scope, "entity_token": entity.entityToken}

    for group, occ in placements:
        if id(group) in included:
            placement = {"path": occ.fullPathName, "ref": reference(occ)}
            if not budget.append(group["placements"], placement, "omitted_placements"):
                break
    for parent, body in ((parent, body) for parent, bodies in body_sets for body in bodies):
        item = {"parent_path": parent, "name": body.name, "kind": "solid" if body.isSolid else "surface",
                "ref": reference(body)}
        if not budget.append(result["bodies"], item, "omitted_bodies"):
            break
    for item in suppressed:
        if not budget.append(result["suppressed_occurrences"], item, "omitted_suppressed_occurrences"):
            break
    return result

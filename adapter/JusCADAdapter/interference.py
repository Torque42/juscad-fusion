"""Check solid body placements in the design's root assembly context."""
import math

from .distance import root_geometry
from .inspection import InspectionError, READ_ERRORS, exact_entity_ref, resolve_entity
from .result_budget import ResultBudget
from .selection import optional_text


def analyze(design, bodies):
    from adsk.core import ObjectCollection

    items = ObjectCollection.create()
    for body in bodies:
        if not items.add(body):
            raise ValueError("Fusion refused an input body")
    request = design.createInterferenceInput(items)
    request.areCoincidentFacesIncluded = False
    return design.analyzeInterference(request)


def overlap_volume(design, first, second):
    hits = analyze(design, (first, second))
    if hits is None:
        raise ValueError("Fusion returned no result")
    total = 0
    for hit in hits:
        try:
            volume = hit.interferenceBody.volume * 1000  # cm³ to mm³
            if not math.isfinite(volume) or volume < 0:
                return None
            total += volume
        except READ_ERRORS:
            return None
    return total if math.isfinite(total) else None


def check_interference(doc, tokens):
    return _bounded_result(doc.name, *interference_findings(doc, tokens))


def check_target_interference(doc, document_id, tokens):
    if not tokens:
        raise ValueError("targets_required")
    return _bounded_result(doc.name, *interference_findings(doc, tokens, document_id))


def interference_findings(doc, tokens, document_id=None):
    mode = ("all_visible" if not tokens else "target_vs_visible" if len(tokens) == 1 else "between_targets")
    try:
        design = doc.design
        root = design.rootComponent
    except READ_ERRORS:
        return mode, 0, [], ["Could not inspect the solid body inventory"]
    # Fusion wraps the same native body in different Python objects. Use native
    # entity equality within each placement, including repeated occurrences.
    buckets = {}

    def body_key(body):
        placement = body.assemblyContext
        path = placement.fullPathName if placement else ""
        native = body.nativeObject or body
        bucket = buckets.setdefault((path, native.name), [])
        for i, existing in enumerate(bucket):
            if existing == native:
                return path, native.name, i
        bucket.append(native)
        return path, native.name, len(bucket) - 1

    targets = {}
    issues = []
    for index, token in enumerate(tokens):
        try:
            entity = resolve_entity(design, token)
            kind = entity.objectType.split("::")[-1]
            if kind not in ("BRepBody", "Occurrence"):
                raise InspectionError("expected_solid_body_or_occurrence")
            entity = root_geometry(entity, root)
            if kind == "BRepBody" and not entity.isSolid:
                raise InspectionError("expected_solid_body")
            target = ("body", body_key(entity)) if kind == "BRepBody" else ("occurrence", entity.fullPathName)
            if target in targets.values():
                raise InspectionError("duplicate_interference_target")
            targets[index] = target
        except InspectionError as exc:
            issues.append(f"Target {index + 1}: {exc}")
        except READ_ERRORS:
            # Fusion's error text can include the opaque entity token it was given.
            issues.append(f"Target {index + 1}: interference_target_unavailable")
    bodies = {}
    owners = {}
    labels = {}
    seen = set()

    def placed_in(path, target):
        kind, value = target
        if kind == "body":
            return (path or "") == value[0]
        return path == value or bool(path and path.startswith(value + "+"))

    def collect_body(body, path, target_placements, visible):
        if not body.isSolid:
            return
        key = body_key(body)
        memberships = {i for i in target_placements if targets[i][0] == "occurrence" or key == targets[i][1]}
        seen.update(memberships)
        if not memberships and (mode == "between_targets" or not visible or not body.isVisible):
            return
        label = {"body": body.name, "path": path}
        bodies[key] = body
        owners[key] = memberships
        labels[key] = label

    def collect(placement):
        path = placement.fullPathName if placement else None
        target_placements = {i for i, target in targets.items() if placed_in(path, target)}
        if mode == "between_targets" and not target_placements:
            return
        visible = mode == "between_targets" or placement is None or placement.isVisible
        if not visible and not target_placements:
            return
        for body in (placement.bRepBodies if placement else root.bRepBodies):
            try:
                collect_body(body, path, target_placements, visible)
            except READ_ERRORS:
                issues.append(f"Could not inspect a body at {path or 'design root'}")

    def collect_safely(placement):
        try:
            collect(placement)
        except READ_ERRORS:
            label = "design root"
            if placement is not None:
                try:
                    label = optional_text(placement, "fullPathName") or "unreadable placement"
                except READ_ERRORS:
                    label = "unreadable placement"
            issues.append(f"Could not inspect all bodies at {label}")

    collect_safely(None)
    try:
        occurrences = root.allOccurrences
        if hasattr(occurrences, "item"):
            for index in range(occurrences.count):
                try:
                    placement = occurrences.item(index)
                    if placement is None:
                        raise ValueError("No occurrence")
                except READ_ERRORS:
                    issues.append(f"Could not inspect occurrence {index + 1}")
                    continue
                collect_safely(placement)
        else:
            for placement in occurrences:
                collect_safely(placement)
    except READ_ERRORS:
        issues.append("Could not inspect all occurrences")
    for i in targets:
        if i not in seen:
            issues.append(f"Target {i + 1}: no solid bodies found")
    # Fusion's interference result can identify a native body without its
    # placement. Submit known pairs so repeated instances stay distinguishable.
    candidates = []
    volumes = {}
    if not tokens or seen:
        for key, body in bodies.items():
            try:
                box = body.boundingBox
                low, high = box.minPoint, box.maxPoint
                bounds = (low.x, high.x, low.y, high.y, low.z, high.z)
                if not all(math.isfinite(v) for v in bounds):
                    raise ValueError("invalid bounding box")
                candidates.append((bounds, key))
            except READ_ERRORS:
                issues.append(f"Could not bound {key[0] or 'design root'}/{key[1]}")
    candidates.sort()
    for i, (box, first) in enumerate(candidates):
        for j in range(i + 1, len(candidates)):
            other, second = candidates[j]
            if other[0] >= box[1]:
                break
            if other[2] >= box[3] or box[2] >= other[3] or other[4] >= box[5] or box[4] >= other[5]:
                continue
            first_targets, second_targets = owners[first], owners[second]
            if mode == "target_vs_visible":
                if bool(first_targets) == bool(second_targets):
                    continue
            elif mode == "between_targets":
                # Both bodies need an explicit owner, and the owners must admit
                # a distinct assignment even when one target includes the other.
                if not first_targets or not second_targets or (len(first_targets) == 1 and first_targets == second_targets):
                    continue
            try:
                volume = overlap_volume(design, bodies[first], bodies[second])
                if volume is None or volume > 0:
                    volumes[(first, second)] = volume
            except READ_ERRORS:
                issues.append(f"Could not check {first[0] or 'design root'}/{first[1]} against "
                              f"{second[0] or 'design root'}/{second[1]}")
    pairs = []
    for (first, second), volume in volumes.items():
        if document_id:
            for key in (first, second):
                label = labels[key]
                if "ref" not in label:
                    label["ref"] = exact_entity_ref(design, document_id, bodies[key])
                    if label["ref"] is None:
                        issues.append(f"Could not reference {key[0] or 'design root'}/{key[1]}")
        pairs.append({"first": labels[first], "second": labels[second], "volume_mm3": volume})
    return mode, len(bodies), pairs, issues


def _bounded_result(document_name, mode, body_count, pairs, issues):
    result = {"document_name": document_name, "scope": mode, "body_count": body_count,
              "complete": not issues, "issues": [], "omitted_issues": len(issues),
              "pairs": [], "omitted_pairs": len(pairs)}
    budget = ResultBudget(result)
    for issue in issues:
        budget.append(result["issues"], issue, "omitted_issues")
    for pair in pairs:
        budget.append(result["pairs"], pair, "omitted_pairs")
    return result

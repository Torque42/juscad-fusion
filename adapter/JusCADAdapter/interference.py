"""Check solid body placements in the design's root assembly context."""
import math

from .distance import root_geometry
from .inspection import InspectionError, READ_ERRORS, resolve_entity
from .result_budget import ResultBudget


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
    return total


def check_interference(doc, tokens):
    design = doc.design
    root = design.rootComponent
    mode = ("all_visible" if not tokens else "target_vs_visible" if len(tokens) == 1 else "between_targets")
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
        except (InspectionError, *READ_ERRORS) as exc:
            issues.append(f"Target {index + 1}: {exc}")
    bodies = {}
    owners = {}
    labels = {}
    seen = set()

    def collect(placement):
        path = placement.fullPathName if placement else None
        for body in (placement.bRepBodies if placement else root.bRepBodies):
            if not body.isSolid:
                continue
            key = body_key(body)
            memberships = {i for i, (kind, value) in targets.items()
                           if (key == value if kind == "body" else
                               path == value or (path and path.startswith(value + "+")))}
            seen.update(memberships)
            if not memberships and (mode == "between_targets" or not body.isVisible
                                    or (placement and not placement.isVisible)):
                continue
            bodies[key] = body
            owners[key] = memberships
            labels[key] = {"body": body.name, "path": path}

    def collect_safely(placement):
        try:
            collect(placement)
        except READ_ERRORS as exc:
            label = placement.fullPathName if placement else "design root"
            issues.append(f"Could not inspect all bodies at {label}: {exc}")

    collect_safely(None)
    for placement in root.allOccurrences:
        collect_safely(placement)
    for i, target in targets.items():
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
            except READ_ERRORS as exc:
                issues.append(f"Could not bound {key[0] or 'design root'}/{key[1]}: {exc}")
    candidates.sort()
    for i, (box, first) in enumerate(candidates):
        for j in range(i + 1, len(candidates)):
            other, second = candidates[j]
            if other[0] >= box[1]:
                break
            if other[2] >= box[3] or box[2] >= other[3] or other[4] >= box[5] or box[4] >= other[5]:
                continue
            if tokens and (owners[first] & owners[second] or not (owners[first] or owners[second])):
                continue
            try:
                volume = overlap_volume(design, bodies[first], bodies[second])
                if volume is None or volume > 0:
                    volumes[(first, second)] = volume
            except READ_ERRORS as exc:
                issues.append(f"Could not check {first[0] or 'design root'}/{first[1]} against "
                              f"{second[0] or 'design root'}/{second[1]}: {exc}")
    result = {"document_name": doc.name, "scope": mode, "body_count": len(bodies),
              "complete": not issues, "issues": [], "omitted_issues": len(issues),
              "pairs": [], "omitted_pairs": len(volumes)}
    budget = ResultBudget(result)
    for issue in issues:
        budget.append(result["issues"], issue, "omitted_issues")
    for (first, second), volume in volumes.items():
        budget.append(result["pairs"], {"first": labels[first], "second": labels[second], "volume_mm3": volume},
                      "omitted_pairs")
    return result

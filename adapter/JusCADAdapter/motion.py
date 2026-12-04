"""Sample one Fusion joint on the CAD thread and restore its original pose."""

import math

from .inspection import InspectionError, resolve_entity
from .interference import check_interference
from .result_budget import ResultBudget


MAX_SAMPLES = 101
TOL = 1e-6


def positions(start, end, step):
    if not all(type(x) in (int, float) and math.isfinite(x) for x in (start, end, step)) or step <= 0:
        raise ValueError("Use finite endpoints and a positive step size")
    if start == end:
        return [start]
    ratio = abs(end - start) / step
    if not math.isfinite(ratio) or ratio > MAX_SAMPLES - 1 + 1e-12:
        raise ValueError(f"A sweep can sample at most {MAX_SAMPLES} positions; use a larger step")
    delta = math.copysign(step, end-start)
    count = max(1, math.ceil(ratio - 1e-12))
    samples = [start + i * delta for i in range(count)] + [end]
    if len(set(samples)) != len(samples):
        raise ValueError("Step is too small to resolve distinct positions")
    return samples


def driver(doc, args, *, joint=None):
    from adsk.fusion import JointTypes, RevoluteJointMotion, SliderJointMotion

    if joint is None:
        joint = resolve_entity(doc.design, args["entity_token"])
    kind = joint.objectType.split("::")[-1]
    if kind not in ("Joint", "AsBuiltJoint"):
        raise ValueError("Select a Fusion joint")
    context = joint.assemblyContext
    if (context.fullPathName if context else None) != args["assembly_path"]:
        raise ValueError("The joint placement has changed; read list_joints again")
    if joint.isSuppressed or (kind == "Joint" and joint.isLocked):
        raise ValueError("The joint is locked or suppressed")
    motion = joint.jointMotion
    if motion.jointType == JointTypes.RevoluteJointType and args["unit"] == "deg":
        m = RevoluteJointMotion.cast(motion)
        return m, "rotationValue", 180 / math.pi, m.rotationLimits
    if motion.jointType == JointTypes.SliderJointType and args["unit"] == "mm":
        m = SliderJointMotion.cast(motion)
        return m, "slideValue", 10, m.slideLimits
    raise ValueError("Use degrees for a revolute joint or millimeters for a slider")


def poses(doc):
    return {o.fullPathName: o.transform2.asArray() for o in doc.design.rootComponent.allOccurrences}


def same_pose(before, after):
    return before.keys() == after.keys() and all(
        len(matrix) == len(after[key]) and all(math.isclose(a, b, rel_tol=0, abs_tol=1e-7)
                                               for a, b in zip(matrix, after[key]))
        for key, matrix in before.items())


def record(doc, value, details):
    overlap = check_interference(doc, [])
    row = {"position": value, "complete": overlap["complete"],
           "omitted_pairs": len(overlap["pairs"]) + overlap["omitted_pairs"], "pairs": [],
           "omitted_issues": len(overlap["issues"]) + overlap["omitted_issues"], "issues": []}
    details.append((row, overlap))
    return row


def check_motion(doc, args):
    try:
        samples = positions(args["start"], args["end"], args["step"])
        motion, attribute, scale, limits = driver(doc, args)
        low, high = min(samples), max(samples)
        if ((limits.isMinimumValueEnabled and low < limits.minimumValue * scale - TOL)
                or (limits.isMaximumValueEnabled and high > limits.maximumValue * scale + TOL)):
            raise ValueError("The requested range exceeds an enabled joint travel limit")
        original = getattr(motion, attribute)
        if not math.isfinite(original):
            raise ValueError("The joint starting position is unavailable")
        original_poses = poses(doc)
        details = []
        baseline = record(doc, original * scale, details)
    except Exception as exc:
        raise InspectionError(f"Sweep did not start: {exc}") from exc

    result = {"unit": args["unit"], "baseline": baseline, "samples": [], "requested_count": len(samples),
              "restored": True, "error": None, "failed_position": None}
    attempted = False
    try:
        for requested in samples:
            if requested == original * scale and not attempted:
                result["samples"].append(dict(baseline))
                # The baseline and sample have independent detail budgets.
                row = result["samples"][-1]
                row.update(pairs=[], issues=[])
                details.append((row, details[0][1]))
                continue
            attempted = True
            setattr(motion, attribute, requested / scale)
            actual = getattr(motion, attribute) * scale
            if not math.isclose(actual, requested, rel_tol=0, abs_tol=TOL):
                raise ValueError(f"Fusion reported {actual:g} {args['unit']} after the move")
            result["samples"].append(record(doc, actual, details))
    except Exception as exc:
        result.update(error=str(exc)[:400], failed_position=requested)
    finally:
        if attempted:
            try:
                setattr(motion, attribute, original)
                result["restored"] = (math.isclose(getattr(motion, attribute) * scale, original * scale,
                                                   rel_tol=0, abs_tol=TOL)
                                      and same_pose(original_poses, poses(doc)))
            except Exception:
                result["restored"] = False

    budget = ResultBudget(result)
    for row, overlap in details:
        for field in ("issues", "pairs"):
            for item in overlap[field]:
                budget.append(row[field], item, "omitted_" + field, counters=row)
    return result

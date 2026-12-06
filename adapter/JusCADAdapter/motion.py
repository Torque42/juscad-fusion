"""Sample one Fusion joint on the CAD thread and restore its original pose."""

import math
from itertools import zip_longest

from .diagnostics import event
from .as_built_placements import AsBuiltJointPlacements, REPEATED, UNVERIFIED
from .inspection import InspectionError, READ_ERRORS, resolve_entity
from .interference import check_interference
from .result_budget import ResultBudget


MAX_SAMPLES = 101
TOL = 1e-6
RANGE_FIELDS = {"start", "end", "step"}


def finite_position(value):
    return type(value) in (int, float) and abs(value) <= 1.7976931348623157e308


def positions(start, end, step):
    if not all(map(finite_position, (start, end, step))) or step <= 0:
        raise ValueError("Use finite endpoints and a positive step size")
    if start == end:
        return [start]
    start, end, step = map(float, (start, end, step))
    if start == end:
        raise ValueError("Step is too small to resolve distinct positions")
    span = end - start
    ratio = abs(span) / step
    if not math.isfinite(ratio) or ratio > MAX_SAMPLES - 1 + 1e-12:
        raise ValueError(f"A sweep can sample at most {MAX_SAMPLES} positions; use a larger step")
    delta = math.copysign(step, span)
    count = max(1, math.ceil(ratio - 1e-12))
    samples = [start + i * delta for i in range(count)] + [end]
    if len(set(samples)) != len(samples):
        raise ValueError("Step is too small to resolve distinct positions")
    return samples


def sample_positions(args):
    if "positions" in args:
        if RANGE_FIELDS & args.keys():
            raise ValueError("Use a range with a positive step or an ordered list of positions")
        samples = args["positions"]
        if not (isinstance(samples, list) and 1 <= len(samples) <= MAX_SAMPLES
                and all(map(finite_position, samples))):
            raise ValueError(f"Provide between 1 and {MAX_SAMPLES} finite sample positions")
        return samples
    if not RANGE_FIELDS <= args.keys():
        raise ValueError("Supply start, end and a positive step, or an ordered list of positions")
    return positions(args["start"], args["end"], args["step"])


def valid_arguments(args):
    identity = {"entity_token", "assembly_path", "unit"}
    if not (isinstance(args, dict) and set(args) - identity in (RANGE_FIELDS, {"positions"})
            and identity <= args.keys()
            and isinstance(args["entity_token"], str) and args["entity_token"].strip()
            and (args["assembly_path"] is None or isinstance(args["assembly_path"], str))
            and args["unit"] in ("deg", "mm")):
        return False
    try:
        sample_positions(args)
        return True
    except ValueError:
        return False


def require_unique_as_built_placement(design, joint, assembly_path):
    try:
        issue = AsBuiltJointPlacements(design.rootComponent).issue(joint, assembly_path)
    except READ_ERRORS:
        issue = UNVERIFIED
    if issue is None:
        return

    if assembly_path is None:
        raise ValueError("Fusion could not verify a placement for this as-built joint. "
                         "Read list_joints again and use a placed joint reference.")
    placement = f'"{assembly_path}"'
    if issue == REPEATED:
        raise ValueError(f"The as-built joint at {placement} belongs to a component with multiple placements. "
                         "Fusion may move a different copy.")
    raise ValueError(f"Fusion could not verify a unique placement for the as-built joint at {placement}. "
                     "Fusion may move a different copy.")


def driver(doc, args, *, joint=None, for_sweep=False):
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
    if for_sweep and kind == "AsBuiltJoint":
        require_unique_as_built_placement(doc.design, joint, args["assembly_path"])
    motion = joint.jointMotion
    if motion.jointType == JointTypes.RevoluteJointType and args["unit"] == "deg":
        m = RevoluteJointMotion.cast(motion)
        return m, "rotationValue", 180 / math.pi, m.rotationLimits
    if motion.jointType == JointTypes.SliderJointType and args["unit"] == "mm":
        m = SliderJointMotion.cast(motion)
        return m, "slideValue", 10, m.slideLimits
    raise ValueError("Use degrees for a revolute joint or millimeters for a slider")


def poses(doc):
    snapshot = {}
    for occurrence in doc.design.rootComponent.allOccurrences:
        path = occurrence.fullPathName
        matrix = occurrence.transform2.asArray()
        if not path or path in snapshot or len(matrix) != 16 or not all(map(math.isfinite, matrix)):
            raise ValueError("Fusion could not verify the assembly placement transforms")
        snapshot[path] = matrix
    return snapshot


def same_transform(before, after):
    return len(before) == len(after) and all(math.isclose(a, b, rel_tol=0, abs_tol=1e-7)
                                             for a, b in zip(before, after))


def same_pose(before, after):
    return before.keys() == after.keys() and all(
        same_transform(matrix, after[path]) for path, matrix in before.items())


def record(doc, value, details):
    overlap = check_interference(doc, [])
    row = {"position": value, "complete": overlap["complete"],
           "omitted_pairs": len(overlap["pairs"]) + overlap["omitted_pairs"], "pairs": [],
           "omitted_issues": len(overlap["issues"]) + overlap["omitted_issues"], "issues": []}
    details.append((row, overlap))
    return row


def check_motion(doc, args):
    try:
        samples = sample_positions(args)
        motion, attribute, scale, limits = driver(doc, args, for_sweep=True)
        low, high = min(samples), max(samples)
        if ((limits.isMinimumValueEnabled and low < limits.minimumValue * scale - TOL)
                or (limits.isMaximumValueEnabled and high > limits.maximumValue * scale + TOL)):
            raise ValueError("The requested range exceeds an enabled joint travel limit")
        original = getattr(motion, attribute)
        original_position = original * scale
        if not math.isfinite(original_position):
            raise ValueError("The joint starting position is unavailable")
        original_poses = poses(doc)
        details = []
        event("motion.baseline", requested_samples=len(samples))
        baseline = record(doc, original_position, details)
    except Exception as exc:
        raise InspectionError(f"Sweep did not start: {exc}") from exc

    result = {"unit": args["unit"], "baseline": baseline, "samples": [], "requested_count": len(samples),
              "restored": True, "error": None, "failed_position": None}
    attempted = False
    previous_requested, previous_poses = None, original_poses
    movements = []
    try:
        for requested in samples:
            if requested == original_position and not attempted:
                # The baseline and sample have independent detail budgets.
                row = dict(baseline, pairs=[], issues=[])
                details.append((row, details[0][1]))
                moved = []
            else:
                attempted = True
                setattr(motion, attribute, requested / scale)
                actual = getattr(motion, attribute) * scale
                if not math.isclose(actual, requested, rel_tol=0, abs_tol=TOL):
                    raise ValueError(f"Fusion reported {actual:g} {args['unit']} after the move")
                achieved_poses = poses(doc)
                if previous_poses.keys() != achieved_poses.keys():
                    raise ValueError("Fusion changed the assembly placement paths during the sweep")
                moved = sorted(path for path, matrix in achieved_poses.items()
                               if not same_transform(previous_poses[path], matrix))
                row = record(doc, actual, details)
                previous_poses = achieved_poses
            # Only the starting position came from a Fusion unit conversion.
            changed = (not math.isclose(requested, original_position, rel_tol=0, abs_tol=math.ulp(original_position))
                       if previous_requested is None else requested != previous_requested)
            row.update(moved_placements=[], omitted_moved_placements=len(moved), no_movement=not moved and changed)
            previous_requested = requested
            result["samples"].append(row)
            movements.append(moved)
    except Exception as exc:
        event("motion.sample_failed", sample_index=len(result["samples"]), error_type=type(exc).__name__)
        result.update(error=str(exc)[:400], failed_position=requested)
    finally:
        if attempted:
            event("motion.restore", completed_samples=len(result["samples"]))
            try:
                setattr(motion, attribute, original)
                result["restored"] = (math.isclose(getattr(motion, attribute) * scale, original_position,
                                                   rel_tol=0, abs_tol=TOL)
                                      and same_pose(original_poses, poses(doc)))
            except Exception:
                result["restored"] = False
            event("motion.restoration_checked", restored=result["restored"])

    budget = ResultBudget(result)
    fields = [(row, field, overlap[field]) for row, overlap in details
              for field in ("issues", "pairs") if overlap[field]]
    fields.extend((row, "moved_placements", moved) for row, moved in zip(result["samples"], movements) if moved)
    # Give every detail list a turn before showing additional items from a long list.
    for batch in zip_longest(*(items for _, _, items in fields)):
        for (row, field, _), item in zip(fields, batch):
            if item is not None:
                budget.append(row[field], item, "omitted_" + field, counters=row)
    return result

"""Set only the requested limits, and verify the joint and assembly after writing."""
import math

from .diagnostics import event
from .inspection import InspectionError, resolve_entity
from .motion import driver, poses, same_pose

BOUNDS = ("minimum", "maximum")
FIELDS = (*BOUNDS, "rest")


def finite(value):
    return type(value) in (float, int) and abs(value) <= 1.7976931348623157e308


def valid_arguments(args):
    return (isinstance(args, dict) and set(args) == {"entity_token", "assembly_path", "unit",
                "minimum", "maximum", "expected"}
            and isinstance(args["entity_token"], str) and bool(args["entity_token"].strip())
            and (args["assembly_path"] is None or isinstance(args["assembly_path"], str))
            and args["unit"] in ("mm", "deg")
            and all(finite(args[k]) or args[k] in ("keep", "remove") for k in BOUNDS)
            and any(args[k] != "keep" for k in BOUNDS)
            and isinstance(args["expected"], dict) and set(args["expected"]) == set(BOUNDS)
            and all(args["expected"][k] is None or finite(args["expected"][k]) for k in BOUNDS))


def snapshot(limits):
    state = {}
    for k in FIELDS:
        enabled = getattr(limits, f"is{k.title()}ValueEnabled")
        value = getattr(limits, k + "Value")
        if type(enabled) is not bool or not finite(value):
            raise ValueError(f"Fusion could not read the {k} setting")
        state[k] = (enabled, value)
    return state


def enabled_bounds(state, scale):
    return {k: state[k][1] * scale if state[k][0] else None for k in BOUNDS}


def close(a, b):
    if a is None or b is None:
        return a is b
    return math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-10)


def apply(limits, state, fields):
    for k in fields:
        flag, attr = f"is{k.title()}ValueEnabled", k + "Value"
        enabled, value = state[k]
        if not enabled and getattr(limits, flag):
            setattr(limits, flag, False)
        if not close(getattr(limits, attr), value):
            setattr(limits, attr, value)
        if getattr(limits, flag) != enabled:
            setattr(limits, flag, enabled)


def set_joint_limits(doc, args):
    try:
        if not valid_arguments(args):
            raise ValueError("Invalid joint limit arguments")
        joint = resolve_entity(doc.design, args["entity_token"])
        motion, attribute, scale, limits = driver(doc, args, joint=joint)
        context = joint.assemblyContext
        if context and doc.design.rootComponent.allOccurrencesByComponent(context.component).count > 1:
            raise ValueError("The joint belongs to a component definition shared by multiple placements")
        before = snapshot(limits)
        bounds = enabled_bounds(before, scale)
        if not all(close(bounds[k], args["expected"][k]) for k in BOUNDS):
            raise ValueError("The limits changed since list_joints; read the joint again")
        unit = args["unit"]
        position = getattr(motion, attribute) * scale
        if not finite(position):
            raise ValueError("Joint position unavailable")
        desired = dict(before)
        for k in BOUNDS:
            action = args[k]
            if action == "remove":
                desired[k] = (False, before[k][1])
            elif action != "keep":
                desired[k] = (True, action / scale)
        low, high = (enabled_bounds(desired, scale)[k] for k in BOUNDS)
        if low is not None and high is not None and low > high:
            raise ValueError("Minimum exceeds maximum")
        if ((low is not None and position < low and not close(position, low))
                or (high is not None and position > high and not close(position, high))):
            raise ValueError(f"The requested limits exclude the current position of {position:g} {unit}")
        original_poses = poses(doc)
    except Exception as exc:
        raise InspectionError(f"Joint limits were not edited: {exc}") from exc

    def different_fields(expected):
        current = snapshot(limits)
        return [key for key in FIELDS if current[key][0] != expected[key][0]
                or not close(current[key][1], expected[key][1])]

    def finish(expected):
        # Fusion may change another limit when enabling the first bound.
        changed = different_fields(expected)
        if changed:
            apply(limits, expected, changed)
        remaining = different_fields(expected)
        if remaining:
            if (unit == "deg" and expected["minimum"][0] != expected["maximum"][0]
                    and any(key in changed for key in BOUNDS)
                    and any(key in remaining and key not in changed for key in BOUNDS)):
                raise ValueError("Fusion changed the opposite hinge bound while applying this edit. "
                                 "Ask the engineer which lower and upper angles to use together.")
            raise ValueError("Fusion returned different joint settings: " + ", ".join(remaining))
        # Editing limits can reset the joint. Restore its original position
        # only after confirming the expected bounds have taken effect.
        if not close(getattr(motion, attribute) * scale, position):
            setattr(motion, attribute, position / scale)
        if (not close(getattr(motion, attribute) * scale, position)
                or not same_pose(original_poses, poses(doc))):
            raise ValueError("Fusion returned a different assembly pose")
        if different_fields(expected):
            raise ValueError("Fusion changed joint settings while restoring the pose")
        return enabled_bounds(expected, scale)

    result = {"unit": unit, "position": position, "before": bounds, "after": None, "reason": None}
    try:
        event("joint_limits.write")
        apply(limits, desired, [k for k in BOUNDS if args[k] != "keep"])
        after = finish(desired)
        return dict(result, status="applied", after=after)
    except Exception as exc:
        try:
            event("joint_limits.restore", error_type=type(exc).__name__)
            apply(limits, before, FIELDS)
            after = finish(before)
            return dict(result, status="restored", after=after, reason=str(exc))
        except Exception as rollback:
            return dict(result, status="inspection_required", reason=f"{exc}. Restoration: {rollback}")

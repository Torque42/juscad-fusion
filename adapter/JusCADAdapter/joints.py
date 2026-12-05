"""Read placed joints from Fusion's two root-context joint collections."""

import math

from .inspection import READ_ERRORS
from .selection import optional_text
from .result_budget import MAX_BYTES, json_size


PAGE_SIZE = 100


def read(get):
    try:
        return get()
    except READ_ERRORS:
        return None


def path(occurrence):
    return occurrence.fullPathName if occurrence is not None else None


def endpoint_names(endpoint, component):
    """Return the chain of occurrence names relative to the joint owner."""
    names = []
    while endpoint is not None:
        names.append(endpoint.name)
        native = endpoint.nativeObject or endpoint
        if native.sourceComponent == component:
            return list(reversed(names))
        endpoint = endpoint.assemblyContext
    return None


def endpoint_path(joint, attribute):
    placement = joint.assemblyContext
    if placement is None:
        return path(getattr(joint, attribute))
    # A placed joint can return endpoints from the first instance of its
    # component. Read its definition and rebase the local occurrence chain.
    names = endpoint_names(getattr(joint.nativeObject, attribute), placement.component)
    return "+".join([placement.fullPathName, *names]) if names else None


def number(value, scale):
    result = value * scale
    return result if math.isfinite(result) else None


def motion_range(motion, slider):
    unit, scale = ("mm", 10) if slider else ("deg", 180 / math.pi)
    value = read(lambda: number(motion.slideValue if slider else motion.rotationValue, scale))
    limits = read(lambda: motion.slideLimits if slider else motion.rotationLimits)
    result = {"unit": unit, "value": value}
    for field, flag, attribute in (("minimum", "isMinimumValueEnabled", "minimumValue"),
                                   ("maximum", "isMaximumValueEnabled", "maximumValue")):
        enabled = read(lambda: getattr(limits, flag))
        # An absent key is a disabled limit; null means its status/value was unreadable.
        if enabled is not False:
            result[field] = read(lambda: number(getattr(limits, attribute), scale)) if enabled else None
    return result


def joint_row(joint, source):
    from adsk.fusion import JointTypes, RevoluteJointMotion, SliderJointMotion

    kinds = {JointTypes.RigidJointType: "rigid", JointTypes.RevoluteJointType: "revolute",
             JointTypes.SliderJointType: "slider", JointTypes.CylindricalJointType: "cylindrical",
             JointTypes.PinSlotJointType: "pin_slot", JointTypes.PlanarJointType: "planar",
             JointTypes.BallJointType: "ball"}
    motion = read(lambda: joint.jointMotion)
    kind = kinds.get(read(lambda: motion.jointType), "unknown")
    row = {"name": read(lambda: joint.name), "source": source, "type": kind,
           "assembly_path": read(lambda: path(joint.assemblyContext)),
           "occurrence_one": read(lambda: endpoint_path(joint, "occurrenceOne")),
           "occurrence_two": read(lambda: endpoint_path(joint, "occurrenceTwo")),
           "locked": read(lambda: joint.isLocked), "suppressed": read(lambda: joint.isSuppressed)}
    if kind == "revolute":
        row["motion"] = motion_range(read(lambda: RevoluteJointMotion.cast(motion)), False)
    elif kind == "slider":
        row["motion"] = motion_range(read(lambda: SliderJointMotion.cast(motion)), True)
    return row


def list_joints(doc, offset, document_id=None):
    root = doc.design.rootComponent
    standard, as_built = root.allJoints, root.allAsBuiltJoints
    total = len(standard) + len(as_built)
    result = {"document_name": doc.name, "total": total, "joints": [], "next_offset": None}
    # Reserve space for the largest possible continuation offset.
    size = json_size({**result, "next_offset": total}) + 4
    for index in range(offset, total):
        if len(result["joints"]) == PAGE_SIZE:
            result["next_offset"] = index
            break
        if index < len(standard):
            joint = standard[index]
            row = joint_row(joint, "standard")
        else:
            joint = as_built[index - len(standard)]
            row = joint_row(joint, "as_built")
        if document_id:
            token = optional_text(joint, "entityToken")
            row["ref"] = {"document_id": document_id, "entity_token": token} if token else None
        size += json_size(row) + 1
        if size > MAX_BYTES:
            if not result["joints"]:
                raise ValueError("A joint entry exceeds the result size limit")
            result["next_offset"] = index
            break
        result["joints"].append(row)
    return result

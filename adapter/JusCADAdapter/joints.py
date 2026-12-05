"""Read placed joints from Fusion's two root-context joint collections."""

import math

from .as_built_placements import AsBuiltJointPlacements, REPEATED, UNVERIFIED
from .inspection import READ_ERRORS
from .selection import optional_text
from .result_budget import MAX_BYTES, json_size


PAGE_SIZE = 100
VALUE_UNAVAILABLE_REASONS = {
    REPEATED: "Fusion can report a sibling placement's position for an as-built joint in a repeated component.",
    UNVERIFIED: "Fusion could not verify a unique placement for this as-built joint.",
}
ORIGIN_TRANSFORMS = {
    "standard": {"occurrence_one": "geometryOneTransform", "occurrence_two": "geometryTwoTransform"},
    "as_built": {"as_built": "transform"},
}
ROTATION = ("rotation", "rotation", "rotationAxisVector")
SLIDE = ("slide", "translation", "slideDirectionVector")
MOTION_AXES = {
    "rigid": (),
    "revolute": (ROTATION,),
    "slider": (SLIDE,),
    "cylindrical": (ROTATION, ("slide", "translation", "rotationAxisVector")),
    "pin_slot": (ROTATION, SLIDE),
    "planar": (("rotation", "rotation", "normalDirectionVector"),
               ("primary_slide", "translation", "primarySlideDirectionVector"),
               ("secondary_slide", "translation", "secondarySlideDirectionVector")),
    "ball": (("pitch", "rotation", "pitchDirectionVector"), ("roll", "rotation", "rollDirectionVector"),
             ("yaw", "rotation", "yawDirectionVector")),
}
CUSTOM_DIRECTIONS = {
    "rotationAxisVector": ("rotationAxis",),
    "slideDirectionVector": ("slideDirection",),
    "normalDirectionVector": ("normalDirection",),
    "primarySlideDirectionVector": ("normalDirection", "primarySlideDirection"),
    "secondarySlideDirectionVector": ("normalDirection", "primarySlideDirection"),
    "pitchDirectionVector": ("pitchDirection",),
    "yawDirectionVector": ("pitchDirection", "yawDirection"),
}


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


def placed_endpoint(endpoint, placement):
    if placement is None:
        return endpoint
    # Walk the definition relative to this placement. Proxy endpoint getters
    # can point to an occurrence under the first placement of the component.
    names = endpoint_names(endpoint, placement.component)
    if not names:
        raise ValueError("Joint endpoint placement unavailable")
    for name in names:
        placement = placement.childOccurrences.itemByName(name)
        if placement is None:
            return None
    return placement


def number(value, scale):
    result = value * scale
    return result if math.isfinite(result) else None


def motion_range(motion, slider, placement_issue):
    unit, scale = ("mm", 10) if slider else ("deg", 180 / math.pi)
    limits = read(lambda: motion.slideLimits if slider else motion.rotationLimits)
    result = {"unit": unit, "value": None}
    if placement_issue is None:
        result["value"] = read(lambda: number(motion.slideValue if slider else motion.rotationValue, scale))
    else:
        result["value_unavailable_reason"] = VALUE_UNAVAILABLE_REASONS[placement_issue]
    for field, flag, attribute in (("minimum", "isMinimumValueEnabled", "minimumValue"),
                                   ("maximum", "isMaximumValueEnabled", "maximumValue")):
        enabled = read(lambda: getattr(limits, flag))
        # An absent key is a disabled limit; null means its status/value was unreadable.
        if enabled is not False:
            result[field] = read(lambda: number(getattr(limits, attribute), scale)) if enabled else None
    return result


def endpoint_frame(joint, attribute, placement):
    original = getattr(joint, attribute)
    placed = placed_endpoint(original, placement)
    if original.fullPathName == placed.fullPathName:
        return ()
    inverse = original.transform2
    if not inverse.invert():
        return None
    return inverse, placed.transform2


def transformed(value, frame):
    if frame is None or any(not value.transformBy(matrix) for matrix in frame):
        return None
    coords = value.asArray()
    return coords if len(coords) == 3 and all(math.isfinite(x) for x in coords) else None


def origin(transform, frame):
    point, *_ = transform.getAsCoordinateSystem()
    coords = transformed(point, frame)
    if coords is not None:
        coords = [x * 10 for x in coords]
        if all(math.isfinite(x) for x in coords):
            return coords
    return None


def direction(motion, attribute, frame):
    coords = transformed(getattr(motion, attribute), frame)
    if coords is None:
        return None
    scale = max(map(abs, coords))
    if not scale:
        return None
    # Keep the norm representable even when the original components are subnormal or near the float limit.
    scaled = [x / scale for x in coords]
    size = math.hypot(*scaled)
    return [x / size for x in scaled]


def as_built_direction(motion, attribute, one, two):
    from adsk.fusion import JointDirections

    # The roll direction is attached to the moving end. Other directions are
    # defined relative to end two, except yaw, which depends on both ends.
    if attribute == "rollDirectionVector":
        return direction(motion, attribute, one)
    if two != () and any(getattr(motion, flag) == JointDirections.CustomJointDirection
                         for flag in CUSTOM_DIRECTIONS[attribute]):
        # A custom reference may be an entity outside either endpoint.
        return None
    vector = direction(motion, attribute, two)
    if attribute == "yawDirectionVector" and vector is not None:
        moving_vector = direction(motion, attribute, one)
        if moving_vector is None or math.dist(vector, moving_vector) > 1e-8:
            return None
    return vector


def joint_geometry(joint, source, kind, motion):
    axes = MOTION_AXES.get(kind)
    definition, one, two = joint, (), ()
    if source == "as_built":
        # Unlike standard joint proxies, nested as-built proxies can return
        # the first instance's geometry and directions for every placement.
        try:
            placement = joint.assemblyContext
        except READ_ERRORS:
            placement = None
            one = two = None
        if placement is not None:
            definition = read(lambda: joint.nativeObject)
            one = read(lambda: endpoint_frame(definition, "occurrenceOne", placement))
            two = read(lambda: endpoint_frame(definition, "occurrenceTwo", placement))
            motion = read(lambda: definition.jointMotion)

    origins = {key: read(lambda: origin(getattr(definition, attribute), one))
               for key, attribute in ORIGIN_TRANSFORMS[source].items()}
    directions = []
    for name, axis_kind, attribute in axes or ():
        if source == "as_built" and (one != () or two != ()):
            vector = read(lambda: as_built_direction(motion, attribute, one, two))
        else:
            vector = read(lambda: direction(motion, attribute, ()))
        directions.append({"name": name, "kind": axis_kind, "direction": vector})
    return {"origins_mm": origins, "motion_axes": directions, "nominal_dof": len(axes) if axes is not None else None}


def joint_row(joint, source, placements):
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
    row.update(joint_geometry(joint, source, kind, motion))
    if kind in ("revolute", "slider"):
        placement_issue = placements.issue(joint, row["assembly_path"]) if source == "as_built" else None
        motion_type = SliderJointMotion if kind == "slider" else RevoluteJointMotion
        row["motion"] = motion_range(read(lambda: motion_type.cast(motion)), kind == "slider", placement_issue)
    return row


def list_joints(doc, offset, document_id=None):
    root = doc.design.rootComponent
    standard, as_built = root.allJoints, root.allAsBuiltJoints
    placements = AsBuiltJointPlacements(root)
    total = len(standard) + len(as_built)
    result = {"document_name": doc.name, "total": total, "joints": [], "next_offset": None}
    # Reserve space for the largest possible continuation offset.
    size = json_size({**result, "next_offset": total}) + 4
    for index in range(offset, total):
        if len(result["joints"]) == PAGE_SIZE:
            result["next_offset"] = index
            break
        if index < len(standard):
            joint = read(lambda: standard[index])
            row = joint_row(joint, "standard", placements)
        else:
            joint = read(lambda: as_built[index - len(standard)])
            row = joint_row(joint, "as_built", placements)
        if document_id:
            token = read(lambda: optional_text(joint, "entityToken"))
            row["ref"] = {"document_id": document_id, "entity_token": token} if token else None
        size += json_size(row) + 1
        if size > MAX_BYTES:
            if not result["joints"]:
                raise ValueError("A joint entry exceeds the result size limit")
            result["next_offset"] = index
            break
        result["joints"].append(row)
    return result

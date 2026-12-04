"""Measure two referenced entities in their common design-root context."""

import math

from .inspection import InspectionError, READ_ERRORS, SUPPORTED, resolve_entity, xyz


def root_geometry(entity, root):
    kind = entity.objectType.split("::")[-1]
    if kind not in SUPPORTED and kind not in {"ConstructionPlane", "ConstructionAxis", "ConstructionPoint"}:
        from adsk.fusion import SketchEntity
        if not SketchEntity.cast(entity):
            raise InspectionError("unsupported_measurement")

    context = entity.assemblyContext
    if context is not None:
        if context.sourceComponent == root:
            return entity
        # The supplied placement can itself be relative to a nested subassembly.
        occurrence = root_geometry(context, root)
        return entity.nativeObject.createForAssemblyContext(occurrence)

    if kind == "Occurrence":
        owner = entity.sourceComponent
    elif kind == "BRepBody":
        owner = entity.parentComponent
    elif kind in ("BRepVertex", "BRepFace", "BRepEdge"):
        owner = entity.body.parentComponent
    elif kind.startswith("Construction"):
        parent = entity.parent
        owner = getattr(parent, "parentComponent", parent)
    else:
        owner = entity.parentSketch.parentComponent
    if owner == root:
        return entity
    placements = root.allOccurrencesByComponent(owner)
    if placements.count != 1:
        raise InspectionError("measurement_placement_required")
    return entity.createForAssemblyContext(placements.item(0))


def measure_distance(doc, manager, first_token, second_token):
    design = doc.design
    geometries = [root_geometry(resolve_entity(design, token), design.rootComponent)
                  for token in (first_token, second_token)]
    units = design.unitsManager
    unit = units.defaultLengthUnits
    scale = units.convert(1, "cm", unit)
    if not math.isfinite(scale) or scale <= 0:
        raise InspectionError("measurement_units_unavailable")
    try:
        measurement = manager.measureMinimumDistance(*geometries)
        distance = measurement.value * scale
        if not math.isfinite(distance) or distance < 0:
            raise ValueError("Invalid minimum distance")
    except READ_ERRORS as exc:
        raise InspectionError("measurement_unavailable") from exc

    def point(attribute):
        try:
            coords = [v * scale for v in xyz(getattr(measurement, attribute))]
            return coords if all(math.isfinite(v) for v in coords) else None
        except READ_ERRORS:
            return None

    return {"document_name": doc.name, "distance": distance, "unit": unit, "coordinate_frame": "design_root",
            "point_one": point("positionOne"), "point_two": point("positionTwo")}

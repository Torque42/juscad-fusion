"""Measure an open design or one occurrence subtree in design-root coordinates."""

import math

from .inspection import InspectionError, READ_ERRORS, resolve_entity, xyz


def get_physical_properties(doc, entity_token=None):
    from adsk.fusion import CalculationAccuracy, Occurrence

    design = doc.design
    root = design.rootComponent
    target, occurrence_path = root, None
    if entity_token is not None:
        target = Occurrence.cast(resolve_entity(design, entity_token))
        if not target or target.sourceComponent != root:
            raise InspectionError("physical_properties_occurrence_required")
        occurrence_path = target.fullPathName

    try:
        # Root-context occurrences already report a design-root center, including descendants.
        properties = target.getPhysicalProperties(CalculationAccuracy.HighCalculationAccuracy)
        mass = properties.mass
        volume = properties.volume * 1000  # cm³ to mm³
        if any(not math.isfinite(value) or value < 0 for value in (mass, volume)):
            raise ValueError("Invalid mass or volume")
        center = [value * 10 for value in xyz(properties.centerOfMass)] if mass > 0 else None
        if center is not None and not all(math.isfinite(value) for value in center):
            raise ValueError("Invalid center of mass")
    except READ_ERRORS as exc:
        raise InspectionError("physical_properties_unavailable") from exc

    return {
        "document_name": doc.name,
        "occurrence_path": occurrence_path,
        "mass": mass,
        "volume": volume,
        "center_of_mass": center,
        "coordinate_frame": "design_root",
        "units": {"mass": "kg", "volume": "mm3", "center_of_mass": "mm"},
    }

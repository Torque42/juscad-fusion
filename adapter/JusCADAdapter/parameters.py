"""Read numeric user and model parameters from a targeted Fusion design."""

import math

import adsk.fusion


PAGE_SIZE = 100


def owning_feature(parameter):
    model_parameter = adsk.fusion.ModelParameter.cast(parameter)
    if model_parameter is None:
        return None
    try:
        creator = model_parameter.createdBy
        name = getattr(creator, "name", None)
        if name:
            return name
        return getattr(getattr(creator, "parentSketch", None), "name", None)
    except RuntimeError:
        return None


def upstream_parameter_names(parameter):
    try:
        inputs = parameter.dependencyParameters
        return [inputs.item(index).name for index in range(inputs.count)]
    except (AttributeError, RuntimeError):
        # Fusion can return a null item or invalidate its native object.
        return None


def parameter_value(parameter, units, unit):
    try:
        value = parameter.value
        if unit:
            value = units.convert(value, "internalUnits", unit)
            # Fusion uses -1 for a conversion error and for a valid negative value.
            if value == -1 and units.convert(1, "internalUnits", unit) == -1:
                return None
        return value if math.isfinite(value) else None
    except RuntimeError:
        return None


def list_parameters(doc, offset):
    design = doc.design
    parameters = design.allParameters
    count = parameters.count
    rows = []
    next_offset = None
    for index in range(offset, count):
        parameter = parameters.item(index)
        if parameter.valueType != adsk.fusion.ParameterValueTypes.NumericParameterValueType:
            continue
        if len(rows) == PAGE_SIZE:
            next_offset = index
            break
        unit = parameter.unit
        rows.append({
            "name": parameter.name,
            "expression": parameter.expression,
            "depends_on": upstream_parameter_names(parameter),
            "value": parameter_value(parameter, design.unitsManager, unit),
            "unit": unit or None,
            "owning_feature": owning_feature(parameter),
        })
    return {"document_name": doc.name, "parameters": rows, "next_offset": next_offset}

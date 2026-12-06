"""Apply one numeric expression on Fusion's main thread and verify its rebuild."""

import math
from dataclasses import dataclass

import adsk.fusion

from .diagnostics import event
from .parameters import parameter_value


def timeline_health(design):
    states = adsk.fusion.FeatureHealthStates
    health = {}
    for index, item in enumerate(design.timeline):
        state = item.healthState
        if state in (states.WarningFeatureHealthState, states.ErrorFeatureHealthState):
            level = "error" if state == states.ErrorFeatureHealthState else "warning"
            health[(index, item.name)] = (level, item.errorOrWarningMessage)
        else:
            health[(index, item.name)] = (state, "")
    return health


def new_issues(before, after):
    result = []
    for key, (level, message) in after.items():
        if level not in ("warning", "error"):
            continue
        old = before.get(key)
        if old == (level, message) or (old and old[0] == "error" and level == "warning"):
            continue
        result.append({"index": key[0], "feature": key[1], "severity": level, "message": message})
    return result


def read_parameter(design, parameter):
    unit = parameter.unit
    value = parameter_value(parameter, design.unitsManager, unit)
    if value is None:
        raise ValueError("Could not read the evaluated parameter value.")
    return {"expression": parameter.expression, "value": value, "unit": unit or None}


@dataclass
class ParameterEdit:
    design: object
    parameter: object
    before: dict
    baseline: dict
    after: dict | None = None
    issues: list | None = None

    def reply(self, status, **details):
        return {"status": status, "before": self.before, **details}

    def restore(self, **details):
        event("parameter.restore")
        try:
            self.parameter.expression = self.before["expression"]
            if not self.design.computeAll():
                raise ValueError("Fusion did not finish restoring the design.")
            current = read_parameter(self.design, self.parameter)
            if (current["expression"] != self.before["expression"] or current["unit"] != self.before["unit"]
                    or not math.isclose(current["value"], self.before["value"], rel_tol=1e-9, abs_tol=1e-10)):
                raise ValueError(f"Inspect the restored parameter: {current}")
            health = timeline_health(self.design)
            unresolved = new_issues(self.baseline, health)
            # Also verify that features affected by the edit still exist and returned to baseline.
            for issue in self.issues or ():
                index, name = issue["index"], issue["feature"]
                key = (index, name)
                if key not in health or health[key] != self.baseline.get(key):
                    raise ValueError(f"Inspect timeline feature {name}.")
            if unresolved:
                return self.reply("restoration_failed", remaining_issues=unresolved, **details)
            return self.reply("restored", current=current, **details)
        except Exception as exc:
            return self.reply("restoration_failed", restoration_error=str(exc), **details)

    def apply(self, expression):
        event("parameter.write")
        try:
            self.parameter.expression = expression
        except Exception as exc:
            try:
                if read_parameter(self.design, self.parameter) == self.before:
                    return self.reply("rejected", reason=str(exc))
            except Exception:
                pass  # The write outcome is uncertain. Attempt a verified restoration.
            return self.restore(reason=str(exc))
        try:
            event("parameter.rebuild")
            computed = self.design.computeAll()
            self.after = read_parameter(self.design, self.parameter)
            self.issues = new_issues(self.baseline, timeline_health(self.design))
            if not computed or any(issue["severity"] == "error" for issue in self.issues):
                return self.restore(reason="rebuild_failed", issues=self.issues)
            status = "warning_pending" if self.issues else "applied"
            return self.reply(status, current=self.after, issues=self.issues)
        except Exception as exc:
            return self.restore(reason=str(exc))

    def resolve(self, decision, active_command):
        if not self.parameter.isValid:
            return self.reply("parameter_changed", reason="original_parameter_unavailable")
        expression = self.parameter.expression
        if expression != self.after["expression"]:
            return self.reply("parameter_changed", expected_expression=self.after["expression"],
                              current_expression=expression)
        if decision == "keep":
            return self.reply("kept", current=read_parameter(self.design, self.parameter), issues=self.issues)
        if active_command != "SelectCommand":
            return self.reply("warning_pending", current=self.after, issues=self.issues,
                              reason="fusion_command_active", command_id=active_command)
        return self.restore(decision=decision)


def start_edit(doc, arguments):
    design = doc.design
    parameter = design.allParameters.itemByName(arguments["name"])
    if parameter is None or parameter.name != arguments["name"]:
        return {"status": "rejected", "reason": "parameter_not_found"}, None
    if parameter.valueType != adsk.fusion.ParameterValueTypes.NumericParameterValueType:
        return {"status": "rejected", "reason": "parameter_not_numeric"}, None
    before = read_parameter(design, parameter)
    if before["expression"] != arguments["expected_expression"]:
        return {"status": "stale_expression", "current": before}, None
    edit = ParameterEdit(design, parameter, before, timeline_health(design))
    result = edit.apply(arguments["expression"])
    return result, edit if result["status"] == "warning_pending" else None

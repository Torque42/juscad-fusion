"""Wire result for a page of numeric Fusion parameters."""

from typing import Literal

from pydantic import Field, FiniteFloat, model_validator

from .tool_results import ToolResultField


class Parameter(ToolResultField):
    name: str = Field(min_length=1)
    depends_on: list[str] | None = None  # Older adapters omit this field.
    expression: str
    value: FiniteFloat | None
    unit: str | None
    owning_feature: str | None


class ParameterPage(ToolResultField):
    document_name: str
    parameters: list[Parameter] = Field(max_length=100)
    next_offset: int | None = Field(gt=0)


class ParameterReading(ToolResultField):
    expression: str
    value: FiniteFloat
    unit: str | None


class FeatureIssue(ToolResultField):
    index: int = Field(ge=0)
    feature: str
    severity: Literal["error", "warning"]
    message: str


class EditResult(ToolResultField):
    status: Literal["applied", "kept", "warning_pending", "restored", "parameter_changed",
                    "restoration_failed", "inspection_required", "rejected", "stale_expression"]
    before: ParameterReading | None = None
    current: ParameterReading | None = None
    issues: list[FeatureIssue] = Field(default_factory=list)
    remaining_issues: list[FeatureIssue] = Field(default_factory=list)
    reason: str | None = None
    command_id: str | None = None
    decision: Literal["restore", "cancel"] | None = None
    current_expression: str | None = None
    expected_expression: str | None = None
    restoration_error: str | None = None

    @model_validator(mode="after")
    def check_outcome(self):
        if self.status in ("applied", "kept", "restored", "warning_pending") and not (self.before and self.current):
            raise ValueError("Missing parameter readback")
        if self.status == "warning_pending" and (not self.issues or any(i.severity != "warning" for i in self.issues)):
            raise ValueError("Missing warning or unresolved feature error")
        return self


def edit_message(result, name, document):
    label = f"{name} in {document}"
    outcome = result["status"]
    if outcome == "restored":
        current = result["current"]
        answer = f'Restored {label} to {current["expression"]} ({current["value"]:g} {current["unit"] or "unitless"}).'
        issues = result.get("issues", [])
        if issues:
            answer += " " + " ".join(f'{i["feature"]}: {i["message"]}' for i in issues)
        elif result.get("reason"):
            answer += " Fusion reported: " + result["reason"]
        return answer, None
    if outcome == "parameter_changed":
        expression = result.get("current_expression")
        details = f"Its current expression is {expression}." if expression is not None else "The original parameter is unavailable."
        return None, f"The pending edit to {label} ended. {details} Your changes were preserved."
    if outcome in ("inspection_required", "restoration_failed"):
        details = result.get("restoration_error") or result.get("reason") or ""
        issues = " ".join(f'{i["feature"]}: {i["message"]}' for i in result.get("remaining_issues", []))
        return None, f"Inspect {label} before retrying. Fusion could not verify the edit outcome. {details} {issues}".strip()
    reason = result.get("reason", "the expression changed since it was read")
    if reason == "fusion_command_active":
        reason = f'finish the active Fusion command ({result.get("command_id")}) and retry'
    return None, f"Fusion did not apply the edit to {label}: {reason}."

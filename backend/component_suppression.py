"""Validate scoped references and observed component suppression outcomes."""

from pydantic import Field

from .tool_results import EntityRef, ToolResultField, fits_result_budget


SUPPRESSION_ID_PATTERN = "^[0-9a-f]{32}$"


class SuppressionRef(ToolResultField):
    document_id: str = Field(min_length=1)
    suppression_id: str = Field(pattern=SUPPRESSION_ID_PATTERN)


class FileSuppressionRef(ToolResultField):
    file_id: str = Field(min_length=1)
    suppression_id: str = Field(pattern=SUPPRESSION_ID_PATTERN)


class SuppressionResult(ToolResultField):
    path: str = Field(min_length=1)
    suppressed: bool
    changed: bool
    ref: SuppressionRef | EntityRef
    siblings_verified: int = Field(ge=0)


def valid_suppression(result, target, args):
    try:
        if not fits_result_budget(result):
            return False
        edit = SuppressionResult.model_validate(result)
        requested = args["ref"]
        if edit.ref.document_id != target or edit.suppressed != args["suppressed"]:
            return False
        if "suppression_id" in requested:
            return isinstance(edit.ref, SuppressionRef) and edit.ref.suppression_id == requested["suppression_id"]
        return isinstance(edit.ref, SuppressionRef) or not (edit.changed or edit.suppressed)
    except (ValueError, TypeError, KeyError, RecursionError):
        return False

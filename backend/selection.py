"""Validate the live selection as a single document-scoped snapshot."""

from pydantic import Field

from .tool_results import EntityRef, ToolResultField, fits_result_budget


class SelectedItem(ToolResultField):
    type: str = Field(min_length=1)
    label: str | None
    ref: EntityRef | None


class SelectionResult(ToolResultField):
    document_id: str | None = Field(min_length=1)
    document_name: str | None
    total: int = Field(ge=0)
    items: list[SelectedItem]
    omitted: int = Field(ge=0)


def valid_selection(result):
    try:
        if not fits_result_budget(result):
            return False
        selection = SelectionResult.model_validate(result)
    except (ValueError, TypeError, RecursionError):
        return False
    if selection.total != len(selection.items) + selection.omitted:
        return False
    if selection.document_id is None:
        return selection.document_name is None and selection.total == 0
    return selection.document_name is not None and all(
        item.ref is None or item.ref.document_id == selection.document_id for item in selection.items
    )

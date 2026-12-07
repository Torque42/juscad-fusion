"""Validate discovered physical materials and confirmed body assignments."""

from typing import Literal

from pydantic import Field, FiniteFloat

from .bounding_boxes import MAX_OFFSET
from .tool_results import ToolResultField, fits_result_budget, valid_preview_id


class MaterialRef(ToolResultField):
    library_id: str = Field(min_length=1)
    material_id: str = Field(min_length=1)


class MaterialEntry(MaterialRef):
    library_name: str = Field(min_length=1)
    material_name: str = Field(min_length=1)
    exact: bool


class MaterialPage(ToolResultField):
    entries: list[MaterialEntry] = Field(max_length=50)
    total: int = Field(ge=0)
    unreadable: int = Field(ge=0)
    next_offset: int | None = Field(gt=0, le=MAX_OFFSET)


class MaterialAssignment(MaterialRef):
    status: Literal["preview", "already_assigned", "assigned"]
    document_name: str = Field(min_length=1)
    body_name: str = Field(min_length=1)
    previous_material_name: str = Field(min_length=1)
    material_name: str = Field(min_length=1)
    library_name: str = Field(min_length=1)
    affected_placements: list[str]
    previous_mass_kg: FiniteFloat = Field(ge=0)
    mass_kg: FiniteFloat = Field(ge=0)
    change_id: str | None


def valid_material_search(result, args):
    try:
        page = MaterialPage.model_validate(result)
        offset = args["offset"]
        end = offset + len(page.entries)
        keys = {(row.library_id, row.material_id) for row in page.entries}
        expected_next = end if end < page.total else None
        return (fits_result_budget(result) and len(page.entries) <= max(0, page.total - offset)
                and len(keys) == len(page.entries) and page.next_offset == expected_next
                and (page.next_offset is None or bool(page.entries)))
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


def valid_material_assignment(result, args):
    try:
        parsed = MaterialAssignment.model_validate(result)
        ref = args["material_ref"]
        expected = args["expected_change_id"]
        if (not fits_result_budget(result) or parsed.library_id != ref["library_id"] or parsed.material_id != ref["material_id"]
                or not valid_preview_id(parsed.change_id) or not all(path.strip() for path in parsed.affected_placements)
                or len(set(parsed.affected_placements)) != len(parsed.affected_placements)):
            return False
        if expected is not None:
            return parsed.status == "assigned" and parsed.change_id == expected
        if parsed.mass_kg != parsed.previous_mass_kg:
            return False
        if parsed.status == "already_assigned":
            return parsed.change_id is None and parsed.material_name == parsed.previous_material_name
        return parsed.status == "preview" and parsed.change_id is not None
    except (ValueError, TypeError, KeyError, RecursionError):
        return False

"""Common wire types and encoding for Fusion tool results."""

import json
import re

from pydantic import BaseModel, ConfigDict, Field


def model_json(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def valid_preview_id(value):
    return value is None or isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


class ToolResultField(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class EntityRef(ToolResultField):
    document_id: str = Field(min_length=1)
    entity_token: str = Field(min_length=1)


class FileEntityRef(ToolResultField):
    file_id: str = Field(min_length=1)
    entity_token: str = Field(min_length=1)


def ref_scope_matches(ref, document_id, file_id):
    if file_id is not None:
        return isinstance(ref, FileEntityRef) and ref.file_id == file_id
    return isinstance(ref, EntityRef) and ref.document_id == document_id


def fits_result_budget(value):
    return len(model_json(value).encode("utf-8")) <= 32 * 1024

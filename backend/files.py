"""Wire results for saved design discovery and verified replacement."""
from typing import Literal

from pydantic import Field

from .tool_results import ToolResultField


class DesignEntry(ToolResultField):
    kind: Literal["design"]
    name: str
    path: str
    file_id: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    version: int = Field(ge=1)


class FolderEntry(ToolResultField):
    kind: Literal["folder"]
    name: str
    path: str
    folder_id: str = Field(min_length=1)


class CataloguePage(ToolResultField):
    project: str
    project_id: str
    folder_id: str
    entries: list[DesignEntry | FolderEntry] = Field(max_length=100)
    next_offset: int | None
    unreadable_collections: int = Field(ge=0)


class Replacement(ToolResultField):
    before: str
    after: str
    version_id: str
    siblings_verified: int = Field(ge=0)

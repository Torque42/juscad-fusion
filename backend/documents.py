"""Document identities shared by adapter inventory events and live tool results."""

from pydantic import BaseModel, ConfigDict, Field, model_validator


DOCUMENT_STATUS_FIELDS = ("is_saved", "is_modified", "is_read_only")


class Document(BaseModel):
    model_config = ConfigDict(strict=True)
    # Inventory events use "id"; agent-facing tool results use "document_id".
    id: str = Field(validation_alias="document_id", min_length=1)
    name: str
    is_saved: bool | None = None
    is_modified: bool | None = None
    is_read_only: bool | None = None


class DocumentInventory(BaseModel):
    model_config = ConfigDict(strict=True)
    active_document_id: str | None
    documents: list[Document]

    @property
    def active_document(self) -> Document | None:
        return next((doc for doc in self.documents if doc.id == self.active_document_id), None)

    @model_validator(mode="after")
    def check_ids(self):
        ids = {doc.id for doc in self.documents}
        if len(ids) != len(self.documents):
            raise ValueError("Duplicate document ID")
        if self.active_document_id is not None and self.active_document_id not in ids:
            raise ValueError("Active document missing from list")
        return self

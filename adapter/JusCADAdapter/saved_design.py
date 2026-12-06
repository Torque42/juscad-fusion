"""Borrow a live design or open a temporary background document by file lineage."""

from contextlib import contextmanager

import adsk.fusion

from .diagnostics import event
from .inspection import InspectionError


def file_for(doc):
    return doc.dataFile if doc and doc.isValid else None


def release_background(app, file_id, background_documents):
    item, active_on_open = background_documents[file_id]
    try:
        # Fusion can give the engineer the same handle if they open the file
        # after a failed close. Leave that document in their hands.
        if item.isValid and not item.isVisible and (active_on_open or item != app.activeDocument):
            event("design.background_close")
            item.close(False)
            if item.isValid:
                raise InspectionError("Fusion could not close the background design")
    except RuntimeError as exc:
        raise InspectionError("Fusion could not close the background design") from exc
    del background_documents[file_id]


@contextmanager
def saved_design(app, file_id, background_documents):
    if file_id in background_documents:
        # Dispose of a leftover hidden version before looking for a live document.
        release_background(app, file_id, background_documents)

    opened = list(app.documents)
    matches = []
    for item in opened:
        doc = adsk.fusion.FusionDocument.cast(item)
        file = file_for(doc)
        if file and file.id == file_id:
            matches.append(doc)
    if len(matches) > 1:
        raise InspectionError("Multiple open designs share this saved file ID. Choose an open design.")
    if matches:
        event("design.borrow_open")
        yield matches[0]
        return

    try:
        file = app.data.findFileById(file_id)
        if not file or file.id != file_id or file.fileExtension.casefold() != "f3d":
            raise InspectionError("Saved Fusion design is unavailable")
        latest = file.latestVersion
        if not latest:
            raise InspectionError("The latest saved Fusion design is unavailable")
        opened = list(app.documents)
        previous_active = app.activeDocument
        event("design.background_open")
        item = app.documents.open(latest, False)
    except RuntimeError as exc:
        raise InspectionError("Fusion could not open the saved design in the background") from exc
    if not item:
        raise InspectionError("Fusion could not open the saved design in the background")

    # An open may return an existing document. Never close a borrowed document.
    owned = item not in opened
    event("design.open_resolved", owned=owned)
    if owned:
        # With no tabs open, Fusion reports the hidden document as active.
        background_documents[file_id] = (item, item == app.activeDocument)
    try:
        doc = adsk.fusion.FusionDocument.cast(item)
        file = file_for(doc)
        if not file or file.id != file_id:
            raise InspectionError("Fusion did not open the requested saved design")
        if owned and (doc.isVisible or file.versionId != latest.versionId
                      or (previous_active is not None and item == app.activeDocument)):
            raise InspectionError("Fusion did not open the latest saved design in the background")
        yield doc
    finally:
        if owned:
            release_background(app, file_id, background_documents)

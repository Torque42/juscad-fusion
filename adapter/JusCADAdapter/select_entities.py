"""Set the ordinary UI selection on Fusion's main thread."""

from .diagnostics import event
from .inspection import InspectionError, READ_ERRORS, resolve_entity
from .selection import read_selection


class ActivationRequired(Exception):
    pass


def selection_document(resolve, ui, *, activate):
    doc = resolve()
    if not activate:
        if not doc.isActive:
            raise ActivationRequired("target_inactive")
        return doc
    if ui.activeCommand != "SelectCommand":
        raise ActivationRequired("fusion_command_active")
    if not doc.isActive:
        try:
            doc.activate()
        except READ_ERRORS:
            # Resolve again to distinguish a closed target from a failed switch.
            resolve()
            raise ActivationRequired("activation_failed") from None
        doc = resolve()
        if not doc.isActive:
            raise ActivationRequired("activation_failed")
    return doc


def entities(selections):
    return [selections.item(i).entity for i in range(selections.count)]


def require_context(doc, ui, *, action="selecting"):
    if not doc.isActive:
        raise ValueError(f"activate the target design before {action}")
    if ui.activeCommand != "SelectCommand":
        raise ValueError(f"finish the current Fusion command before {action}")


def select_entities(doc, document_id, ui, tokens, *, append=False):
    try:
        require_context(doc, ui)
        requested = []
        for token in tokens:
            entity = resolve_entity(doc.design, token)
            if entity in requested:
                raise ValueError("two references identify the same entity")
            requested.append(entity)
        selections = ui.activeSelections
        previous = entities(selections)
        additions = [entity for entity in requested if entity not in previous] if append else requested
        expected = previous + additions if append else requested
    except Exception as exc:
        raise InspectionError(f"Selection did not start: {exc}") from exc

    attempted = []
    try:
        if previous != expected:
            event("selection.write", count=len(additions), append=append)
            if not append and previous and not selections.clear():
                raise ValueError("Clear failed")
            for entity in additions:
                require_context(doc, ui)
                attempted.append(entity)
                if not selections.add(entity):
                    raise ValueError("Entity refused")
            require_context(doc, ui)
            if entities(selections) != expected:
                raise ValueError("Selection readback differs")
        return read_selection(document_id, doc.name, selections, status="applied")
    except Exception as exc:
        event("selection.restore", error_type=type(exc).__name__)
        try:
            require_context(doc, ui)
            if append:
                # An original UI selection may be impossible to re-add programmatically.
                for entity in reversed(attempted):
                    require_context(doc, ui)
                    try:
                        selections.removeByEntity(entity)
                    except (RuntimeError, ValueError):
                        continue
            elif entities(selections) != previous:
                selections.clear()
                for entity in previous:
                    require_context(doc, ui)
                    try:
                        selections.add(entity)
                    except (RuntimeError, ValueError):
                        continue
        except (RuntimeError, ValueError):
            pass
        if not doc.isActive or ui.activeCommand != "SelectCommand":
            raise InspectionError("Selection could not be verified after the Fusion context changed") from exc
        status = "restored" if entities(selections) == previous else "partially_restored"
        return read_selection(document_id, doc.name, selections, status=status)

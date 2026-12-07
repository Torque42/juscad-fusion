"""Keep a bounded set of confirmed edit scopes in the local adapter session."""

import re
from collections import OrderedDict
from secrets import token_hex

from .inspection import InspectionError, resolve_entity


def valid_preview_id(value):
    return value is None or isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


class EditPreviews:
    def __init__(self):
        self.plans = OrderedDict()

    def matches(self, preview_id, signature, design, entities):
        plan = self.plans.get(preview_id)
        if plan is None or plan[0] != signature or plan[1].keys() != entities.keys():
            return False
        try:
            return all(resolve_entity(design, token) == entities[key] for key, token in plan[1].items())
        except InspectionError:
            return False

    def remember(self, signature, design, entities):
        for preview_id in reversed(self.plans):
            if self.matches(preview_id, signature, design, entities):
                self.plans.move_to_end(preview_id)
                return preview_id
        tokens = {key: entity.entityToken for key, entity in entities.items()}
        if any(not token or resolve_entity(design, token) != entities[key] for key, token in tokens.items()):
            raise ValueError("Fusion could not identify every entity in the proposed edit.")
        preview_id = token_hex(32)
        self.plans[preview_id] = (signature, tokens)
        if len(self.plans) > 64:
            self.plans.popitem(last=False)
        return preview_id

    def discard(self, preview_id):
        self.plans.pop(preview_id, None)

"""Track the serialized size of a bounded Fusion tool result."""

import json


MAX_BYTES = 32 * 1024


def json_size(value):
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


class ResultBudget:
    def __init__(self, result):
        self.result = result
        self.size = json_size(result)
        if self.size > MAX_BYTES:
            raise ValueError("Required metadata exceeds the tool result budget")

    def append(self, items, item, counter, *, counters=None):
        # Account for the comma, the item, and the changing omission-count digits.
        counters = self.result if counters is None else counters
        old = counters[counter]
        delta = bool(items) + json_size(item) + len(str(old - 1)) - len(str(old))
        if self.size + delta > MAX_BYTES:
            return False
        items.append(item)
        counters[counter] = old - 1
        self.size += delta
        return True

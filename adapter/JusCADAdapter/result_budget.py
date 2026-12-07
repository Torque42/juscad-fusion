"""Track the serialized size of a bounded Fusion tool result."""

import json
from .diagnostics import event


MAX_BYTES = 32 * 1024


def json_size(value):
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


class ResultBudget:
    def __init__(self, result, *, max_bytes=MAX_BYTES):
        self.result = result
        self.max_bytes = max_bytes
        self.size = json_size(result)
        self.reported_truncation = False
        if self.size > self.max_bytes:
            event("result.metadata_over_budget", required_bytes=self.size, limit_bytes=self.max_bytes)
            raise ValueError("Required metadata exceeds the tool result budget")

    def append(self, items, item, counter=None, *, counters=None):
        # Account for the comma, the item, and the changing omission-count digits.
        counters = self.result if counters is None else counters
        delta = bool(items) + json_size(item)
        if counter is not None:
            old = counters[counter]
            delta += len(str(old - 1)) - len(str(old))
        if self.size + delta > self.max_bytes:
            if not self.reported_truncation:
                event("result.truncated", omission_counter=counter, used_bytes=self.size,
                      next_item_bytes=delta, limit_bytes=self.max_bytes)
                self.reported_truncation = True
            return False
        items.append(item)
        if counter is not None:
            counters[counter] = old - 1
        self.size += delta
        return True

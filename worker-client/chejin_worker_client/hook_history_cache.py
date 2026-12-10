"""Disposable history receipts; durable history/journals remain authoritative.

Bounds are on retained UTF-8 payload bytes, not a claim about process RSS.
Eviction is a cache miss: it never acknowledges, discards or repeats an action.
"""
from collections import OrderedDict
from collections.abc import MutableMapping
import json
import time

MAX_ENTRIES = 64
MAX_BYTES = 8 * 1024 * 1024
MAX_ENTRY_BYTES = 256 * 1024
TTL_SECONDS = 30


class HistoryReceiptCache(MutableMapping):
    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._entries = OrderedDict()
        self.payload_bytes = 0

    def _drop(self, key):
        entry = self._entries.pop(key)
        self.payload_bytes -= len(entry[2])

    def prune(self, allowed_keys=None):
        now = self._clock()
        for key, (_, captured, _) in list(self._entries.items()):
            if now - captured >= TTL_SECONDS or (allowed_keys is not None and key not in allowed_keys):
                self._drop(key)

    def __getitem__(self, key):
        self.prune()
        barrier, captured, encoded = self._entries[key]
        self._entries.move_to_end(key)
        return barrier, captured, json.loads(encoded)

    def for_poll(self, key, barrier, binding):
        entry = self.get(key)  # __getitem__ prunes expired entries.
        if entry is None or entry[0] != barrier:
            return None
        receipt = entry[2]
        if receipt.get('reason_code') == 'HOOK_HISTORY_ORDER_UNRESOLVED':
            # Only reuse the server's current waiting receipt in an idle poll.
            # No callback, pending work, or new receipt can inherit this wait.
            if (receipt.get('history_ready') is not False or binding.get('history_ready', True)
                    or barrier[1] or binding.get('batch_ids')
                    or binding.get('voice_jobs') or binding.get('retained_voice_jobs')
                    or not binding.get('pending_order_receipt_id')
                    or binding['pending_order_receipt_id'] != receipt.get('history_receipt_id')):
                return None
            return receipt
        return receipt if binding.get('history_ready', True) else None

    def __setitem__(self, key, value):
        self.prune()
        if key in self._entries:
            self._drop(key)
        barrier, captured, receipt = value
        if self._clock() - captured >= TTL_SECONDS:
            return
        if receipt.get('history_ready') is False and receipt.get('reason_code') == 'HOOK_HISTORY_ORDER_UNRESOLVED':
            receipt = {k: receipt[k] for k in ('history_ready', 'reason_code', 'history_receipt_id') if k in receipt}
        # Stop encoding at the per-entry budget; no second unbounded receipt
        # copy or long-lived Python object graph. The caller still uses receipt.
        encoded = bytearray()
        try:
            for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':')).iterencode(receipt):
                raw = chunk.encode('utf-8')
                if len(encoded) + len(raw) > MAX_ENTRY_BYTES:
                    return
                encoded.extend(raw)
        except (TypeError, ValueError, UnicodeError):
            return  # Cache admission cannot replace a business validation result.
        while self._entries and (len(self._entries) >= MAX_ENTRIES or self.payload_bytes + len(encoded) > MAX_BYTES):
            self._drop(next(iter(self._entries)))
        self._entries[key] = (barrier, captured, bytes(encoded))
        self.payload_bytes += len(encoded)

    def __delitem__(self, key):
        self._drop(key)

    def __iter__(self):
        self.prune()
        return iter(self._entries)

    def __len__(self):
        self.prune()
        return len(self._entries)

    def clear(self):
        self._entries.clear()
        self.payload_bytes = 0

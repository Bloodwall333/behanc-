"""Simple bounded in-process TTL cache; correctness never depends on it."""
import time

class TTLCache:
    def __init__(self, size=256, ttl=300):
        self.items = {}
        self.size = size
        self.ttl = ttl

    def get(self, key):
        record = self.items.get(key)
        if record and record[0] > time.monotonic():
            return record[1]
        self.items.pop(key, None)
        return None

    def set(self, key, value):
        # MG41_RUNTIME_SHIP: updating a key never evicts another valid key.
        now = time.monotonic()
        self.prune(now=now)
        if key not in self.items and len(self.items) >= self.size:
            self.items.pop(next(iter(self.items)))
        self.items[key] = (now + self.ttl, value)

    def invalidate(self, key=None):
        self.items.pop(key, None) if key is not None else self.items.clear()

    def prune(self, *, now=None):
        now = time.monotonic() if now is None else now
        keys = [key for key, value in self.items.items() if value[0] <= now]
        for key in keys: self.items.pop(key, None)
        return len(keys)

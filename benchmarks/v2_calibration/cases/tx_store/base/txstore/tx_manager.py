from .storage import KVStorage
from .wal import WriteAheadLog


class TransactionStore:
    def __init__(self) -> None:
        self._storage = KVStorage()
        self._wal = WriteAheadLog()
        self._in_tx = False

    def begin(self) -> None:
        if self._in_tx:
            raise RuntimeError("transaction already active")
        self._in_tx = True
        self._wal.clear()

    def put(self, key: str, value: object, tags: set[str] | None = None) -> None:
        if self._in_tx:
            self._wal.record(key, self._storage.data.get(key))
        self._storage.put(key, value, tags)

    def delete(self, key: str) -> None:
        if self._in_tx:
            self._wal.record(key, self._storage.data.get(key))
        self._storage.delete(key)

    def savepoint(self, name: str) -> None:
        if not self._in_tx:
            raise RuntimeError("no active transaction")
        self._wal.mark_savepoint(name)

    def rollback_to(self, name: str) -> None:
        if not self._in_tx:
            raise RuntimeError("no active transaction")
        if name not in self._wal.savepoints:
            raise KeyError(name)
        target_len = self._wal.savepoints[name]
        # Buggy: restores data directly without updating by_tag and leaves newer savepoints intact.
        while len(self._wal.undo) > target_len:
            key, previous = self._wal.undo.pop()
            if previous is None:
                self._storage.data.pop(key, None)
            else:
                self._storage.data[key] = previous

    def rollback(self) -> None:
        if not self._in_tx:
            raise RuntimeError("no active transaction")
        while self._wal.undo:
            key, previous = self._wal.undo.pop()
            if previous is None:
                self._storage.delete(key)
            else:
                self._storage.put(key, previous[0], previous[1])
        self._wal.clear()
        self._in_tx = False

    def commit(self) -> None:
        if not self._in_tx:
            raise RuntimeError("no active transaction")
        self._wal.clear()
        self._in_tx = False

    def get(self, key: str) -> object | None:
        entry = self._storage.data.get(key)
        return entry[0] if entry is not None else None

    def find_by_tag(self, tag: str) -> set[str]:
        return self._storage.find_by_tag(tag)

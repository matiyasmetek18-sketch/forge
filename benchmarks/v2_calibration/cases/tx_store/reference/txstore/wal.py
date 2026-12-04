class WriteAheadLog:
    def __init__(self) -> None:
        self.undo: list[tuple[str, object]] = []
        self.savepoints: dict[str, int] = {}
        self.savepoint_order: list[str] = []

    def record(self, key: str, previous: tuple[object, set[str]] | None) -> None:
        if previous is None:
            self.undo.append((key, None))
        else:
            self.undo.append((key, (previous[0], set(previous[1]))))

    def mark_savepoint(self, name: str) -> None:
        if name in self.savepoints:
            self.savepoint_order = [sp for sp in self.savepoint_order if sp != name]
        self.savepoints[name] = len(self.undo)
        self.savepoint_order.append(name)

    def discard_after(self, name: str) -> int:
        target_len = self.savepoints[name]
        idx = self.savepoint_order.index(name)
        for sp in self.savepoint_order[idx + 1:]:
            self.savepoints.pop(sp, None)
        self.savepoint_order = self.savepoint_order[:idx + 1]
        return target_len

    def clear(self) -> None:
        self.undo.clear()
        self.savepoints.clear()
        self.savepoint_order.clear()

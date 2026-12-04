class WriteAheadLog:
    def __init__(self) -> None:
        self.undo: list[tuple[str, object]] = []
        self.savepoints: dict[str, int] = {}

    def record(self, key: str, previous: tuple[object, set[str]] | None) -> None:
        if previous is None:
            self.undo.append((key, None))
        else:
            self.undo.append((key, (previous[0], set(previous[1]))))

    def mark_savepoint(self, name: str) -> None:
        self.savepoints[name] = len(self.undo)

    def clear(self) -> None:
        self.undo.clear()
        self.savepoints.clear()

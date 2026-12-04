class KVStorage:
    def __init__(self) -> None:
        self.data: dict[str, tuple[object, set[str]]] = {}
        self.by_tag: dict[str, set[str]] = {}

    def put(self, key: str, value: object, tags: set[str] | None = None) -> None:
        tag_set = set(tags or ())
        old = self.data.get(key)
        if old is not None:
            for tag in old[1]:
                self.by_tag.get(tag, set()).discard(key)
        self.data[key] = (value, tag_set)
        for tag in tag_set:
            self.by_tag.setdefault(tag, set()).add(key)

    def delete(self, key: str) -> None:
        old = self.data.pop(key, None)
        if old is not None:
            for tag in old[1]:
                self.by_tag.get(tag, set()).discard(key)

    def find_by_tag(self, tag: str) -> set[str]:
        return set(self.by_tag.get(tag, set()))

class Connection:
    def __init__(self, conn_id: int) -> None:
        self.conn_id = conn_id
        self.closed = False
        self.dirty = False

    def close(self) -> None:
        self.closed = True

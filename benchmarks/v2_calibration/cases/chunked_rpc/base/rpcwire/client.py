from .codec import ProtocolError, decode_response, encode_request
from .framing import FrameDecoder


class RpcClient:
    def __init__(self) -> None:
        self._decoder = FrameDecoder()
        self._next_id = 1
        self._pending: list[int] = []
        self._results: dict[int, object] = {}

    def send_request(self, method: str, params: dict[str, object] | None = None) -> tuple[int, bytes]:
        req_id = self._next_id
        self._next_id += 1
        self._pending.append(req_id)
        frame = FrameDecoder.encode(encode_request(req_id, method, params or {}))
        return req_id, frame

    def feed(self, chunk: bytes) -> list[int]:
        completed: list[int] = []
        for payload in self._decoder.feed(chunk):
            msg = decode_response(payload)
            if not self._pending:
                raise ProtocolError(f"unexpected response: {msg['id']}")
            # Buggy: assumes FIFO order instead of matching msg["id"] against pending requests.
            req_id = self._pending.pop(0)
            if "error" in msg and msg["error"] is not None:
                self._results[req_id] = RuntimeError(str(msg["error"]))
            else:
                self._results[req_id] = msg.get("result")
            completed.append(req_id)
        return completed

    def get_result(self, req_id: int) -> object:
        if req_id not in self._results:
            raise KeyError(req_id)
        value = self._results[req_id]
        if isinstance(value, Exception):
            raise value
        return value

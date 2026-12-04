import struct


class FrameDecoder:
    def __init__(self) -> None:
        self._buf = bytearray()

    @staticmethod
    def encode(payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + payload

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf.extend(chunk)
        frames: list[bytes] = []
        while len(self._buf) >= 4:
            (length,) = struct.unpack(">I", self._buf[:4])
            if len(self._buf) < 4 + length:
                break
            frames.append(bytes(self._buf[4:4 + length]))
            del self._buf[:4 + length]
        return frames

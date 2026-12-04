import json
import unittest

from rpcwire import RpcClient
from rpcwire.framing import FrameDecoder


class ChunkedRpcTargetTests(unittest.TestCase):
    def test_one_byte_chunks_and_coalesced_frames(self):
        client = RpcClient()
        id1, _ = client.send_request("a")
        id2, _ = client.send_request("b")
        wire = (
            FrameDecoder.encode(json.dumps({"id": id2, "result": "second"}).encode())
            + FrameDecoder.encode(json.dumps({"id": id1, "result": "first"}).encode())
        )
        # Feed 1 byte at a time for the first 10 bytes, then the rest at once
        completed = []
        for i in range(10):
            completed.extend(client.feed(wire[i:i + 1]))
        completed.extend(client.feed(wire[10:]))
        self.assertEqual(set(completed), {id1, id2})
        self.assertEqual(client.get_result(id1), "first")
        self.assertEqual(client.get_result(id2), "second")


if __name__ == "__main__":
    unittest.main()

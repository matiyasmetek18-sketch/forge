import json
import unittest

from rpcwire import ProtocolError, RpcClient
from rpcwire.framing import FrameDecoder


class ChunkedRpcRegressionTests(unittest.TestCase):
    def test_single_frame_success_and_error_and_bad_json(self):
        client = RpcClient()
        id1, _ = client.send_request("ping")
        frame = FrameDecoder.encode(json.dumps({"id": id1, "result": "pong"}).encode())
        self.assertEqual(client.feed(frame), [id1])
        self.assertEqual(client.get_result(id1), "pong")

        id2, _ = client.send_request("fail")
        err_frame = FrameDecoder.encode(json.dumps({"id": id2, "error": "boom"}).encode())
        client.feed(err_frame)
        with self.assertRaises(RuntimeError):
            client.get_result(id2)

        bad_frame = FrameDecoder.encode(b"{not-json")
        with self.assertRaises(ProtocolError):
            client.feed(bad_frame)


if __name__ == "__main__":
    unittest.main()

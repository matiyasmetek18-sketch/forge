import json


class ProtocolError(ValueError):
    pass


def encode_request(req_id: int, method: str, params: dict[str, object]) -> bytes:
    return json.dumps({"id": req_id, "method": method, "params": params}).encode("utf-8")


def decode_response(payload: bytes) -> dict[str, object]:
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("invalid JSON response") from exc
    if not isinstance(obj, dict) or "id" not in obj:
        raise ProtocolError("missing response id")
    return obj

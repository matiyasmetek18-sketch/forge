from .resolver import resolve_env


def _coerce(value: object, expected_type: str) -> object:
    if expected_type == "str":
        if not isinstance(value, str):
            raise TypeError("expected str")
        return value
    if expected_type == "int":
        if isinstance(value, bool):
            raise TypeError("expected int, got bool")
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            return int(value)
        raise TypeError("expected int")
    if expected_type == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.lower()
            if lowered in {"true", "1", "yes"}:
                return True
            if lowered in {"false", "0", "no"}:
                return False
        raise TypeError("expected bool")
    raise ValueError(f"unknown schema type: {expected_type}")


def load_config(
    raw: dict[str, object],
    schema: dict[str, dict[str, object]],
    env: dict[str, str] | None = None,
) -> dict[str, object]:
    env = env or {}
    unknown = set(raw) - set(schema)
    if unknown:
        raise ValueError(f"unknown keys: {sorted(unknown)}")
    resolved = resolve_env(raw, env)
    out: dict[str, object] = {}
    for key, spec in schema.items():
        if key in resolved:
            value = _coerce(resolved[key], str(spec["type"]))
        elif "default" in spec:
            value = _coerce(spec["default"], str(spec["type"]))
        elif spec.get("required", True):
            raise ValueError(f"missing required key: {key}")
        else:
            continue
        if "min" in spec and value < spec["min"]:
            raise ValueError(f"{key} below minimum")
        if "max" in spec and value > spec["max"]:
            raise ValueError(f"{key} above maximum")
        out[key] = value
    return out

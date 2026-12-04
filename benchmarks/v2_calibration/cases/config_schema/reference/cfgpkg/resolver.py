from .tokenizer import expand_placeholders


def resolve_env(raw: dict[str, object], env: dict[str, str]) -> dict[str, object]:
    cache: dict[str, str] = {}
    visiting: set[str] = set()

    def resolve_var(name: str, default: str | None) -> str:
        if name in cache:
            return cache[name]
        if name in visiting:
            raise ValueError(f"cyclic env reference: {name}")
        if name in env:
            # Literal env values must not be re-expanded, except self-reference guard if needed.
            return env[name]
        if name in raw and isinstance(raw[name], str):
            visiting.add(name)
            try:
                val = expand_placeholders(raw[name], resolve_var)
            finally:
                visiting.remove(name)
            cache[name] = val
            return val
        if default is not None:
            return default
        raise KeyError(f"missing environment variable: {name}")

    resolved: dict[str, object] = {}
    for key, value in raw.items():
        if isinstance(value, str):
            visiting.add(key)
            try:
                resolved[key] = expand_placeholders(value, resolve_var)
            finally:
                visiting.remove(key)
            cache[key] = str(resolved[key])
        else:
            resolved[key] = value
    return resolved

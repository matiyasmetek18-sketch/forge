from .tokenizer import expand_placeholders


def resolve_env(raw: dict[str, object], env: dict[str, str]) -> dict[str, object]:
    resolved: dict[str, object] = {}

    def lookup(name: str, default: str | None) -> str:
        if name in env:
            return env[name]
        if default is not None:
            return default
        raise KeyError(f"missing environment variable: {name}")

    for key, value in raw.items():
        if isinstance(value, str):
            resolved[key] = expand_placeholders(value, lookup)
        else:
            resolved[key] = value
    return resolved

import re

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::([^}]*))?\}")


def expand_placeholders(text: str, lookup) -> str:
    # Buggy: unescapes $$ first, turning $${VAR} into ${VAR}, then expands.
    unescaped = text.replace("$$", "$")
    current = unescaped
    while True:
        replaced = _VAR_RE.sub(lambda m: lookup(m.group(1), m.group(2)), current)
        if replaced == current:
            return replaced
        current = replaced

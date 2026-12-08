"""Find one top-level JSON verdict object inside a reviewer's final text.

Both reviewer modes use this. A model may wrap its verdict in prose or a code fence;
that is tolerated. Ambiguity is not: competing candidates, a candidate nested in another
value, or a malformed/unterminated JSON container that mentions a verdict key all fail.
"""
from __future__ import annotations

import json
import re

_CLOSERS = {"[": "]", "{": "}"}


def _container_end(text: str, start: int) -> int | None:
    """End of the bracket container opened at ``start``; None if it never closes cleanly."""
    stack = []
    quoted = escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in _CLOSERS:
            stack.append(char)
        elif char in "]}":
            if not stack or _CLOSERS[stack.pop()] != char:
                return None
            if not stack:
                return index + 1
    return None


def _starts_like_json(text: str, start: int) -> bool:
    """A JSON object opens with a key or closes at once; prose brackets usually do not."""
    following = text[start + 1:].lstrip()[:1]
    return following in ('"', "}") if text[start] == "{" else following in ("{", "[", '"', "]")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Reviewer verdict has a duplicate JSON key: {key!r}")
        value[key] = item
    return value


_JSON_ESCAPES = frozenset('"\\/bfnrtu')


def _escape_stray_backslashes(segment: str) -> str:
    """Inside string literals, turn a backslash that starts no JSON escape into a literal one."""
    out = []
    quoted = False
    index = 0
    while index < len(segment):
        char = segment[index]
        if quoted and char == "\\":
            following = segment[index + 1:index + 2]
            if following and following in _JSON_ESCAPES:
                out.append(char + following)
                index += 2
                continue
            out.append("\\\\")
        else:
            if char == '"':
                quoted = not quoted
            out.append(char)
        index += 1
    return "".join(out)


def _decode(segment: str) -> object:
    """Strict JSON first, then tolerate raw control characters and stray backslashes in strings.

    Long reviewer notes sometimes carry literal newlines or markdown escapes such as ``\\(``
    inside a string. The structure is unchanged and nothing is inferred from prose.
    """
    try:
        return json.loads(segment, object_pairs_hook=_unique_object)
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(segment, strict=False, object_pairs_hook=_unique_object)
    except json.JSONDecodeError:
        return json.loads(_escape_stray_backslashes(segment), strict=False, object_pairs_hook=_unique_object)


def extract_single_verdict(text: str, keys: tuple[str, ...]) -> dict:
    """Return the only top-level object that carries any of ``keys``."""
    mentions_key = re.compile(r'"(?:' + "|".join(map(re.escape, keys)) + r')"\s*:')
    candidates = []
    index = 0
    while index < len(text):
        if text[index] not in _CLOSERS:
            index += 1
            continue
        end = _container_end(text, index)
        if end is None:
            # Prose such as "[1250, 1300)" never closes; truncated JSON may hold a verdict.
            if _starts_like_json(text, index) and mentions_key.search(text, index):
                raise ValueError("Reviewer response contains an unterminated verdict")
            index += 1
            continue
        segment = text[index:end]
        try:
            value = _decode(segment)
        except json.JSONDecodeError as error:
            # A malformed enclosing object cannot donate a nested verdict.
            if mentions_key.search(segment):
                raise ValueError("Reviewer response contains a malformed verdict") from error
            index = end
            continue
        if isinstance(value, dict) and any(key in value for key in keys):
            candidates.append(value)
        index = end
    if len(candidates) != 1:
        raise ValueError("Reviewer response must contain exactly one unambiguous top-level verdict")
    return candidates[0]

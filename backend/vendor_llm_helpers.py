"""A copy of ``kiro_crew.llm_helpers._extract_json_of_type`` at Kiro Crew 1986455cecc7.

Kiro Crew is Apache-2.0, as this app is. An agent's reply often wraps the JSON it was
asked for in prose or a code fence, and this pulls that value out. The statements
below are the host's, unchanged; the docstrings and comments are this app's own.
``tests/test_vendored_host_helpers.py`` holds the copy equal to the installed Kiro
Crew; when that test fails, re-copy from the installed Kiro Crew and update the
provenance sha above.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

_JSON_DECODER = json.JSONDecoder()


def _extract_json_of_type(
    text: str,
    expected_type: type | tuple[type, ...],
    prefer: Callable[[Any], bool] | None = None,
) -> dict | list | None:
    """The first top-level JSON value of *expected_type* in *text*, or None.

    The scan tries a decode at every ``{`` and ``[`` in order, so a stray brace in the
    prose before the payload does not end it, and a value nested inside an earlier
    top-level value is never returned on its own.

    With *prefer*, the answer is a value *prefer* accepts, and only when every such
    value in the text is equal; two different ones give None, because picking one
    (say, a worked example ahead of the real payload) is worse than no answer. When
    *prefer* accepts none, the first value of the type is the answer.
    """
    preferred: list[dict | list] = []
    fallback: dict | list | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # Both delimiters are tried in text order: a leading array of the wrong type is
        # decoded and stepped over whole, so an object inside it is never a match.
        if ch not in "{[":
            i += 1
            continue
        try:
            data, end = _JSON_DECODER.raw_decode(text, i)
        except RecursionError:
            # Nesting too deep for the decoder ends the whole scan with None: a scan cut
            # short cannot show that a preferred value is the only one.
            return None
        except json.JSONDecodeError:
            i += 1
            continue
        if isinstance(data, expected_type):
            if prefer is None:
                return data  # type: ignore[return-value]
            if prefer(data):
                preferred.append(data)
            elif fallback is None:
                fallback = data  # type: ignore[assignment]
        # A complete value that is not the answer is stepped over in full.
        i = end
    if preferred:
        first = preferred[0]
        if all(candidate == first for candidate in preferred[1:]):
            return first
        return None
    return fallback

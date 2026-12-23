"""A copy of ``kiro_crew.subprocess_utf8.UTF8_TEXT`` at Kiro Crew 1986455cecc7.

Kiro Crew is Apache-2.0, as this app is. The app splats this mapping into its
text-mode subprocess calls, so a child's output is read as UTF-8 on every platform
and a byte that is not UTF-8 is read as U+FFFD instead of failing the call. The
statement below is the host's, unchanged. ``tests/test_vendored_host_helpers.py``
holds it equal to the installed Kiro Crew; when that test fails, re-copy from the
installed Kiro Crew and update the provenance sha above.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, Mapping

UTF8_TEXT: Mapping[str, Any] = MappingProxyType(
    {"text": True, "encoding": "utf-8", "errors": "replace"}
)

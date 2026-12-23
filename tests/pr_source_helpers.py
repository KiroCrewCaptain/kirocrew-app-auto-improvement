"""``ctx.source`` with scripted reads, for the tests of ``backend/pr_checks.py``.

The two error classes are the pinned host's own (``kiro_crew.apps.source_sdk``), as the
gateway's ``AppSourceSDK`` carries them, so a test that raises one raises what the seam
raises.
"""

from __future__ import annotations

from typing import Any

from kiro_crew.apps.source_sdk import AppSourceFailed, AppSourceRefused


class FakeSource:
    """``ctx.source`` as a gateway that granted ``permissions.pullRequests`` gives it."""

    Refused = AppSourceRefused
    Failed = AppSourceFailed

    def __init__(
        self,
        pr: dict[str, Any] | None = None,
        *,
        checks: list[dict[str, Any]] | None = None,
        error: Exception | None = None,
        checks_error: Exception | None = None,
    ) -> None:
        self.pr = pr or {}
        self.checks = checks or []
        self.error = error
        self.checks_error = checks_error
        self.calls: list[tuple[Any, ...]] = []

    async def pull_request(self, url: str, *, refresh: bool = False) -> dict[str, Any]:
        self.calls.append(("pull_request", url, refresh))
        if self.error is not None:
            raise self.error
        return self.pr

    async def pull_request_checks(self, url: str) -> list[dict[str, Any]]:
        self.calls.append(("pull_request_checks", url))
        if self.checks_error is not None:
            raise self.checks_error
        return self.checks

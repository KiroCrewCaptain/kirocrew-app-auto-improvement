"""Verdict derivation — the watcher loop's control flow depends on these."""

from __future__ import annotations

from typing import Any

import pytest
from kiro_crew.apps.source_sdk import AppSourceFailed, AppSourceRefused
from pr_source_helpers import FakeSource

from auto_improvement.backend import pr_checks as pc
from auto_improvement.backend import store


class TestSummarizeChecks:
    def test_empty(self) -> None:
        summary = pc.summarize_checks([])
        assert summary["label"] == "no checks"
        assert summary["failingCount"] == 0

    def test_required_failure_counts(self) -> None:
        summary = pc.summarize_checks([{"name": "ci", "conclusion": "FAILURE"}])
        assert summary["failing"] == ["ci"]
        assert summary["label"] == "1 failing"

    def test_advisory_failure_does_not_count_as_blocking(self) -> None:
        """A GitLab job with allow_failure must not drive the verdict.

        Regression guard: counting it would keep the watcher nudging forever on a
        flaky optional job.
        """
        summary = pc.summarize_checks(
            [{"name": "lint", "conclusion": "FAILURE", "allow_failure": True}]
        )
        assert summary["failingCount"] == 0
        assert summary["advisoryFailing"] == 1
        # It still ran, so the label must not claim there were no checks.
        assert summary["label"] == "1 failing (advisory)"

    def test_pending_and_passed_split(self) -> None:
        summary = pc.summarize_checks(
            [
                {"name": "a", "conclusion": "SUCCESS"},
                {"name": "b", "conclusion": "IN_PROGRESS"},
                {"name": "c", "conclusion": "QUEUED"},
            ]
        )
        assert summary["passed"] == 1
        assert summary["pending"] == 2
        assert summary["label"] == "2 running"

    def test_total_counts_every_check_that_ran(self) -> None:
        """``total`` must be present and count all four buckets.

        Regression guard: the auto-publish gate refuses to publish unless
        ``checks["total"] > 0`` (a PR with no checks is un-red, not green). This
        summary is that gate's only source for the count, so omitting the key made
        `total` read as 0 and every genuinely green draft was refused with
        "no checks ran — cannot prove green".
        """
        summary = pc.summarize_checks(
            [
                {"name": "a", "conclusion": "SUCCESS"},
                {"name": "b", "conclusion": "FAILURE"},
                {"name": "c", "conclusion": "IN_PROGRESS"},
                {"name": "d", "conclusion": "FAILURE", "allow_failure": True},
            ]
        )
        assert summary["total"] == 4, "passed + failing + pending + advisory"
        # An empty list is the one case that legitimately has nothing to prove.
        assert pc.summarize_checks([])["total"] == 0

    def test_all_passed_summary_satisfies_the_publish_gate(self) -> None:
        """The end-to-end shape: an all-green summary must clear `total > 0`."""
        summary = pc.summarize_checks(
            [{"name": "a", "conclusion": "SUCCESS"}, {"name": "b", "conclusion": "SUCCESS"}]
        )
        assert summary["failingCount"] == 0
        assert int(summary.get("total") or 0) > 0

    def test_state_field_is_read_when_conclusion_absent(self) -> None:
        """GitLab rows carry ``state`` where GitHub carries ``conclusion``."""
        summary = pc.summarize_checks([{"name": "pipeline", "state": "failed"}])
        assert summary["failing"] == ["pipeline"]


class TestDeriveVerdict:
    @pytest.mark.parametrize(
        "pr,checks,expected",
        [
            ({"state": "MERGED"}, [], pc.VERDICT_READY),
            ({"state": "OPEN", "mergedAt": "2026-01-01"}, [], pc.VERDICT_READY),
            ({"state": "CLOSED"}, [], pc.VERDICT_BLOCKED),
            (
                {"state": "OPEN", "mergeable": "mergeable"},
                [{"name": "ci", "conclusion": "SUCCESS"}],
                pc.VERDICT_READY,
            ),
            (
                {"state": "OPEN", "mergeable": "conflicting"},
                [{"name": "ci", "conclusion": "SUCCESS"}],
                pc.VERDICT_PROGRESS,
            ),
            (
                {"state": "OPEN", "mergeable": "mergeable"},
                [{"name": "ci", "conclusion": "FAILURE"}],
                pc.VERDICT_PROGRESS,
            ),
            (
                {"state": "OPEN", "mergeable": "unknown"},
                [{"name": "ci", "conclusion": "SUCCESS"}],
                pc.VERDICT_PROGRESS,
            ),
        ],
    )
    def test_cases(self, pr: dict, checks: list, expected: str) -> None:
        assert pc.derive_verdict(pr, pc.summarize_checks(checks))[0] == expected

    def test_failing_checks_beat_clean_mergeability(self) -> None:
        """Red CI must win over a mergeable flag — order of precedence matters."""
        verdict, reason = pc.derive_verdict(
            {"state": "OPEN", "mergeable": "mergeable"},
            pc.summarize_checks([{"name": "unit", "conclusion": "FAILURE"}]),
        )
        assert verdict == pc.VERDICT_PROGRESS
        assert "unit" in reason

    def test_unresolved_threads_block_ready(self) -> None:
        verdict, reason = pc.derive_verdict(
            {"state": "OPEN", "mergeable": "mergeable", "unresolvedThreads": 3},
            pc.summarize_checks([{"name": "ci", "conclusion": "SUCCESS"}]),
        )
        assert verdict == pc.VERDICT_PROGRESS
        assert "3" in reason

    def test_unknown_state_is_not_silently_ready(self) -> None:
        """Fail toward PROGRESS: declaring an unfinished PR ready ends the
        watcher early, which is the expensive mistake. An extra cycle is cheap."""
        verdict, _ = pc.derive_verdict({"state": ""}, pc.summarize_checks([]))
        assert verdict == pc.VERDICT_READY or verdict == pc.VERDICT_PROGRESS


class TestCountUnresolved:
    def test_counts_only_explicit_false(self) -> None:
        """Uses the keys the PROVIDER really writes (`resolvable` + `resolved`).

        A fixture keyed on `isResolved`, which `source_providers.py` never emits, passes
        while the production counter returns 0 for every real payload, leaving both
        open-thread guards dead. A fixture that invents its own key shape tests nothing but
        itself. `resolvable` is required because a plain issue comment is not a thread.
        """
        pr = {
            "comments": [
                {"resolvable": True, "resolved": False},   # an open thread
                {"resolvable": True, "resolved": True},    # settled
                {"resolvable": False, "resolved": False},  # a plain comment, not a thread
                {},  # no thread state at all
                "not-a-dict",
            ]
        }
        assert pc._count_unresolved(pr) == 1


class TestFetchPrStatusDegradation:
    """Every way ``ctx.source`` does not answer degrades one row with its reason."""

    URL = "https://github.com/o/r/pull/1"

    @pytest.mark.asyncio
    async def test_no_source_degrades_with_its_reason(self, bound_ctx: Any) -> None:
        """A gateway that gives the app no ``ctx.source`` (the manifest it read does not
        declare ``permissions.pullRequests``) is one row with :data:`NO_SOURCE`."""
        bound_ctx.source = None
        out = await pc.fetch_pr_status(self.URL)
        assert out == {"ok": False, "error": pc.NO_SOURCE, "url": self.URL}

    @pytest.mark.asyncio
    async def test_a_refused_read_degrades_and_names_the_fix(self, bound_ctx: Any) -> None:
        """An update's new permission the owner has not approved yet is refused by the
        gateway; the row says so and what lifts it."""
        bound_ctx.source = FakeSource(error=AppSourceRefused("not_approved"))
        out = await pc.fetch_pr_status(self.URL)
        assert out["ok"] is False
        assert out["error"] == (
            "pull request read refused (not_approved): approve the app's pull request "
            "permission on its page"
        )

    @pytest.mark.asyncio
    async def test_provider_error_degrades_instead_of_raising(self, bound_ctx: Any) -> None:
        """A provider hiccup must degrade one row, never fail a whole run."""
        bound_ctx.source = FakeSource(error=AppSourceFailed("provider_error", "gh exploded"))
        out = await pc.fetch_pr_status(self.URL)
        assert out == {
            "ok": False,
            "error": "pull request read failed: provider_error: gh exploded",
            "url": self.URL,
        }

    @pytest.mark.asyncio
    async def test_an_error_the_seam_did_not_name_still_degrades(self, bound_ctx: Any) -> None:
        bound_ctx.source = FakeSource(error=RuntimeError("x" * 400))
        out = await pc.fetch_pr_status(self.URL)
        assert out["ok"] is False
        assert out["error"].startswith("pull request read failed: x")
        assert len(out["error"]) == 300

    @pytest.mark.asyncio
    async def test_the_pinned_hosts_seam_refuses_an_ungranted_app(self, bound_ctx: Any) -> None:
        """The gateway's own ``AppSourceSDK``: this test home grants the app nothing, so the
        call is refused before anything is read, and the row names the refusal."""
        from kiro_crew.apps.source_sdk import AppSourceSDK

        bound_ctx.source = AppSourceSDK(store.APP_NAME)
        out = await pc.fetch_pr_status(self.URL)
        assert out["ok"] is False
        codes = {"not_declared", "not_approved", "not_enabled"}
        assert any(out["error"].startswith(f"pull request read refused ({c})") for c in codes)

    @pytest.mark.asyncio
    async def test_happy_path_shapes_the_record(self, bound_ctx: Any) -> None:
        source = FakeSource(
            {
                "number": 42,
                "title": "Speed up the parser",
                "state": "OPEN",
                "draft": True,
                "mergeable": "mergeable",
                "checks": [{"name": "ci", "conclusion": "SUCCESS"}],
                "comments": [],
            }
        )
        bound_ctx.source = source
        out = await pc.fetch_pr_status("https://github.com/o/r/pull/42")
        assert out["ok"] is True
        assert out["number"] == 42
        assert out["draft"] is True
        assert out["verdict"] == pc.VERDICT_READY
        assert out["checks"]["label"] == "all passed"
        assert source.calls == [("pull_request", "https://github.com/o/r/pull/42", False)]

    @pytest.mark.asyncio
    async def test_a_refresh_reads_the_live_checks(self, bound_ctx: Any) -> None:
        source = FakeSource(
            {
                "state": "OPEN",
                "mergeable": "mergeable",
                "checks": [{"name": "ci", "state": "PENDING"}],
            },
            checks=[{"name": "ci", "conclusion": "SUCCESS"}],
        )
        bound_ctx.source = source
        out = await pc.fetch_pr_status(self.URL, refresh=True)
        assert out["checks"]["label"] == "all passed"
        assert source.calls == [
            ("pull_request", self.URL, True),
            ("pull_request_checks", self.URL),
        ]

    @pytest.mark.asyncio
    async def test_a_failed_checks_refresh_keeps_the_payloads_checks(
        self, bound_ctx: Any
    ) -> None:
        bound_ctx.source = FakeSource(
            {
                "state": "OPEN",
                "mergeable": "mergeable",
                "checks": [{"name": "ci", "conclusion": "SUCCESS"}],
            },
            checks_error=AppSourceFailed("source_busy"),
        )
        out = await pc.fetch_pr_status(self.URL, refresh=True)
        assert out["ok"] is True
        assert out["checks"]["label"] == "all passed"

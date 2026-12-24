"""A start is refused at once while a permission it needs waits for the owner.

The gateway is a real HTTP server here, so the app's read of its own row goes over the
wire with the app's token, as it does in the gateway. What is pinned:

* the row keys read are the gateway's own;
* a run start and a watcher start are refused with the reason before anything starts, and
  start as before once it is approved or when the row cannot be read;
* an automatic watcher sweep reads no pull request and starts nothing while one waits.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from test_ai_backend_routes_coverage import FakeLifecycle, FakeRegistry, FakeSupervisor
from test_ai_backend_routes_coverage import _json_of, _request

from auto_improvement.backend import (
    permission_wait,
    pr_checks,
    pr_watchers,
    progress,
    routes,
    runner,
    store,
)
from auto_improvement.spine import turn_pool

FP = "abc123"
PR = "https://github.com/o/r/pull/1"
WAITS = {"approved": False, "staged": True}
APPROVED = {"approved": True, "staged": False}


class Gateway:
    """The gateway route the app calls, and what reached it."""

    def __init__(self) -> None:
        self.row: dict[str, Any] = {"unattendedGrant": APPROVED, "pullRequestsGrant": APPROVED}
        self.row_status = 200
        self.cookies: list[dict[str, str]] = []

    async def read_row(self, request: web.Request) -> web.Response:
        self.cookies.append(dict(request.cookies))
        return web.json_response(self.row, status=self.row_status)


@pytest_asyncio.fixture
async def gateway(bound_ctx: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Gateway]:
    fake = Gateway()
    app = web.Application()
    app.router.add_get("/api/apps/auto-improvement", fake.read_row)
    server = TestServer(app)
    await server.start_server()

    async def _token() -> str:
        return "app-token"

    monkeypatch.setattr(bound_ctx, "gateway_origin", lambda: f"http://127.0.0.1:{server.port}")
    monkeypatch.setattr(bound_ctx, "app_token", _token)
    monkeypatch.setattr(bound_ctx, "lifecycle", FakeLifecycle())
    try:
        yield fake
        expected = {f"mc_token_{server.port}": "app-token"}
        assert all(cookies == expected for cookies in fake.cookies)
    finally:
        await server.close()


@pytest.fixture
def supervisor(monkeypatch: pytest.MonkeyPatch) -> FakeSupervisor:
    fake = FakeSupervisor()
    monkeypatch.setattr(runner, "get_supervisor", lambda: fake)
    return fake


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> FakeRegistry:
    """A fake registry over one filed pull request, with the automatic sweep on and due."""
    fake = FakeRegistry()
    fake.should = True
    monkeypatch.setattr(pr_watchers, "get_registry", lambda: fake)
    monkeypatch.setattr(pr_watchers, "sweep_orphan_clones", lambda: 0)
    monkeypatch.setattr(
        progress, "read_findings", lambda: [{"fp": FP, "pr": PR, "status": "filed"}]
    )
    store.write_json_atomic(store.config_path(), {"watcherAutoStart": True})
    return fake


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def _fetch(url: str, *, refresh: bool = False) -> dict[str, Any]:
        seen.append(url)
        return {"ok": True, "url": url}

    monkeypatch.setattr(pr_checks, "fetch_pr_status", _fetch)
    return seen


def test_the_row_keys_are_the_gateways() -> None:
    from kiro_crew.apps.pull_requests_grant import PULL_REQUESTS
    from kiro_crew.apps.unattended_grant import UNATTENDED

    assert permission_wait.ROW_KEYS == {
        UNATTENDED.family: UNATTENDED.row_key,
        PULL_REQUESTS.family: PULL_REQUESTS.row_key,
    }


@pytest.mark.asyncio
class TestRunStart:
    async def test_a_waiting_permission_refuses_the_start_with_its_reason(
        self, gateway: Gateway, supervisor: FakeSupervisor
    ) -> None:
        gateway.row["unattendedGrant"] = WAITS
        response = await routes._handle_run_start(_request("POST"))
        assert response.status == 409
        assert _json_of(response) == {
            "code": "permission_waiting",
            "error": turn_pool.UNATTENDED_WAITS_MESSAGE,
        }
        assert supervisor.calls == []

    async def test_an_approved_permission_starts_the_run(
        self, gateway: Gateway, supervisor: FakeSupervisor
    ) -> None:
        gateway.row["pullRequestsGrant"] = WAITS  # a run needs only the other one
        assert (await routes._handle_run_start(_request("POST"))).status == 200
        assert "start" in supervisor.calls

    async def test_a_row_that_cannot_be_read_leaves_the_answer_to_the_gateways_turns(
        self, gateway: Gateway, supervisor: FakeSupervisor
    ) -> None:
        gateway.row = {"unattendedGrant": WAITS}
        gateway.row_status = 503
        assert (await routes._handle_run_start(_request("POST"))).status == 200

    async def test_no_origin_asks_nothing_and_starts(
        self,
        gateway: Gateway,
        supervisor: FakeSupervisor,
        bound_ctx: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(bound_ctx, "gateway_origin", lambda: "")
        assert (await routes._handle_run_start(_request("POST"))).status == 200
        assert gateway.cookies == []


@pytest.mark.asyncio
class TestWatcherStart:
    @pytest.mark.parametrize(
        ("key", "message"),
        [
            ("unattendedGrant", turn_pool.UNATTENDED_WAITS_MESSAGE),
            ("pullRequestsGrant", pr_checks.PULL_REQUESTS_WAIT_MESSAGE),
        ],
    )
    async def test_either_waiting_permission_refuses_the_start(
        self, gateway: Gateway, registry: FakeRegistry, key: str, message: str
    ) -> None:
        gateway.row[key] = WAITS
        response = await routes._handle_watcher_start(_request("POST", match_info={"fp": FP}))
        assert response.status == 409
        assert _json_of(response) == {"code": "permission_waiting", "error": message}
        assert registry.started == []

    async def test_an_approved_app_starts_the_watcher(
        self, gateway: Gateway, registry: FakeRegistry
    ) -> None:
        response = await routes._handle_watcher_start(_request("POST", match_info={"fp": FP}))
        assert response.status == 200
        assert len(registry.started) == 1


@pytest.mark.asyncio
class TestTheAutomaticSweep:
    @pytest.mark.parametrize("key", ["unattendedGrant", "pullRequestsGrant"])
    async def test_a_waiting_permission_reads_no_status_and_starts_nothing(
        self, gateway: Gateway, registry: FakeRegistry, fetched: list[str], key: str
    ) -> None:
        gateway.row[key] = WAITS
        payload = _json_of(await routes._handle_watchers(_request()))
        assert payload["reconcile"]["skipped"] == "permission_waiting"
        assert payload["reconcile"]["orphanClonesRemoved"] == 0, "clones are swept either way"
        assert fetched == [] and registry.reconcile_kwargs == {}

    async def test_an_approved_app_sweeps_as_before(
        self, gateway: Gateway, registry: FakeRegistry, fetched: list[str]
    ) -> None:
        registry.reconcile_result = {"started": [FP]}
        payload = _json_of(await routes._handle_watchers(_request()))
        assert payload["reconcile"]["started"] == [FP]
        assert fetched == [PR]

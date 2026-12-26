"""Owner gate on the auto-improvement routes that drive agents or publish as the owner.

Each route here either turns the owner's agents loose on a repository (clone,
config, run, calibrate, PR watcher) or publishes under the owner's identity
(one-click commit push, draft pull request), or destroys or redirects the owner's
work (forget, purge, stop, session links), or spends the owner's forge credential
(PR status). Every case drives the real handler
and replaces the first thing its body does with a recorder, so a refused caller
is proven to stop at the gate, before any request parsing or disk read.

Three callers per route: the dashboard owner (reaches the body), a non-owner
holding a dashboard token with ``app == ""`` (403), and another app's token (403).
"""

from __future__ import annotations

from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from test_ai_backend_routes_coverage import FakeLifecycle

from auto_improvement.backend import _host, consents, routes, store

OWNER = "owner-subject"

#: Routes that let the caller steer the owner's agents.
_AGENT_ROUTES = [
    ("PUT", "_handle_put_config", "put_config"),
    ("POST", "_handle_setup_clone", "setup_clone"),
    ("POST", "_handle_run_start", "run_start"),
    ("POST", "_handle_calibrate", "calibrate"),
    ("POST", "_handle_watcher_start", "watcher_start"),
    # A read, but its reconcile sweep starts watchers and can mark drafts ready.
    ("GET", "_handle_watchers", "watchers_list"),
]

#: Routes that publish under the owner's git or GitHub identity.
_PUBLISH_ROUTES = [
    ("POST", "_handle_commit", "commit"),
    ("POST", "_handle_draft_pr", "draft_pr"),
]

#: Routes that erase, stop or re-point the owner's work.
_OWNER_WORK_ROUTES = [
    ("POST", "_handle_forget", "forget"),
    ("POST", "_handle_purge", "purge"),
    ("POST", "_handle_purge_dead", "purge_dead"),
    ("POST", "_handle_run_stop", "run_stop"),
    ("POST", "_handle_watcher_stop", "watcher_stop"),
    ("PUT", "_handle_save_session", "session_save"),
    ("DELETE", "_handle_delete_session", "session_delete"),
]

#: A read that fetches a pull request with the owner's forge credential.
_CREDENTIAL_ROUTES = [
    ("GET", "_handle_pr_status", "pr_status"),
]

_ALL_ROUTES = _AGENT_ROUTES + _PUBLISH_ROUTES + _OWNER_WORK_ROUTES + _CREDENTIAL_ROUTES


class _Reached(Exception):
    """Raised by the recorder once a handler has passed its gate."""


def _request(method: str, *, user: str, app_claim: str) -> web.Request:
    app = web.Application()
    app["state"] = mock.MagicMock(owner_id=OWNER)
    request = make_mocked_request(
        method,
        "/api/apps/auto-improvement/x?url=https://github.com/o/r/pull/1",
        match_info={"fp": "abc123", "key": "pr-o_r-1"},
        app=app,
    )
    request["app"] = app_claim
    request["user"] = user
    return request


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Replace every handler's first body step, and the allowed-decision audit."""
    seen: dict[str, list[Any]] = {"body": [], "audit": []}

    async def _json_body(_request: web.Request) -> dict:
        seen["body"].append("json_body")
        raise _Reached

    def _validated_fp(_request: web.Request) -> tuple[str, None]:
        seen["body"].append("validated_fp")
        raise _Reached

    def _read_json(*_a: Any, **_k: Any) -> dict:
        seen["body"].append("read_json")
        raise _Reached

    monkeypatch.setattr(routes, "_json_body", _json_body)
    monkeypatch.setattr(routes, "_validated_fp", _validated_fp)

    def _get_registry() -> None:
        seen["body"].append("watcher_registry")
        raise _Reached

    monkeypatch.setattr(routes.pr_watchers, "get_registry", _get_registry)

    def _sync_sink(label: str) -> Any:
        def _sink(*_a: Any, **_k: Any) -> None:
            seen["body"].append(label)
            raise _Reached

        return _sink

    async def _fetch_pr_status(*_a: Any, **_k: Any) -> dict:
        seen["body"].append("fetch_pr_status")
        raise _Reached

    monkeypatch.setattr(routes.ledger_admin, "purge_dead", _sync_sink("purge_dead"))
    # Run start re-reads enablement at admission; these tests are about the owner gate.
    monkeypatch.setattr(_host.bound(), "lifecycle", FakeLifecycle())
    monkeypatch.setattr(routes.runner, "get_supervisor", _sync_sink("supervisor"))
    monkeypatch.setattr(store, "delete_session", _sync_sink("delete_session"))
    monkeypatch.setattr(routes.pr_checks, "fetch_pr_status", _fetch_pr_status)
    monkeypatch.setattr(store, "read_json", _read_json)
    monkeypatch.setattr(
        routes,
        "_record_allowed",
        lambda _ctx, caller, operation, _resources: seen["audit"].append((caller, operation)),
    )
    return seen


async def _call(name: str, request: web.Request) -> web.StreamResponse | None:
    try:
        return await getattr(routes, name)(request)
    except _Reached:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("method,name,operation", _ALL_ROUTES, ids=[r[1] for r in _ALL_ROUTES])
async def test_the_owner_reaches_the_handler_body(
    recorder: dict[str, list[Any]], method: str, name: str, operation: str
) -> None:
    await _call(name, _request(method, user=OWNER, app_claim=""))
    assert recorder["body"], f"{name} never reached its body for the owner"
    assert recorder["audit"] == [(OWNER, operation)]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,name,operation", _ALL_ROUTES, ids=[r[1] for r in _ALL_ROUTES])
async def test_a_non_owner_dashboard_token_is_refused_at_the_gate(
    recorder: dict[str, list[Any]], method: str, name: str, operation: str
) -> None:
    response = await _call(name, _request(method, user="U0NONOWNER", app_claim=""))
    assert response is not None and response.status == 403
    assert recorder["body"] == [], f"{name} ran its body for a non-owner"
    assert recorder["audit"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method,name,operation", _ALL_ROUTES, ids=[r[1] for r in _ALL_ROUTES])
async def test_an_app_token_is_refused_at_the_gate(
    recorder: dict[str, list[Any]], method: str, name: str, operation: str
) -> None:
    response = await _call(name, _request(method, user=OWNER, app_claim="some-app"))
    assert response is not None and response.status == 403
    assert recorder["body"] == [], f"{name} ran its body for an app token"
    assert recorder["audit"] == []


@pytest.mark.parametrize("operation", sorted({r[2] for r in _ALL_ROUTES}))
def test_the_allowed_row_is_the_apps_own_under_the_gates_verb(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """``ctx.audit`` attributes the row to the app; the owner travels in resources."""
    import kiro_crew.apps.audit_sdk as audit_sdk

    from auto_improvement.backend import _host

    log = mock.MagicMock()
    monkeypatch.setattr(audit_sdk, "sel", lambda: log)
    routes._record_allowed(_host.bound(), OWNER, operation, "owner_route")
    assert [c.kwargs for c in log.log_api_access.call_args_list] == [
        {
            "caller": "app:auto-improvement",
            "operation": f"auto-improvement.{operation}",
            "outcome": "allowed",
            "source": "app",
            "resources": f"owner_route principal={OWNER}",
            "error": "",
        }
    ]


@pytest.mark.asyncio
async def test_the_allowed_row_goes_to_the_context_the_gate_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row is written through the gate's own context, even if the binding moves."""
    from auto_improvement.backend import _host

    ctx = _host.bound()
    real_gate = ctx.require_owner

    async def _gate_then_unbind(request: web.Request, operation: str) -> Any:
        answer = await real_gate(request, operation)
        _host.unbind()
        return answer

    monkeypatch.setattr(ctx, "require_owner", _gate_then_unbind)
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(routes, "_record_allowed", lambda *args: seen.append(args))
    request = _request("POST", user=OWNER, app_claim="")
    assert await routes._require_owner(request, "commit") is None
    assert seen == [(ctx, OWNER, "commit", "owner_route")]


# The two standing risk consents: from App Kit level 115 the machine owner's alone.

_CONSENTS = ("acceptUnsandboxedAgentRisk", "watcherAcceptEgressRisk")


def _host_at(monkeypatch: pytest.MonkeyPatch, level: int) -> None:
    """Give the bound context a gate that knows the machine owner and a teammate, at App Kit *level*.

    The pinned Kiro Crew is older than ``host_only``, so the gate is a stand-in. It takes
    that argument only from level 115.
    """

    async def plain(request: web.Request, _operation: str) -> Any:
        return None if request["user"] in (OWNER, "teammate") else _host.owner_denied_response()

    async def gate(request: web.Request, operation: str, *, host_only: bool = False) -> Any:
        if host_only and request["user"] != OWNER:
            return _host.owner_denied_response()
        return await plain(request, operation)

    monkeypatch.setattr(_host.bound(), "sdk_level", level)
    monkeypatch.setattr(_host.bound(), "require_owner", gate if level >= 115 else plain)


async def _put(monkeypatch: pytest.MonkeyPatch, user: str, patch: dict[str, Any]) -> int:
    async def _json_body(_request: web.Request) -> dict:
        return dict(patch)

    monkeypatch.setattr(routes, "_json_body", _json_body)
    return (await routes._handle_put_config(_request("PUT", user=user, app_claim=""))).status


def _saved() -> dict[str, Any]:
    """What the page is told is stored."""
    return routes._config_as_used()


@pytest.mark.asyncio
@pytest.mark.parametrize("consent", _CONSENTS)
async def test_only_the_machine_owner_turns_a_risk_consent_on_or_off(
    monkeypatch: pytest.MonkeyPatch, consent: str
) -> None:
    _host_at(monkeypatch, 115)
    assert await _put(monkeypatch, "teammate", {consent: True, "maxCycles": 4}) == 403
    assert _saved() == {}
    assert await _put(monkeypatch, OWNER, {consent: True}) == 200
    assert _saved() == {consent: True}
    for off in (False, None, 1, "true"):  # only the JSON ``true`` is on
        assert await _put(monkeypatch, "teammate", {consent: off, "maxCycles": 4}) == 403
        assert _saved() == {consent: True}
    assert await _put(monkeypatch, OWNER, {consent: False}) == 200
    assert _saved() == {consent: False}


@pytest.mark.asyncio
async def test_a_teammate_saves_the_other_settings_and_an_unchanged_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _host_at(monkeypatch, 115)
    assert await _put(monkeypatch, OWNER, {_CONSENTS[0]: True}) == 200
    patch = {_CONSENTS[0]: True, _CONSENTS[1]: False, "maxCycles": 4}
    assert await _put(monkeypatch, "teammate", patch) == 200
    assert _saved() == {_CONSENTS[0]: True, "maxCycles": 4}


@pytest.mark.asyncio
async def test_an_unchanged_consent_does_not_undo_a_change_made_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _host_at(monkeypatch, 115)
    consents.write({_CONSENTS[0]: True})
    real = routes._changed_consents

    def _owner_turns_it_off_next(patch: dict[str, Any]) -> dict[str, bool]:
        changed = real(patch)
        consents.write({_CONSENTS[0]: False})
        return changed

    monkeypatch.setattr(routes, "_changed_consents", _owner_turns_it_off_next)
    assert await _put(monkeypatch, "teammate", {_CONSENTS[0]: True}) == 200
    assert _saved() == {_CONSENTS[0]: False}


@pytest.mark.asyncio
@pytest.mark.parametrize("consent", _CONSENTS)
async def test_below_level_115_a_consent_change_asks_the_plain_question(
    monkeypatch: pytest.MonkeyPatch, consent: str
) -> None:
    _host_at(monkeypatch, 114)
    assert await _put(monkeypatch, "teammate", {consent: True}) == 200
    assert _saved() == {consent: True}

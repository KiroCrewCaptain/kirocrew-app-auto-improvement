"""A ``tools/call`` the stdio MCP server cannot check is refused, and its tool never runs.

The server runs each call's arguments through the backend SDK's
``check_mcp_tool_arguments`` (App Kit level 92), the gateway's own check, before the tool
runs (``backend/mcp_server.py``). When that check is unavailable, the call is refused as an
invalid call is: ``INVALID_PARAMS``, one ``denied`` row in the Security Event Log, no
``result``, and the tool body is never reached. A call whose arguments are valid is refused
too, because nothing has checked them.

Each case is one way the check is missing, modelled at the seam ``backend/_host.py`` reads
the SDK through (``_host._host_module``): the SDK lacks the name, the SDK's check raises
``ImportError`` because the gateway's own validator does not import, and the check is the
refusing stand-in ``need`` and ``need_sdk`` bind, which raises when called. Every other SDK
name stays the real one, so the ``denied`` row is the SDK's own tool row. An SDK that does
not import, or one below the app's level, withholds the tool row's name too: that call is
refused the same way, and no row can be written.
"""

from __future__ import annotations

from typing import Any, Callable

import pytest
from kiro_crew.apps import audit_sdk

from auto_improvement.backend import _host, mcp_server

_NAME = "check_mcp_tool_arguments"
_VALID_ARGUMENTS = {"status": "open", "limit": 5}
_ABSENT = object()


class _Rows:
    """The Security Event Log rows the server would have written."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def log_tool_invocation(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch, started_by_the_gateway: str) -> _Rows:
    rec = _Rows()
    monkeypatch.setattr(audit_sdk, "sel", lambda: rec)
    # A missing name is recorded process-wide; keep this test's record to itself.
    monkeypatch.setattr(_host, "_missing", set())
    return rec


@pytest.fixture
def tool_runs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The arguments of every call that reached the ``list_findings`` tool body."""
    reached: list[dict[str, Any]] = []
    _body, description, properties = mcp_server.TOOLS["list_findings"]

    def _record(args: dict[str, Any]) -> dict[str, Any]:
        reached.append(dict(args))
        return {"findings": [], "total": 0}

    monkeypatch.setitem(mcp_server.TOOLS, "list_findings", (_record, description, properties))
    return reached


class _Sdk:
    """The real backend SDK, with the check replaced or withheld, or at another level."""

    def __init__(self, real: Any, *, level: int | None = None, check: Any = _ABSENT) -> None:
        self._real = real
        self._check = check
        self.SDK_LEVEL = real.SDK_LEVEL if level is None else level

    def __getattr__(self, name: str) -> Any:
        if name != _NAME:
            return getattr(self._real, name)
        if self._check is _ABSENT:
            raise AttributeError(name)
        return self._check


def _sdk_is(monkeypatch: pytest.MonkeyPatch, make: Callable[[Any], Any]) -> None:
    """``_host`` reads ``make(real SDK)`` for the backend SDK; ``None`` makes it absent."""
    real_module = _host._host_module
    sdk = make(real_module(_host.SDK))

    def _module(module: str) -> Any:
        return sdk if module == _host.SDK else real_module(module)

    monkeypatch.setattr(_host, "_host_module", _module)


def _sdk_lacks_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _sdk_is(monkeypatch, lambda real: _Sdk(real))


def _validator_does_not_import(monkeypatch: pytest.MonkeyPatch) -> None:
    def _check(_arguments: Any, _schema: Any) -> None:
        raise ImportError("No module named 'kiro_crew.validation'")

    _sdk_is(monkeypatch, lambda real: _Sdk(real, check=_check))


def _check_is_the_refusing_stand_in(monkeypatch: pytest.MonkeyPatch) -> None:
    stand_in = _host.Unavailable(f"{_host.SDK}.{_NAME}")
    _sdk_is(monkeypatch, lambda real: _Sdk(real, check=stand_in))


_UNAVAILABLE: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "sdk-lacks-the-name": _sdk_lacks_the_name,
    "validator-does-not-import": _validator_does_not_import,
    "check-is-the-refusing-stand-in": _check_is_the_refusing_stand_in,
}


def _sdk_does_not_import(monkeypatch: pytest.MonkeyPatch) -> None:
    _sdk_is(monkeypatch, lambda _real: None)


def _sdk_below_the_level(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK one level below the app's, with every name it publishes."""
    _sdk_is(monkeypatch, lambda real: _Sdk(real, level=_host.REQUIRED_SDK_LEVEL - 1))


_NO_SDK: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "sdk-does-not-import": _sdk_does_not_import,
    "sdk-below-the-level": _sdk_below_the_level,
}


def _call(arguments: dict[str, Any]) -> dict[str, Any] | None:
    return mcp_server.handle(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "list_findings", "arguments": arguments},
        }
    )


@pytest.mark.parametrize("unavailable", list(_UNAVAILABLE.values()), ids=list(_UNAVAILABLE))
def test_a_call_the_server_cannot_check_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    rows: _Rows,
    tool_runs: list[dict[str, Any]],
    unavailable: Callable[[pytest.MonkeyPatch], None],
) -> None:
    unavailable(monkeypatch)

    reply = _call(dict(_VALID_ARGUMENTS))

    assert reply is not None
    assert "result" not in reply
    assert reply["error"] == {
        "code": mcp_server._INVALID_PARAMS,
        "message": "invalid arguments: argument check unavailable",
    }
    assert tool_runs == []
    assert [(r["tool_name"], r["outcome"], r["error"], r["request_id"]) for r in rows.calls] == [
        ("list_findings", "denied", "argument_check_unavailable", "7")
    ]


@pytest.mark.parametrize("unavailable", list(_NO_SDK.values()), ids=list(_NO_SDK))
def test_without_the_sdk_the_call_is_refused_and_no_row_is_written(
    monkeypatch: pytest.MonkeyPatch,
    rows: _Rows,
    tool_runs: list[dict[str, Any]],
    unavailable: Callable[[pytest.MonkeyPatch], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The check and the tool row come from one SDK: without it neither is there."""
    unavailable(monkeypatch)

    reply = _call(dict(_VALID_ARGUMENTS))

    assert reply is not None
    assert "result" not in reply
    assert reply["error"] == {
        "code": mcp_server._INVALID_PARAMS,
        "message": "invalid arguments: argument check unavailable",
    }
    assert tool_runs == []
    assert rows.calls == []
    captured = capsys.readouterr()
    assert "SEL audit failed" in captured.err
    assert captured.out == ""


def test_the_same_call_reaches_its_tool_when_the_check_is_there(
    rows: _Rows, tool_runs: list[dict[str, Any]]
) -> None:
    """The cases above refuse because the check is missing, not because of the call."""
    reply = _call(dict(_VALID_ARGUMENTS))

    assert reply is not None
    assert "result" in reply
    assert tool_runs == [_VALID_ARGUMENTS]
    assert [r["outcome"] for r in rows.calls] == ["invoked", "success"]

"""A ``tools/call`` the stdio MCP server cannot check is refused, and its tool never runs.

The server runs each call's arguments through the gateway's argument check before the
tool runs (``backend/mcp_server.py``). When that check is unavailable, the call is refused
as an invalid call is: ``INVALID_PARAMS``, one ``denied`` row in the Security Event Log, no
``result``, and the tool body is never reached. A call whose arguments are valid is refused
too, because nothing has checked them.

Each case is one way ``backend/_host.py`` reports the check as missing, modelled at the
seam ``_host`` reads it through: the module does not import, the module lacks the name, the
resolver finds nothing, the SDK is below the app's level (the ``require_sdk`` binding), and
the check is the refusing stand-in ``need`` and ``need_sdk`` bind, which raises when called.
"""

from __future__ import annotations

import importlib
import types
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from auto_improvement.backend import _host, mcp_server

_MODULE = "kiro_crew.validation"
_NAME = "validate_mcp_tool_arguments"
_VALID_ARGUMENTS = {"status": "open", "limit": 5}


class _Rows:
    """The Security Event Log rows the server would have written."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def log_tool_invocation(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> _Rows:
    rec = _Rows()
    monkeypatch.setattr(mcp_server, "sel", lambda: rec)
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


def _host_imports(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    """``_host`` imports *module* for the check's module; ``None`` makes the import fail."""
    real = importlib.import_module

    def _import(name: str, package: str | None = None) -> Any:
        if name != _MODULE:
            return real(name, package)
        if module is None:
            raise ImportError(f"No module named {name!r}")
        return module

    monkeypatch.setattr(_host, "importlib", SimpleNamespace(import_module=_import))


def _module_does_not_import(monkeypatch: pytest.MonkeyPatch) -> None:
    _host_imports(monkeypatch, None)


def _module_lacks_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _host_imports(monkeypatch, types.ModuleType(_MODULE))


def _resolver_finds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    real = _host._host_attr

    def _attr(module: str, name: str) -> Any:
        return None if (module, name) == (_MODULE, _NAME) else real(module, name)

    monkeypatch.setattr(_host, "_host_attr", _attr)


def _sdk_below_the_level(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check taken from the SDK, which publishes it one level below the app's."""
    below = SimpleNamespace(SDK_LEVEL=_host.REQUIRED_SDK_LEVEL - 1, **{_NAME: object()})
    real_module = _host._host_module
    real_require = _host.require

    def _module(module: str) -> Any:
        return below if module == _host.SDK else real_module(module)

    def _require(module: str, name: str) -> Any:
        if (module, name) == ("validation", _NAME):
            return _host.require_sdk(name)
        return real_require(module, name)

    monkeypatch.setattr(_host, "_host_module", _module)
    monkeypatch.setattr(_host, "require", _require)


def _check_is_the_refusing_stand_in(monkeypatch: pytest.MonkeyPatch) -> None:
    _host_imports(
        monkeypatch,
        SimpleNamespace(**{_NAME: _host.Unavailable(f"{_MODULE}.{_NAME}")}),
    )


_UNAVAILABLE: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "module-does-not-import": _module_does_not_import,
    "module-lacks-the-name": _module_lacks_the_name,
    "resolver-finds-nothing": _resolver_finds_nothing,
    "sdk-below-the-level": _sdk_below_the_level,
    "check-is-the-refusing-stand-in": _check_is_the_refusing_stand_in,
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


def test_the_same_call_reaches_its_tool_when_the_check_is_there(
    rows: _Rows, tool_runs: list[dict[str, Any]]
) -> None:
    """The cases above refuse because the check is missing, not because of the call."""
    reply = _call(dict(_VALID_ARGUMENTS))

    assert reply is not None
    assert "result" in reply
    assert tool_runs == [_VALID_ARGUMENTS]
    assert [r["outcome"] for r in rows.calls] == ["invoked", "success"]

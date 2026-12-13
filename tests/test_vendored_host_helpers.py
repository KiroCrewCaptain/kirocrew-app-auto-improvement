"""The app's copies of eight small Kiro Crew helpers stay equal to the installed Kiro Crew.

``backend/vendor_subprocess_utf8.py``, ``vendor_llm_helpers.py``,
``vendor_platform_compat.py``, ``vendor_sandbox.py`` and ``vendor_json_line.py`` hold
the host's code for ``subprocess_utf8.UTF8_TEXT``, ``llm_helpers._extract_json_of_type``,
``platform_compat.env_key_allowed``, three sandbox launcher names and the stdio MCP
server's line reader (``json_line.parse_json_object_line`` and ``recover_line_id``), so the app no
longer asks the gateway for them. Each test imports the host original directly, with
no skip marker: the app's CI installs the pinned Kiro Crew, so a missing original is a
broken install and fails here. The tests hold the copies to the host's values, types,
answers and exceptions, and hold each copied statement to the host's own source, so a
change on either side fails when the pin moves. Every equality failure says the fix:
re-copy from the installed Kiro Crew and update the provenance sha.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import io
import sys
from types import MappingProxyType
from typing import Any, Callable

import pytest

from auto_improvement.backend import (
    _host,
    vendor_json_line,
    vendor_llm_helpers,
    vendor_platform_compat,
    vendor_sandbox,
    vendor_subprocess_utf8,
)

_RESYNC = "re-copy from the installed Kiro Crew and update the provenance sha"

#: Each copy, and the Kiro Crew modules whose source holds what it copies, searched in
#: order. A host that moves one of these statements to another module fails the
#: statement test below, which is the moment to re-copy.
_COPIES: dict[str, tuple[Any, tuple[str, ...]]] = {
    "vendor_subprocess_utf8": (vendor_subprocess_utf8, ("kiro_crew.subprocess_utf8",)),
    "vendor_llm_helpers": (vendor_llm_helpers, ("kiro_crew.llm_helpers_parts.turn_results",)),
    "vendor_platform_compat": (
        vendor_platform_compat,
        ("kiro_crew.platform_compat_trust", "kiro_crew.platform_compat_native"),
    ),
    "vendor_sandbox": (vendor_sandbox, ("kiro_crew.sandbox_unavailable", "kiro_crew.sandbox_argv")),
    "vendor_json_line": (vendor_json_line, ("kiro_crew.json_line",)),
}

#: Every app module that binds ``UTF8_TEXT``: the ones that splat it into their subprocess
#: calls, and ``spine.driver``, which keeps it on its surface.
_UTF8_SITES = (
    "backend.clone_setup",
    "backend.deps",
    "backend.pr_watchers",
    "profiles.github_repo.pr_recipe",
    "profiles.gitlab_repo.glab_cli",
    "profiles.pr_recipe_base",
    "spine.agent_discovery",
    "spine.agent_runner_authoring",
    "spine.driver",
    "spine.driver_publish",
    "spine.gate",
    "spine.proposer",
    "spine.scope",
)


def _outcome(fn: Callable[..., Any], *args: Any) -> tuple[Any, ...]:
    """What *fn* answers for *args*: the value and its type, or the exception raised."""
    try:
        value = fn(*args)
    except Exception as exc:
        return ("raised", type(exc), str(exc))
    return ("returned", type(value), value)


# UTF8_TEXT


def test_utf8_text_is_the_hosts_mapping() -> None:
    from kiro_crew.subprocess_utf8 import UTF8_TEXT as host

    copy = vendor_subprocess_utf8.UTF8_TEXT
    assert dict(copy) == dict(host), _RESYNC
    assert type(copy) is type(host), _RESYNC
    assert type(copy) is MappingProxyType
    with pytest.raises(TypeError):
        copy["text"] = False  # type: ignore[index]


_CHILD_OUTPUTS = {
    "empty": (b"", ""),
    "utf-8": (b"caf\xc3\xa9\n", "caf\u00e9\n"),
    "invalid-byte": (b"bad \xff byte\n", "bad \ufffd byte\n"),
    "crlf": (b"one\r\ntwo\r\n", "one\ntwo\n"),
    "no-newline": (b"tail", "tail"),
    "long": (b"x" * 200_000 + b"\n", "x" * 200_000 + "\n"),
}


@pytest.mark.parametrize("case", sorted(_CHILD_OUTPUTS))
def test_utf8_text_reads_a_child_output_as_the_host_does(case: str) -> None:
    from kiro_crew.subprocess_utf8 import UTF8_TEXT as host

    raw, expected = _CHILD_OUTPUTS[case]

    def read(mapping: Any) -> str:
        options = dict(mapping)
        assert options.pop("text") is True
        return io.TextIOWrapper(io.BytesIO(raw), **options).read()

    assert read(vendor_subprocess_utf8.UTF8_TEXT) == read(host), _RESYNC
    assert read(vendor_subprocess_utf8.UTF8_TEXT) == expected


@pytest.mark.parametrize("site", _UTF8_SITES)
def test_every_utf8_site_reads_the_copy(site: str) -> None:
    bound = importlib.import_module(f"auto_improvement.{site}").UTF8_TEXT
    assert bound is vendor_subprocess_utf8.UTF8_TEXT, f"{site} binds another UTF8_TEXT"


def test_the_other_sites_read_the_copies() -> None:
    from auto_improvement.backend import clone_setup, mcp_server
    from auto_improvement.profiles.github_repo import profile
    from auto_improvement.spine import agent_discovery

    assert agent_discovery._extract_json_of_type is vendor_llm_helpers._extract_json_of_type
    assert profile.env_key_allowed is vendor_platform_compat.env_key_allowed
    assert clone_setup.LAUNCHER_EXIT_PREFIXES is vendor_sandbox.LAUNCHER_EXIT_PREFIXES
    assert clone_setup._LAUNCHER_EXIT_PREFIXES is vendor_sandbox.LAUNCHER_EXIT_PREFIXES
    assert clone_setup._SANDBOX_ARTIFACT_PREFIX is vendor_sandbox._SANDBOX_ARTIFACT_PREFIX
    assert clone_setup._LAUNCHER_SCRIPT_SUFFIX is vendor_sandbox._LAUNCHER_SCRIPT_SUFFIX
    assert mcp_server.parse_json_object_line is vendor_json_line.parse_json_object_line
    assert mcp_server.recover_line_id is vendor_json_line.recover_line_id


# _extract_json_of_type


def _array_of_objects(value: Any) -> bool:
    return isinstance(value, list) and any(isinstance(item, dict) for item in value)


class _Refused(Exception):
    pass


def _refuse(value: Any) -> bool:
    raise _Refused(repr(value)[:40])


_TEXTS: dict[str, Any] = {
    "empty": "",
    "none": None,
    "bytes": b'[{"a": 1}]',
    "prose": "no json here at all",
    "malformed": '[{"file": "a.py"',
    "bare-array": '[{"file": "a.py"}]',
    "fenced": 'Here you go:\n```json\n[{"file": "a.py", "line": 3}]\n```\nDone.\n',
    "crlf": 'Here:\r\n[{"file": "a.py"}]\r\n',
    "nested-dict": '{"a": [{"b": 1}]}',
    "stray-brackets-first": 'see line [12]. [{"file": "a.py"}]',
    "two-different-arrays": '[{"a": 1}] and then [{"b": 2}]',
    "restated-array": '[{"a": 1}] again [{"a": 1}]',
    "stray-brace": 'use {placeholder}: {"a": 1}',
    "array-then-dict": '[1, {"a": 2}]',
    "deep-nesting": "x " + "[" * 100_000,
    "balanced-bomb": "[" * 50_000 + "]" * 50_000,
    "long-prose": "x" * 200_000 + '[{"a": 1}]',
    "lone-surrogate": '\udcff[{"a": 1}]',
}
_TYPES: dict[str, Any] = {"list": list, "dict": dict, "either": (dict, list)}
_PREFERS: dict[str, Any] = {"none": None, "objects": _array_of_objects, "raising": _refuse}


@pytest.mark.parametrize("prefer", sorted(_PREFERS))
@pytest.mark.parametrize("expected_type", sorted(_TYPES))
@pytest.mark.parametrize("text", sorted(_TEXTS))
def test_extract_json_of_type_answers_as_the_hosts(
    text: str, expected_type: str, prefer: str
) -> None:
    from kiro_crew.llm_helpers import _extract_json_of_type as host

    args = (_TEXTS[text], _TYPES[expected_type], _PREFERS[prefer])
    copy_says = _outcome(vendor_llm_helpers._extract_json_of_type, *args)
    assert copy_says == _outcome(host, *args), f"{text}/{expected_type}/{prefer}: {_RESYNC}"


def test_the_copy_gives_the_known_answers() -> None:
    scan = vendor_llm_helpers._extract_json_of_type
    assert scan(_TEXTS["fenced"], list, _array_of_objects) == [{"file": "a.py", "line": 3}]
    assert scan(_TEXTS["stray-brackets-first"], list, _array_of_objects) == [{"file": "a.py"}]
    assert scan(_TEXTS["stray-brackets-first"], list) == [12]
    assert scan(_TEXTS["two-different-arrays"], list, _array_of_objects) is None
    assert scan(_TEXTS["restated-array"], list, _array_of_objects) == [{"a": 1}]
    assert scan(_TEXTS["nested-dict"], list) is None
    assert scan(_TEXTS["array-then-dict"], dict) is None
    assert scan(_TEXTS["stray-brace"], dict) == {"a": 1}
    assert scan(_TEXTS["deep-nesting"], list) is None
    assert scan(_TEXTS["long-prose"], list) == [{"a": 1}]
    with pytest.raises(TypeError):
        scan(_TEXTS["none"], list)


@pytest.mark.parametrize("text", sorted(_TEXTS))
def test_agent_discovery_answers_the_same_through_the_hosts_scanner(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from auto_improvement.spine import agent_discovery
    from kiro_crew.llm_helpers import _extract_json_of_type as host

    def answers() -> tuple[Any, ...]:
        return (
            _outcome(agent_discovery._extract_json_array, _TEXTS[text]),
            _outcome(agent_discovery._has_json_array, _TEXTS[text]),
        )

    ours = answers()
    monkeypatch.setattr(agent_discovery, "_extract_json_of_type", host)
    assert answers() == ours, f"{text}: {_RESYNC}"


# env_key_allowed

_ENV_KEYS: tuple[Any, ...] = (
    "PATH",
    "Path",
    "path",
    "SYSTEMROOT",
    "SystemRoot",
    "HOME",
    "GITHUB_TOKEN",
    "ss",
    "\u00df",
    "",
    7,
)
_ALLOWLISTS: dict[str, Any] = {
    "upper-frozenset": frozenset({"PATH", "HOME", "SYSTEMROOT"}),
    "mixed-tuple": ("SystemRoot", "Path"),
    "sharp-s-tuple": ("SS",),
    "empty": frozenset(),
    "unhashable-list": ["PATH", "SystemRoot"],
}


@pytest.mark.parametrize("allowlist", sorted(_ALLOWLISTS))
@pytest.mark.parametrize("windows", [True, False], ids=["windows", "posix"])
def test_env_key_allowed_answers_as_the_hosts(
    windows: bool, allowlist: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew import platform_compat

    host = platform_compat.env_key_allowed
    monkeypatch.setattr(vendor_platform_compat, "IS_WINDOWS", windows)
    # The host function reads IS_WINDOWS from its own module's globals, so the patch goes
    # there; the next line proves the host now answers for the patched platform.
    monkeypatch.setitem(host.__globals__, "IS_WINDOWS", windows)
    assert host("SYSTEMROOT", ("SystemRoot",)) is windows
    allowed = _ALLOWLISTS[allowlist]
    for key in _ENV_KEYS:
        ours = _outcome(vendor_platform_compat.env_key_allowed, key, allowed)
        assert ours == _outcome(host, key, allowed), f"{key!r} in {allowlist}: {_RESYNC}"


def test_is_windows_is_the_hosts() -> None:
    from kiro_crew import platform_compat

    assert vendor_platform_compat.IS_WINDOWS == platform_compat.IS_WINDOWS, _RESYNC
    assert type(vendor_platform_compat.IS_WINDOWS) is bool
    assert vendor_platform_compat.IS_WINDOWS == (sys.platform == "win32")


# sandbox launcher names


@pytest.mark.parametrize(
    "name", ["LAUNCHER_EXIT_PREFIXES", "_LAUNCHER_SCRIPT_SUFFIX", "_SANDBOX_ARTIFACT_PREFIX"]
)
def test_the_launcher_names_are_the_hosts(name: str) -> None:
    from kiro_crew import sandbox

    copy, host = getattr(vendor_sandbox, name), getattr(sandbox, name)
    assert copy == host, f"{name}: {_RESYNC}"
    assert type(copy) is type(host), f"{name}: {_RESYNC}"


# json_line

#: Lines a client could write to the stdio MCP server. Every one the copy reads must be
#: read as the host reads it: the object or ``None`` from the parse, and the id or
#: ``None`` from the recovery.
_LINES: dict[str, bytes] = {
    "empty": b"",
    "blank": b"\n",
    "spaces": b"   \n",
    "object": b'{"id": 1, "method": "tools/list"}\n',
    "no-newline": b'{"id": 1, "method": "tools/list"}',
    "crlf": b'{"id": 1, "method": "tools/list"}\r\n',
    "not-json": b"{not json\n",
    "list": b"[1, 2]\n",
    "null": b"null\n",
    "number": b"123\n",
    "not-utf8": b"\x80\xff{}\n",
    "too-deep": b"[" * 200_000 + b"]" * 200_000 + b"\n",
    "too-deep-request": b'{"id": 4, "method": "m", "params": '
    + b"[" * 200_000
    + b"]" * 200_000
    + b"}\n",
    "long-int": b'{"id": 8, "method": "tools/list", "params": {"n": ' + b"9" * 5000 + b"}}\n",
    "bad-byte-request": b'{"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": '
    + b'{"s": "\xff"}}\n',
    "nested-id-only": b'{"method": "log", "params": {"id": 99, "s": "\xff"}}\n',
    "response": b'{"jsonrpc": "2.0", "id": 3, "result": {"s": "\xff"}}\n',
    "id-last": b'{"result": {"s": "\xff"}, "jsonrpc": "2.0", "method": "m", "id": 5}\n',
    "string-id": b'{"id": "a\\"b", "method": "m", "s": "\xff"}\n',
    "null-id": b'{"id": null, "method": "m", "s": "\xff"}\n',
    "float-id": b'{"id": 1.5e3, "method": "m", "s": "\xff"}\n',
    "record-separator": b'\x1e{"id": 1, "method": "m"}\n',
    "form-feed": b'{"id": 1, "method": "m"}\x0c\n',
    "line-separator": '{"id": 1, "method": "m"}\u2028\n'.encode(),
    "cut-mid-string": b'{"id": 1, "method": "m", "s": "abc',
    "id-past-the-head": b'{"method": "m", "a": "' + b"x" * 2000 + b'", "id": 6, "b": "\xff"}\n',
    "id-in-the-tail": b'{"method": "m", "a": "' + b"x" * 2000 + b'\xff", "id": 12345}\n',
    "id-in-the-middle": b'{"method": "m", "a": "'
    + b"x" * 2000
    + b'", "id": 6, "b": "'
    + b"y" * 2000
    + b'\xff"}\n',
}


@pytest.mark.parametrize("errors", ["strict", "replace"])
@pytest.mark.parametrize("line", sorted(_LINES))
def test_parse_json_object_line_answers_as_the_hosts(line: str, errors: str) -> None:
    from kiro_crew.json_line import parse_json_object_line as host

    raw = _LINES[line]
    for form in (raw, raw.decode("utf-8", "replace")):
        ours = _outcome(
            lambda text: vendor_json_line.parse_json_object_line(text, errors=errors), form
        )
        theirs = _outcome(lambda text: host(text, errors=errors), form)
        assert ours == theirs, f"{line}/{errors}/{type(form).__name__}: {_RESYNC}"


@pytest.mark.parametrize("requests_only", [True, False], ids=["requests", "any"])
@pytest.mark.parametrize("line", sorted(_LINES))
def test_recover_line_id_answers_as_the_hosts(line: str, requests_only: bool) -> None:
    from kiro_crew.json_line import recover_line_id as host

    ours = _outcome(
        lambda raw: vendor_json_line.recover_line_id(raw, requests_only=requests_only), _LINES[line]
    )
    theirs = _outcome(lambda raw: host(raw, requests_only=requests_only), _LINES[line])
    assert ours == theirs, f"{line}/{requests_only}: {_RESYNC}"


def test_the_line_reader_gives_the_known_answers() -> None:
    parse, recover = vendor_json_line.parse_json_object_line, vendor_json_line.recover_line_id
    assert parse(_LINES["object"]) == {"id": 1, "method": "tools/list"}
    assert parse(_LINES["record-separator"]) == {"id": 1, "method": "m"}
    for line in ("empty", "blank", "not-json", "list", "null", "not-utf8", "too-deep", "long-int"):
        assert parse(_LINES[line]) is None, line
    assert parse(_LINES["bad-byte-request"], errors="replace") == {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/list",
        "params": {"s": "\ufffd"},
    }
    assert recover(_LINES["bad-byte-request"], requests_only=True) == 7
    assert recover(_LINES["long-int"], requests_only=True) == 8
    assert recover(_LINES["too-deep-request"], requests_only=True) == 4
    assert recover(_LINES["id-in-the-tail"], requests_only=True) == 12345
    assert recover(_LINES["string-id"], requests_only=True) == 'a"b'
    assert recover(_LINES["nested-id-only"], requests_only=True) is None
    assert recover(_LINES["response"], requests_only=True) is None
    assert recover(_LINES["response"]) == 3
    assert recover(_LINES["id-in-the-middle"], requests_only=True) is None


def test_the_mcp_server_answers_the_same_through_the_hosts_reader(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from auto_improvement.backend import mcp_server
    from kiro_crew import json_line

    stdin = b"".join(
        raw if raw.endswith(b"\n") else raw + b"\n" for _, raw in sorted(_LINES.items())
    )

    def replies() -> str:
        monkeypatch.setattr(mcp_server.sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
        mcp_server.main()
        return capsys.readouterr().out

    ours = replies()
    assert ours, "the corpus holds requests the server answers"
    monkeypatch.setattr(mcp_server, "parse_json_object_line", json_line.parse_json_object_line)
    monkeypatch.setattr(mcp_server, "recover_line_id", json_line.recover_line_id)
    assert replies() == ours, _RESYNC


# the copied statements


def _statements(source: str) -> dict[str, str]:
    """Each top-level name *source* binds, mapped to the ``ast.dump`` of its statement.

    A function's docstring is dropped, since the copies write their own, while its
    decorators stay part of what must match. Comments never reach the tree.
    """
    found: dict[str, str] = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
            found[node.name] = ast.dump(node)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found[target.id] = ast.dump(node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            found[node.target.id] = ast.dump(node)
    return found


@pytest.mark.parametrize("copy_name", sorted(_COPIES))
def test_every_copied_statement_is_the_hosts(copy_name: str) -> None:
    module, host_modules = _COPIES[copy_name]
    copied = _statements(inspect.getsource(module))
    host: dict[str, str] = {}
    for host_module in host_modules:
        try:
            source = inspect.getsource(importlib.import_module(host_module))
        except ModuleNotFoundError:
            pytest.fail(f"{host_module} is gone from the installed Kiro Crew: {_RESYNC}")
        for name, dump in _statements(source).items():
            host.setdefault(name, dump)
    assert copied, copy_name
    for name, dump in copied.items():
        assert host.get(name) == dump, f"{copy_name}.{name} is not the host's: {_RESYNC}"


# the copies need nothing from the gateway


@pytest.mark.parametrize("copy_name", sorted(_COPIES))
def test_a_copy_imports_the_standard_library_alone(copy_name: str) -> None:
    module, _host_modules = _COPIES[copy_name]
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module is not None, ast.unparse(node)
            names = [node.module]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        for name in names:
            top = name.split(".")[0]
            assert top == "__future__" or top in sys.stdlib_module_names, ast.unparse(node)


def test_loading_and_using_the_copies_asks_the_gateway_for_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_host, "_host_attr", lambda module, name: None)
    monkeypatch.setattr(_host, "_host_module", lambda module: None)
    monkeypatch.setattr(_host, "_missing", set())
    for copy_name, (module, _host_modules) in _COPIES.items():
        spec = importlib.util.spec_from_file_location(f"_fresh_{copy_name}", module.__file__)
        assert spec is not None and spec.loader is not None
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
    assert dict(vendor_subprocess_utf8.UTF8_TEXT)["encoding"] == "utf-8"
    assert vendor_llm_helpers._extract_json_of_type('[{"a": 1}]', list) == [{"a": 1}]
    assert vendor_platform_compat.env_key_allowed("PATH", ("PATH",))
    assert "sandbox: FATAL" in vendor_sandbox.LAUNCHER_EXIT_PREFIXES
    assert vendor_json_line.parse_json_object_line(b'{"a": 1}\n') == {"a": 1}
    assert vendor_json_line.recover_line_id(b'{"id": 2, "method": "m", "s": "\xff"}') == 2
    assert _host.missing_names() == []

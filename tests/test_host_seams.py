"""Every place the app reaches the gateway, and what it does when the gateway lacks it.

* ``_host.need`` binds the gateway's own object when it has one; otherwise a stand-in
  that REFUSES every use (and is falsy).
  ``_host.require`` (a call-time lookup) raises ``HostCapabilityMissing``, an
  ``ImportError``, as the built-in's failed import did. Every missing name is reported
  through ``ctx.health``.
* ``_host.sdk``, ``_host.need_sdk`` and ``_host.require_sdk`` read the public backend SDK
  alone, from an SDK at the app's required level, and never a private name in its
  place: ``need_sdk`` binds the same refusing stand-in as ``need`` (a platform literal
  for a constant, a catchable class for an exception), ``require_sdk`` raises.
  ``_host.seam`` reads a ``ctx`` attribute at the level that published it.
* ``ctx.require_owner`` is the owner gate; without it every caller is refused.
* ``ctx.data_dir`` is where the app's data lives, created owner-only.
* ``ctx.turns`` is where the run's and the watchers' agent turns run; a current gateway
  without it is named through ``ctx.health``.
* The hooks the manifest names bind the context, give both workers the gateway's loop,
  start retiring the earlier Bots, and stand both workers down.
* The stdio MCP server starts from ``backend/mcp_launch.py`` in a fresh interpreter.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp.test_utils import make_mocked_request

from auto_improvement.backend import _host, hooks, legacy_bots, pr_watchers, routes, runner, store

APP_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def no_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gateway that provides nothing, with a clean record of what was missing."""
    monkeypatch.setattr(_host, "_host_attr", lambda module, name: None)
    monkeypatch.setattr(_host, "_host_module", lambda module: None)
    monkeypatch.setattr(_host, "_missing", set())


class TestResolution:
    def test_a_provided_name_is_the_gateways_own_object(self) -> None:
        from kiro_crew.security import redact

        assert _host.need("security", "redact") is redact
        assert _host.require("security", "redact") is redact

    def test_a_submodule_named_from_its_package_resolves(self) -> None:
        import kiro_crew.apps.teardown as teardown

        assert _host.need("apps", "teardown") is teardown

    def test_a_missing_name_is_a_stand_in_that_refuses_every_use(self, no_host: None) -> None:
        sandboxed = _host.need("sandbox", "sandboxed_spawn_argv")
        assert not sandboxed
        with pytest.raises(
            _host.HostCapabilityMissing, match="kiro_crew.sandbox.sandboxed_spawn_argv"
        ):
            sandboxed(["git", "status"])
        with pytest.raises(_host.HostCapabilityMissing):
            sandboxed.some_attribute  # noqa: B018
        with pytest.raises(_host.HostCapabilityMissing):
            list(sandboxed)
        with pytest.raises(_host.HostCapabilityMissing):
            with sandboxed:
                pass
        assert _host.missing_names() == ["kiro_crew.sandbox.sandboxed_spawn_argv"]

    def test_a_refusal_is_an_import_error_so_an_import_guard_still_catches_it(
        self, no_host: None
    ) -> None:
        with pytest.raises(ImportError):
            _host.need("security", "redact")("text")
        with pytest.raises(ImportError, match="kiro_crew.security.redact"):
            _host.require("security", "redact")
        with pytest.raises(ImportError):
            _host.require_module("acp")
        assert not _host.need_module("platform_compat")


@pytest.fixture
def hosts(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A gateway whose SDK and private modules hold exactly what each test puts here."""
    found: dict[str, Any] = {}

    def _module(module: str) -> Any:
        return found.get(module)

    def _attr(module: str, name: str) -> Any:
        return getattr(found.get(module), name, None)

    monkeypatch.setattr(_host, "_host_module", _module)
    monkeypatch.setattr(_host, "_host_attr", _attr)
    monkeypatch.setattr(_host, "_missing", set())
    return found


class TestBackendSdkNames:
    """``_host.need_sdk``: the public backend SDK's name, bound at import, from an SDK at
    ``REQUIRED_SDK_LEVEL`` or later, and :func:`_host.need`'s refusing stand-in otherwise;
    never the private name the SDK name wraps."""

    def test_the_sdk_name_is_taken_at_the_required_level(self, hosts: dict[str, Any]) -> None:
        public = object()
        hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=_host.REQUIRED_SDK_LEVEL, rmtree_force=public)
        assert _host.need_sdk("rmtree_force") is public
        assert _host.missing_names() == []

    def test_a_private_name_is_never_taken_in_its_place(self, hosts: dict[str, Any]) -> None:
        hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=_host.REQUIRED_SDK_LEVEL)
        hosts["kiro_crew.platform_compat"] = SimpleNamespace(rmtree_force=object())
        rmtree_force = _host.need_sdk("rmtree_force")
        assert not rmtree_force
        with pytest.raises(_host.HostCapabilityMissing):
            rmtree_force("/nowhere")
        assert _host.missing_names() == ["kiro_crew.apps.backend_sdk.rmtree_force"]

    def test_an_sdk_below_the_required_level_gives_the_refusing_stand_in(
        self, hosts: dict[str, Any]
    ) -> None:
        hosts[_host.SDK] = SimpleNamespace(
            SDK_LEVEL=_host.REQUIRED_SDK_LEVEL - 1, rmtree_force=object()
        )
        rmtree_force = _host.need_sdk("rmtree_force")
        with pytest.raises(ImportError, match="kiro_crew.apps.backend_sdk.rmtree_force"):
            rmtree_force("/nowhere")
        del hosts[_host.SDK]
        assert not _host.need_sdk("rmtree_force")

    def test_an_sdk_name_that_cannot_load_is_one_the_sdk_lacks(self, hosts: dict[str, Any]) -> None:
        class _Sdk:
            SDK_LEVEL = _host.REQUIRED_SDK_LEVEL

            def __getattr__(self, name: str) -> Any:
                raise ImportError(name)

        hosts[_host.SDK] = _Sdk()
        assert not _host.need_sdk("rmtree_force")
        assert _host.missing_names() == ["kiro_crew.apps.backend_sdk.rmtree_force"]

    def test_a_pure_constant_falls_back_to_this_interpreters_value(self, no_host: None) -> None:
        assert _host.need_sdk("IS_WINDOWS") is (sys.platform == "win32")
        assert _host.missing_names() == ["kiro_crew.apps.backend_sdk.IS_WINDOWS"]

    def test_a_missing_exception_class_can_still_be_caught(self, no_host: None) -> None:
        error = _host.need_sdk("GitHookScanError")
        assert issubclass(error, _host.HostCapabilityMissing)
        try:
            raise error("probe")
        except error:
            pass

    def test_every_stand_in_matches_the_pinned_sdk(self) -> None:
        """The literal fallbacks restate the SDK; an exception stand-in stands for a class."""
        import importlib

        published = importlib.import_module(_host.SDK)
        for name, literal in _host._SDK_LITERALS.items():
            assert getattr(published, name) == literal, name
        for name in _host._SDK_EXCEPTIONS:
            assert issubclass(getattr(published, name), Exception), name

    def test_every_name_the_app_takes_is_published_at_the_required_level(self) -> None:
        """Each name is a public export the SDK dates at or below ``REQUIRED_SDK_LEVEL``.

        The pinned SDK is newer than the level the app requires, so finding the name
        on it is not enough: a name published later, or a submodule reached as an
        attribute, would resolve here and refuse on a gateway between the two levels.
        """
        import importlib

        published = importlib.import_module(_host.SDK)
        for name in _host.SDK_NAMES:
            assert _host.sdk(name) is not None, name
            assert name in published.__all__, name
            level = published._EXPORT_LEVELS.get(name, published.BACKEND_SDK_LEVEL)
            assert level <= _host.REQUIRED_SDK_LEVEL, (name, level)


class TestBackendSdkAlone:
    """``_host.sdk`` and ``_host.require_sdk(name)``: the public backend SDK and nothing
    else, from an SDK at ``REQUIRED_SDK_LEVEL`` or later."""

    def test_the_sdk_constant_is_the_one_host_package_spelled_out(self) -> None:
        assert _host.SDK == "kiro_crew.apps.backend_sdk"
        assert _host._HOST_PACKAGE == "kiro_crew"

    def test_the_sdk_name_is_taken_at_the_required_level(self, hosts: dict[str, Any]) -> None:
        public = object()
        hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=_host.REQUIRED_SDK_LEVEL, rmtree_force=public)
        hosts["kiro_crew.platform_compat"] = SimpleNamespace(kill_process_tree=object())
        assert _host.sdk("rmtree_force") is public
        assert _host.require_sdk("rmtree_force") is public
        # Never a private name in the SDK's place.
        assert _host.sdk("kill_process_tree") is None
        assert _host.missing_names() == []

    def test_an_sdk_below_the_required_level_provides_nothing(
        self, hosts: dict[str, Any]
    ) -> None:
        for level in (_host.REQUIRED_SDK_LEVEL - 1, True, "99", None):
            hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=level, rmtree_force=object())
            assert _host.sdk("rmtree_force") is None, level
        hosts[_host.SDK] = SimpleNamespace(rmtree_force=object())
        assert _host.sdk("rmtree_force") is None
        del hosts[_host.SDK]
        assert _host.sdk("rmtree_force") is None

    def test_an_sdk_at_level_97_gives_the_app_no_spawn_and_no_host_git_check(
        self, hosts: dict[str, Any]
    ) -> None:
        """The floor is level 98, where the hook listing and the nested-repository check for
        a git this process runs itself are published: an SDK below it, one level older
        included, gives neither of them, nor the spawns the gate and the admission checker
        run through, so every host-side git call and both spawns refuse, and no private
        name is taken in their place."""
        assert _host.REQUIRED_SDK_LEVEL == 98
        taken = {
            "run_sandboxed": object(),
            "run_sandboxed_async": object(),
            "git_hook_disable_args_unsandboxed": object(),
            "nested_repo_driver_reason_unsandboxed": object(),
        }
        hosts["kiro_crew.sandbox"] = SimpleNamespace(
            sandboxed_spawn_argv=object(), popen_limited=object()
        )
        hosts["kiro_crew.git_config_hooks"] = SimpleNamespace(config_hook_disable_args=object())
        hosts["kiro_crew.platform.update_governance"] = SimpleNamespace(
            nested_repo_exec_driver_reason=object()
        )
        for level in (93, 94, 97):
            hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=level, **taken)
            for name in taken:
                assert _host.sdk(name) is None, (level, name)
                with pytest.raises(_host.HostCapabilityMissing, match=name):
                    _host.need_sdk(name)()
        hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=98, **taken)
        for name, value in taken.items():
            assert _host.sdk(name) is value, name

    def test_an_sdk_that_cannot_load_provides_nothing(self, hosts: dict[str, Any]) -> None:
        class _Sdk:
            def __getattr__(self, name: str) -> Any:
                raise ImportError(name)

        hosts[_host.SDK] = _Sdk()
        assert _host.sdk("rmtree_force") is None

    def test_the_sdk_seam_level_is_the_level_the_sdk_reports(
        self, hosts: dict[str, Any]
    ) -> None:
        """What a keyword added to an SDK name later is detected by: the SDK's own number,
        at any level, and 0 for one that is absent or cannot be read."""
        hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=93)
        assert _host.sdk_seam_level() == 93
        hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=_host.REQUIRED_SDK_LEVEL - 1)
        assert _host.sdk_seam_level() == _host.REQUIRED_SDK_LEVEL - 1
        for level in (True, "99", None):
            hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=level)
            assert _host.sdk_seam_level() == 0, level
        hosts[_host.SDK] = SimpleNamespace()
        assert _host.sdk_seam_level() == 0
        del hosts[_host.SDK]
        assert _host.sdk_seam_level() == 0
        assert _host.missing_names() == []

    def test_an_sdk_whose_level_cannot_be_read_reports_none(
        self, hosts: dict[str, Any]
    ) -> None:
        class _Sdk:
            def __getattr__(self, name: str) -> Any:
                raise ImportError(name)

        hosts[_host.SDK] = _Sdk()
        assert _host.sdk_seam_level() == 0

    def test_on_the_pinned_host_the_sdk_level_is_the_contexts(self, bound_ctx: Any) -> None:
        assert _host.sdk_seam_level() == _host.sdk_level(bound_ctx) >= _host.REQUIRED_SDK_LEVEL

    def test_require_sdk_with_a_name_alone_refuses_and_records_it(
        self, hosts: dict[str, Any]
    ) -> None:
        hosts[_host.SDK] = SimpleNamespace(SDK_LEVEL=_host.REQUIRED_SDK_LEVEL - 1)
        hosts["kiro_crew.platform_compat"] = SimpleNamespace(rmtree_force=object())
        with pytest.raises(ImportError, match="kiro_crew.apps.backend_sdk.rmtree_force"):
            _host.require_sdk("rmtree_force")
        assert _host.missing_names() == ["kiro_crew.apps.backend_sdk.rmtree_force"]
        with pytest.raises(TypeError):
            _host.require_sdk("rmtree_force", sdk="rmtree_force")


class TestSeam:
    """``_host.seam``: a ``ctx`` attribute read with ``getattr``, held to its level."""

    def test_the_bound_context_answers(self, bound_ctx: Any) -> None:
        assert _host.seam("data_dir") == bound_ctx.data_dir

    def test_a_seam_is_read_at_or_above_its_level(self, monkeypatch: pytest.MonkeyPatch) -> None:
        lifecycle = object()
        monkeypatch.setattr(_host, "_ctx", SimpleNamespace(sdk_level=2, lifecycle=lifecycle))
        assert _host.seam("lifecycle", level=2) is lifecycle
        assert _host.seam("lifecycle", level=3) is None
        assert _host.seam("absent", level=0) is None

    def test_a_passed_context_is_read_instead_of_the_bound_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_host, "_ctx", SimpleNamespace(sdk_level=5, data_dir="bound"))
        assert _host.seam("data_dir", level=0, ctx=SimpleNamespace(data_dir="passed")) == "passed"

    def test_no_context_or_an_unreadable_seam_is_no_seam(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Ctx:
            sdk_level = 9

            @property
            def health(self) -> Any:
                raise RuntimeError("unreadable")

        monkeypatch.setattr(_host, "_ctx", None)
        assert _host.seam("data_dir", level=0) is None
        assert _host.seam("health", level=0, ctx=_Ctx()) is None
        assert _host.seam("health", ctx=SimpleNamespace(sdk_level=True, health=object())) is None


def _pool(max_concurrent: int = 0) -> None:
    return None


#: ``ctx.turns`` with the pool, as a gateway that granted the app its turns gives it.
_TURNS = SimpleNamespace(pool=_pool)
#: ``ctx.lifecycle``, which the gateway's context factory always fills in.
_LIFECYCLE = SimpleNamespace(admit=lambda *_a, **_k: None)
_NO_TURNS = (
    "no ctx.turns: the run and the PR watchers run no agent turn (permissions.agentTurns "
    "and permissions.unattended must be declared and approved)"
)


class TestCapabilityReport:
    def test_a_current_gateway_with_everything_reports_nothing(self, bound_ctx: Any) -> None:
        bound_ctx.turns = _TURNS
        bound_ctx.lifecycle = _LIFECYCLE
        assert _host.capability_issues(bound_ctx) == []

    def test_each_missing_seam_is_named(self, no_host: None) -> None:
        old = SimpleNamespace(sdk_level=0)
        issues = _host.capability_issues(old)
        assert any("App Kit level 0" in i for i in issues)
        no_gate = SimpleNamespace(sdk_level=_host.REQUIRED_SDK_LEVEL, turns=_TURNS)
        assert _host.capability_issues(no_gate) == [
            "no ctx.require_owner: every owner-only action is refused",
            "no ctx.audit: an allowed owner-only action is not recorded in the security "
            "event log",
            "no ctx.lifecycle: every run start is refused",
        ]
        _host.need("sandbox", "run_limited")
        assert any("kiro_crew.sandbox.run_limited" in i for i in _host.capability_issues(no_gate))

    def test_a_current_gateway_without_the_turn_pool_is_named(self, bound_ctx: Any) -> None:
        bound_ctx.lifecycle = _LIFECYCLE
        for turns in (None, SimpleNamespace(), SimpleNamespace(pool="not callable")):
            bound_ctx.turns = turns
            assert _host.capability_issues(bound_ctx) == [_NO_TURNS]

    def test_a_gateway_below_the_required_level_is_named(self, bound_ctx: Any) -> None:
        below = _host.REQUIRED_SDK_LEVEL - 1
        old = SimpleNamespace(
            sdk_level=below,
            require_owner=bound_ctx.require_owner,
            audit=bound_ctx.audit,
            lifecycle=_LIFECYCLE,
            turns=_TURNS,
        )
        # Below the level ``_host.seam`` reads no ``ctx.turns`` at all, so the level is the
        # one issue: its sentence already says the operations that need it refuse.
        assert _host.capability_issues(old) == [
            f"App Kit level {below} is below {_host.REQUIRED_SDK_LEVEL}: the backend SDK "
            "names this app takes are not provided, and the operations that need them refuse"
        ]

    def test_a_gateway_at_level_97_is_named_with_the_floor_message(self, bound_ctx: Any) -> None:
        """The words an owner reads on a gateway one level below the floor: level 97 is
        below 98, and the operations that need the SDK refuse."""
        old = SimpleNamespace(
            sdk_level=97,
            require_owner=bound_ctx.require_owner,
            audit=bound_ctx.audit,
            lifecycle=_LIFECYCLE,
            turns=_TURNS,
        )
        assert _host.capability_issues(old) == [
            "App Kit level 97 is below 98: the backend SDK names this app takes are not "
            "provided, and the operations that need them refuse"
        ]

    def test_register_routes_reports_the_issues_through_health(self, bound_ctx: Any) -> None:
        bound_ctx.turns = None
        records = routes.register_routes(bound_ctx)
        assert records
        assert bound_ctx.health.status == "degraded"
        assert any("ctx.turns" in issue for issue in bound_ctx.health.issues)

    def test_sdk_level_reads_only_an_int(self) -> None:
        assert _host.sdk_level(SimpleNamespace(sdk_level=True)) == 0
        assert _host.sdk_level(SimpleNamespace()) == 0
        assert _host.sdk_level(SimpleNamespace(sdk_level=1)) == 1


class TestAuditSeam:
    def test_the_contexts_writer_is_taken(self, bound_ctx: Any) -> None:
        assert _host.audit(bound_ctx) is bound_ctx.audit

    def test_a_context_that_cannot_record_has_no_writer(self) -> None:
        assert _host.audit(None) is None
        assert _host.audit(SimpleNamespace()) is None
        assert _host.audit(SimpleNamespace(audit=None)) is None
        assert _host.audit(SimpleNamespace(audit=SimpleNamespace(record="no"))) is None


class TestOwnerGate:
    @pytest.mark.asyncio
    async def test_no_owner_seam_refuses_everyone(self) -> None:
        request = make_mocked_request("POST", "/api/apps/auto-improvement/run")
        refused = await _host.require_owner(SimpleNamespace(), request, "run_start")
        assert refused.status == 403
        assert json.loads(refused.body)["code"] == "owner_only"

    @pytest.mark.asyncio
    async def test_the_seam_receives_the_bare_operation(self) -> None:
        seen: list[str] = []

        async def gate(_request: Any, operation: str) -> None:
            seen.append(operation)

        ctx = SimpleNamespace(require_owner=gate)
        request = make_mocked_request("POST", "/api/apps/auto-improvement/run")
        assert await _host.require_owner(ctx, request, "run_start") is None
        assert seen == ["run_start"]

    def test_every_owner_gated_route_names_its_operation_bare(self) -> None:
        source = (APP_ROOT / "backend" / "routes.py").read_text(encoding="utf-8")
        assert "require_owner_dashboard_request" not in source
        assert (
            "auto_improvement." not in source.split("def _require_owner", 1)[1].split("\n\n\n")[0]
        )


class TestDataDirectory:
    def test_the_bound_context_names_the_data_root(self, shipped_data_home: Path) -> None:
        assert store.data_dir() == shipped_data_home
        assert shipped_data_home.is_dir()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
    def test_a_recreated_data_root_is_owner_only(
        self, shipped_data_home: Path, tmp_path: Path
    ) -> None:
        # The fixture installs the data root; remove it and its app folder, so the call
        # below is what makes them again.
        assert shipped_data_home.resolve().is_relative_to(tmp_path.resolve())
        shutil.rmtree(shipped_data_home.parent)
        store.data_dir()
        for path in (shipped_data_home, shipped_data_home.parent):
            assert stat.S_IMODE(path.stat().st_mode) == 0o700, path

    def test_without_a_context_it_is_the_folder_the_gateway_names(
        self, shipped_data_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stdio MCP server has no context; the gateway names the same directory.

        The variable's value is the one the gateway hands this app's own manifest entry,
        and it is the directory the gateway's own ``app_data_dir`` gives the app.
        """
        from kiro_crew.apps.bridges_mcp import with_app_mcp_env
        from kiro_crew.apps.manager import app_data_dir

        declared = json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))
        entry = with_app_mcp_env(store.APP_NAME, declared["mcpServers"][store.APP_NAME])
        named = entry["env"][_host.DATA_DIR_ENV]
        assert Path(named) == app_data_dir(store.APP_NAME) == shipped_data_home
        _host.unbind()
        monkeypatch.setenv(_host.DATA_DIR_ENV, named)
        assert store.data_dir() == shipped_data_home

    def test_without_a_context_a_missing_folder_is_made_again(
        self, shipped_data_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Made again where the gateway named it; owner-only where POSIX mode bits apply."""
        assert shipped_data_home.resolve().is_relative_to(tmp_path.resolve())
        shutil.rmtree(shipped_data_home.parent)
        _host.unbind()
        monkeypatch.setenv(_host.DATA_DIR_ENV, str(shipped_data_home))
        assert store.data_dir() == shipped_data_home
        assert shipped_data_home.is_dir()
        if os.name == "posix":
            for path in (shipped_data_home, shipped_data_home.parent):
                assert stat.S_IMODE(path.stat().st_mode) == 0o700, path

    @pytest.mark.parametrize("value", [None, "", "relative/data"])
    def test_with_neither_it_refuses_and_creates_nothing(
        self,
        value: str | None,
        shipped_data_home: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        shutil.rmtree(shipped_data_home.parent)
        workdir = tmp_path / "cwd"
        workdir.mkdir()
        monkeypatch.chdir(workdir)
        _host.unbind()
        if value is None:
            monkeypatch.delenv(_host.DATA_DIR_ENV, raising=False)
        else:
            monkeypatch.setenv(_host.DATA_DIR_ENV, value)
        assert _host.server_data_dir() is None
        with pytest.raises(store.DataDirUnavailable) as refused:
            store.data_dir()
        assert isinstance(refused.value, OSError)
        assert _host.DATA_DIR_ENV in str(refused.value)
        assert not shipped_data_home.parent.exists()
        assert list(workdir.iterdir()) == []

    def test_a_bound_context_wins_over_the_variable(
        self, shipped_data_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        elsewhere = tmp_path / "elsewhere"
        monkeypatch.setenv(_host.DATA_DIR_ENV, str(elsewhere))
        assert store.data_dir() == shipped_data_home
        assert not elsewhere.exists()


class TestHooks:
    @pytest.mark.asyncio
    async def test_startup_binds_the_context_and_gives_the_run_the_loop(
        self, bound_ctx: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        started: list[Any] = []

        async def _start(ctx: Any) -> None:
            started.append(ctx)

        monkeypatch.setattr(legacy_bots, "start", _start)
        monkeypatch.setattr(runner, "get_supervisor", lambda: None)
        monkeypatch.setattr(pr_watchers, "attach_loop", lambda loop: None)
        _host.unbind()
        await hooks.on_startup(bound_ctx)
        assert _host.bound() is bound_ctx
        assert runner._gateway_loop() is asyncio.get_running_loop()
        assert started == [bound_ctx]

    @pytest.mark.asyncio
    async def test_shutdown_stops_both_workers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []
        registry = SimpleNamespace(stop_all=lambda: calls.append("watchers"))
        supervisor = SimpleNamespace(stop=lambda: calls.append("run") or {})
        monkeypatch.setattr(pr_watchers, "get_registry", lambda: registry)
        monkeypatch.setattr(runner, "get_supervisor", lambda: supervisor)
        await hooks.on_shutdown(None)
        assert calls == ["watchers", "run"]

    def test_the_hook_entry_holds_no_state(self) -> None:
        """The gateway executes a hook entry file once per hook; shared state lives elsewhere."""
        import ast

        tree = ast.parse((APP_ROOT / "backend" / "hooks.py").read_text(encoding="utf-8"))
        assigned = [
            target.id
            for node in tree.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        ]
        assert assigned == ["logger"]


class TestMcpLauncher:
    def test_the_stdio_server_answers_from_a_fresh_interpreter(self, tmp_path: Path) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_status", "arguments": {}},
            },
        ]
        env = dict(os.environ, KIROCREW_HOME=str(tmp_path / "home"), PYTHONIOENCODING="utf-8")
        out = subprocess.run(
            [sys.executable, str(APP_ROOT / "backend" / "mcp_launch.py")],
            input="".join(json.dumps(r) + "\n" for r in requests),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            cwd=tmp_path,
            timeout=120,
        )
        assert out.returncode == 0, out.stderr[-2000:]
        replies = [json.loads(line) for line in out.stdout.splitlines() if line.strip()]
        assert [r["id"] for r in replies] == [1, 2, 3]
        assert replies[0]["result"]["serverInfo"]["name"] == "auto-improvement"
        names = {tool["name"] for tool in replies[1]["result"]["tools"]}
        manifest = json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))
        assert names == set(manifest["mcpServers"]["auto-improvement"]["autoApprove"])
        status = json.loads(replies[2]["result"]["content"][0]["text"])
        assert status["status"] == "idle"

    def test_the_launcher_drops_its_own_directory_from_the_path(self) -> None:
        code = (
            "import runpy, sys\n"
            f"sys.argv = [{str(APP_ROOT / 'backend' / 'mcp_launch.py')!r}]\n"
            f"sys.path.insert(0, {str(APP_ROOT / 'backend')!r})\n"
            "ns = runpy.run_path(sys.argv[0], run_name='probe')\n"
            "ns['_register_app_package']()\n"
            f"print({str(APP_ROOT / 'backend')!r} in sys.path)\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == "False"

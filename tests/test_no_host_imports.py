"""The app reaches Kiro Crew only through ``backend/_host.py``, and that reach only shrinks.

An app outside Kiro Crew cannot rely on a private gateway name: it moves with the wheel,
and the pinned tree then breaks silently on the first release that moves it.
Auto-Improvement still drives gateway services no public surface provides yet (PORTING.md
lists each), so its code (``backend``, ``spine``, ``profiles``) reaches the gateway
through the resolver in ``backend/_host.py`` alone, and this test holds what that reach
may be:

* no module has an ``import kiro_crew`` / ``from kiro_crew ...`` statement or an
  ``import_module("kiro_crew...")`` call, the resolver included, and a computed import
  is allowed only where it names this app's own code or the resolver's own lookup;
* the only ``kiro_crew`` string in code (docstrings aside) is ``_host.SDK``, the backend
  SDK package, in the resolver;
* every module reaches the resolver by one spelling, ``from <package> import _host`` and
  then ``_host.<public name>``, so the host-call scan below sees every host call;
* every private host name handed to the resolver (``_host.need``, ``require``,
  ``fallback``, ``need_module``, ``require_module``, and the private half of
  ``need_sdk`` / ``require_sdk``) is on :data:`HOST_NAME_ALLOWLIST`, and every name on it
  is still used: the list only shrinks, and a change that stops using a name removes it;
* ``_host.SDK_NAMES`` lists exactly the backend SDK names the code hands the resolver;
* nothing reads the gateway's dashboard state or its aiohttp Application beyond the
  reads :data:`PINNED_STATE_READS` records, and that record only shrinks too;
* no file names the built-in package.
"""

from __future__ import annotations

import ast
import re
import unittest
from collections import Counter
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
CODE_DIRS = ("backend", "spine", "profiles")
_RESOLVER = APP_ROOT / "backend" / "_host.py"
_SDK = "kiro_crew.apps.backend_sdk"
#: A ``kiro_crew`` module name. ``*``, not ``+``, so the ``kiro_crew.`` piece of an
#: f-string or a concatenation matches too.
_HOST_NAME = re.compile(r"kiro_crew(\.[A-Za-z_]*)*")
#: A string naming the resolver module itself (``._host`` or a dotted path ending in it).
_RESOLVER_MODULE = re.compile(r"(?:.*\.)?_host")

#: The modules whose ``import_module`` is handed a computed name: the resolver, whose
#: names the allowlist below bounds; the stdio MCP launcher, which loads this app's own
#: package; and the two facades, which load their owners by a name built from their own
#: ``__package__`` (``test_the_facades_import_only_their_own_owners``). A computed
#: import anywhere else fails the scan.
_COMPUTED_IMPORTS = frozenset(
    {"backend/_host.py", "backend/mcp_launch.py", "spine/agent_runner.py", "spine/driver.py"}
)

#: Resolver calls handed ``(module, name)``: a private ``kiro_crew.<module>.<name>``.
_NAME_BINDERS = frozenset({"need", "require", "fallback", "need_sdk", "require_sdk"})
#: Resolver calls handed ``(module,)``: a whole private ``kiro_crew.<module>``.
_MODULE_BINDERS = frozenset({"need_module", "require_module"})
#: Resolver calls handed ``(name,)``: the backend SDK's own name, and nothing private.
_SDK_BINDERS = frozenset({"sdk", "require_sdk"})
_BINDERS = _NAME_BINDERS | _MODULE_BINDERS | _SDK_BINDERS

#: Every private host name the code hands the resolver, as ``module.name`` (``module.``
#: for a whole module), relative to ``kiro_crew``. Frozen at the 107 names the app used
#: when this guard landed. It ONLY SHRINKS: a name moves to a public seam, to the
#: backend SDK (``_host.sdk``), or into the app, and leaves this list in the same
#: change; a name is never added here.
HOST_NAME_ALLOWLIST = frozenset(
    {
        "_facade_mirror.",
        "acp.",
        "acp.types.EVENT_COMPLETE",
        "acp.types.EVENT_PERMISSION_REQUEST",
        "acp.types.EVENT_TEXT_CHUNK",
        "acp.types.EVENT_TOOL_CALL",
        "acp.types.EVENT_TOOL_CALL_UPDATE",
        "acp.types.STOP_REASON_STALE_RECOVER",
        "agent.",
        "agent_discovery._read_agent_spec",
        "agent_discovery.list_agents",
        "agent_discovery.served_provider_label",
        "agent_discovery.spec_str",
        "agent_sdk.kas_floor_wait.wait_kas_floor_verdict_blocking",
        "agent_sdk.native_allow_stores.home_leaves",
        "agent_spec_format.is_agent_spec_name",
        "agent_spec_format.is_markdown_spec",
        "agent_spec_format.spec_stem",
        "apps.manager.app_data_dir",
        "apps.manager.app_lifecycle_lock",
        "apps.manager.is_app_enabled",
        "atomic_write.atomic_write",
        "atomic_write.read_json_or",
        "atomic_write.replace_with_retry",
        "config.KiroCrewConfig",
        "config.loader._session_work_dir",
        "config.loader.build_provider_factory",
        "config.loader.config_dir",
        "config.paths.data_home",
        "config.paths.kiro_agents_dir",
        "config.paths.project_agents_dir",
        "config.resolution.DEGRADED_WHOLE_CONFIG",
        "config.sections.KiroCrewAgentConfig",
        "constants.DENY_CAUSE_AUDIT_UNAVAILABLE",
        "constants.DENY_CAUSE_HOOK_ERROR",
        "constants.DENY_CAUSE_POLICY",
        "constants.DENY_CAUSE_SURFACE_POLICY",
        "crew_avatar_seed.default_icon_avatar",
        "dashboard.crash_dump_store.current_process_identity",
        "dashboard.crash_dump_store.pid_identity_alive",
        "dashboard.handlers.source_providers",
        "dashboard.source_providers.hosts.gitlab_hosts_blocking",
        "execution_context.bind_session_execution",
        "execution_context.member_config_for_id",
        "execution_context.resolve_member_execution",
        "git_config_hooks.ConfigHookScanError",
        "git_config_hooks.config_hook_disable_args",
        "git_tmp_packs.reap_stale_tmp_packs",
        "github_runner.gitlab_ambient_token_allowed",
        "history.ConversationLog",
        "hooks.HOOK_REPLY",
        "hooks.HookManager",
        "hooks.TOOL_DENY",
        "hooks.hook_gate_kwargs",
        "hooks.hooks_config_from_config_dict",
        "json_line.parse_json_object_line",
        "json_line.recover_line_id",
        "llm_helpers._extract_json_of_type",
        "llm_helpers._steer_host_deny",
        "member_workspace.AUTO_WORKSPACE",
        "member_workspace.provision_member_workspace",
        "member_workspace.retire_unpublished_workspace",
        "members.record_activity",
        "memory_stores.persist_member_config",
        "memory_stores.provision_member_memory",
        "memory_stores.require_member_memory_store",
        "memory_stores.retire_unpublished_allocation",
        "owner_only_files.ensure_directory",
        "owner_only_files.mkdirs_owner_only",
        "owner_only_files.owner_only_opener_for",
        "owner_only_files.write_text_owner_only_in_home",
        "permission_floor.OUTCOME_PENDING_APPROVAL",
        "permission_floor.OUTCOME_REJECTED_TRANSPORT_FLOOR",
        "platform.context.redact_log_via_context",
        "platform.context.redact_via_context",
        "platform.update_governance.nested_repo_exec_driver_reason",
        "platform_compat.",
        "platform_compat.IS_WINDOWS",
        "platform_compat.SIGKILL",
        "platform_compat.first_linked_ancestor",
        "platform_compat.is_link_or_junction",
        "platform_compat.kill_popen_tree",
        "platform_compat.kill_process_group",
        "platform_compat.kill_process_tree",
        "platform_compat.pgroup_exists",
        "platform_compat.rmtree_force",
        "sandbox.LAUNCHER_EXIT_PREFIXES",
        "sandbox._LAUNCHER_SCRIPT_SUFFIX",
        "sandbox._SANDBOX_ARTIFACT_PREFIX",
        "sandbox.effective_sandbox_mode",
        "sandbox.popen_limited",
        "sandbox.run_limited",
        "sandbox.sandboxed_spawn_argv",
        "sandbox_spawn.scrub_env",
        "security.paths_lists._KIRO_PERMISSION_RULE_LEAVES",
        "security.redact",
        "security.redact_and_truncate",
        "security.redact_credentials",
        "security.redact_exfiltration_urls",
        "security.write_protected_home_paths",
        "sel.sel",
        "shared_crew.admission.OperationKind",
        "shared_crew.turn_gate.run_admitted_or_raise",
        "subprocess_utf8.UTF8_TEXT",
        "user_json.loads_user_json",
        "validation.validate_mcp_tool_arguments",
        "workflows.registry._await_owned",
    }
)

#: The size :data:`HOST_NAME_ALLOWLIST` was frozen at. It never goes up.
_ALLOWLIST_CEILING = 107

#: A read of the gateway's dashboard state or its aiohttp Application, in code.
_STATE_READS = re.compile(
    r"http_app|dashboard_state|DashboardState|\bapp\[|\bapp\.get\(|\brequest\.app\b"
    r"|\bstate\.sessions\b|sessions\.get_or_create|context_builder"
    r"|\b_slots\b|get_slot|notification_bus|notification_rate_limiter"
)

#: module -> {read: count}: every read of the dashboard state or the Application the
#: code makes today. All of it is the member session runtime the crew runner borrows
#: from the dashboard for the Scout and Engineer turns, and it goes when those turns move
#: onto a public seam (R1, the ruling on how the Scout and Engineer turns run). Like the
#: allowlist, this record ONLY SHRINKS.
PINNED_STATE_READS: dict[str, dict[str, int]] = {
    # R1: ``ctx.http_app`` (the accessor, its two reads, the health line naming it) and
    # ``dashboard_state``, which reads ``state`` off that Application.
    "backend/_host.py": {"http_app": 5, "dashboard_state": 1, "app.get(": 1},
    # R1: ``attach_gateway`` takes the sessions and the context builder off that state.
    "backend/crew.py": {"state.sessions": 2, "context_builder": 3},
    # R1: ``on_startup`` hands that state to ``crew.attach_gateway``.
    "backend/hooks.py": {"dashboard_state": 1},
    # R1: the crew runner opens the member sessions through that runtime.
    "spine/crew_runner.py": {"sessions.get_or_create": 1, "context_builder": 2},
}


def _files() -> list[Path]:
    return sorted(p for d in CODE_DIRS for p in (APP_ROOT / d).rglob("*.py"))


def _rel(path: Path) -> str:
    return path.relative_to(APP_ROOT).as_posix()


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imports(tree: ast.Module) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "kiro_crew"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] == "kiro_crew":
                found.append(node.module)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in {"import_module", "__import__"} and node.args:
                arg = node.args[0]
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    found.append(f"<computed import at line {node.lineno}>")
                elif arg.value.split(".")[0] == "kiro_crew":
                    found.append(arg.value)
    return found


def _docstrings(tree: ast.Module) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _code(tree: ast.Module) -> str:
    """The module's code with every docstring and comment dropped (mutates *tree*)."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def _host_strings(tree: ast.Module) -> list[str]:
    """Every string in code naming a ``kiro_crew`` module (docstrings aside)."""
    allowed = _docstrings(tree)
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _HOST_NAME.fullmatch(node.value)
        and id(node) not in allowed
    ]


def _resolver_reach(tree: ast.Module) -> list[str]:
    """Every way *tree* reaches the resolver but the one spelling, as ``<...>`` labels.

    The one spelling is ``from <package> import _host``, then ``_host.<public name>``.
    The host-call scan below reads ``_host.<binder>(...)`` alone, so this is what keeps
    it whole: nothing is imported out of the resolver module, it is bound under no other
    name and nothing else is bound as ``_host``, it is never read as an attribute of its
    package (``backend._host``), every use of ``_host`` reads a public attribute off it
    (never the resolver's own lookup internals), and no string in code names the
    resolver module.
    """
    found: list[str] = []
    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    docstrings = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[-1] == "_host":
                found.append(f"<import out of _host at line {node.lineno}>")
            for alias in node.names:
                if alias.name == "_host" and alias.asname is not None:
                    found.append(f"<_host bound as {alias.asname} at line {node.lineno}>")
                elif alias.name != "_host" and alias.asname == "_host":
                    found.append(f"<{alias.name} bound as _host at line {node.lineno}>")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if "_host" in (alias.name.split(".")[-1], alias.asname):
                    found.append(f"<import of _host at line {node.lineno}>")
        elif isinstance(node, ast.Name) and node.id == "_host" and isinstance(node.ctx, ast.Load):
            parent = parents.get(id(node))
            if not (isinstance(parent, ast.Attribute) and parent.value is node):
                found.append(f"<_host used as a value at line {node.lineno}>")
            elif parent.attr.startswith("_"):
                found.append(f"<_host.{parent.attr} at line {node.lineno}>")
        elif isinstance(node, ast.Attribute) and node.attr == "_host":
            found.append(f"<{ast.unparse(node)} at line {node.lineno}>")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and _RESOLVER_MODULE.fullmatch(node.value)
        ):
            found.append(f"<a string naming _host at line {node.lineno}>")
    return found


def _is_host(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "_host"


def _host_calls(tree: ast.Module, *, resolver: bool = False) -> tuple[list[str], list[str]]:
    """``(private, sdk)``: the host names *tree* hands the resolver.

    A private name is ``module.name``, or ``module.`` for a whole module; an SDK name is
    the backend SDK's own spelling. Only ``_host.<binder>(...)`` is read: every other
    way to the resolver is refused by :func:`_resolver_reach`. In the resolver its own
    bare calls count too, except the ones that pass a caller's arguments on. A call this
    scan cannot read (an argument that is not a literal) and a resolver function taken
    without being called are reported under a ``<...>`` label no allowlist holds.
    """
    private: list[str] = []
    sdk_names: list[str] = []
    called: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and _is_host(func.value):
            fn = func.attr
            called.add(id(func))
        elif resolver and isinstance(func, ast.Name):
            fn = func.id
        else:
            continue
        if fn not in _BINDERS:
            continue
        values = [a.value for a in node.args if isinstance(a, ast.Constant)]
        if len(values) != len(node.args) or not all(isinstance(v, str) for v in values):
            if not (resolver and isinstance(func, ast.Name)):
                private.append(f"<computed _host.{fn} at line {node.lineno}>")
            continue
        sdk_kw = next((k.value for k in node.keywords if k.arg == "sdk"), None)
        if fn in _SDK_BINDERS and len(values) == 1:
            sdk_names.append(values[0])
        elif fn in _MODULE_BINDERS and len(values) == 1:
            private.append(f"{values[0]}.")
        elif fn in _NAME_BINDERS and len(values) == 2:
            private.append(f"{values[0]}.{values[1]}")
            if fn in {"need_sdk", "require_sdk"}:
                if sdk_kw is None:
                    sdk_names.append(values[1])
                elif isinstance(sdk_kw, ast.Constant) and isinstance(sdk_kw.value, str):
                    sdk_names.append(sdk_kw.value or values[1])
                else:
                    private.append(f"<computed sdk= at line {node.lineno}>")
        else:
            private.append(f"<_host.{fn} with {len(values)} names at line {node.lineno}>")
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and _is_host(node.value)
            and node.attr in _BINDERS
            and id(node) not in called
        ):
            private.append(f"<_host.{node.attr} taken uncalled at line {node.lineno}>")
    return private, sdk_names


def _used() -> tuple[set[str], set[str]]:
    private: set[str] = set()
    sdk_names: set[str] = set()
    for path in _files():
        p, s = _host_calls(_tree(path), resolver=path == _RESOLVER)
        private.update(p)
        sdk_names.update(s)
    return private, sdk_names


def _state_reads(tree: ast.Module) -> dict[str, int]:
    return dict(Counter(m.group(0) for m in _STATE_READS.finditer(_code(tree))))


class TestNoHostImports(unittest.TestCase):
    def test_no_module_imports_kiro_crew(self) -> None:
        files = _files()
        self.assertGreater(len(files), 50, "the app's modules were not found")
        for path in files:
            module = _rel(path)
            found = _imports(_tree(path))
            if module in _COMPUTED_IMPORTS:
                # A name this scan cannot see through (`_COMPUTED_IMPORTS` says whose).
                found = [f for f in found if not f.startswith("<computed import")]
            with self.subTest(module=module):
                self.assertEqual(found, [])

    def test_the_resolver_has_no_import_statement_for_kiro_crew(self) -> None:
        tree = _tree(_RESOLVER)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    [a.name for a in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                )
                self.assertFalse(any(n.split(".")[0] == "kiro_crew" for n in names), names)
        self.assertEqual([f for f in _imports(tree) if not f.startswith("<computed")], [])

    def test_the_only_host_name_is_the_backend_sdk_in_the_resolver(self) -> None:
        from auto_improvement.backend import _host

        self.assertEqual(_host.SDK, _SDK)
        for path in _files():
            expected = [_SDK] if path == _RESOLVER else []
            with self.subTest(module=_rel(path)):
                self.assertEqual(_host_strings(_tree(path)), expected)

    def test_the_resolver_is_reached_only_through_its_own_name(self) -> None:
        """``from <package> import _host``, then ``_host.<public name>``: the one spelling
        the host-call scan reads, so no host call can hide from the allowlist."""
        for path in _files():
            if path == _RESOLVER:
                continue
            with self.subTest(module=_rel(path)):
                self.assertEqual(_resolver_reach(_tree(path)), [])

    def test_every_private_host_name_is_on_the_allowlist(self) -> None:
        for path in _files():
            private, _sdk_names = _host_calls(_tree(path), resolver=path == _RESOLVER)
            with self.subTest(module=_rel(path)):
                self.assertEqual(
                    sorted(set(private) - HOST_NAME_ALLOWLIST),
                    [],
                    "a private host name the allowlist does not hold: reach only shrinks, "
                    "so take it from a public seam or the backend SDK instead",
                )

    def test_the_allowlist_only_shrinks(self) -> None:
        private, _sdk_names = _used()
        self.assertEqual(
            sorted(HOST_NAME_ALLOWLIST - private),
            [],
            "no longer used anywhere: remove these from HOST_NAME_ALLOWLIST",
        )
        self.assertLessEqual(len(HOST_NAME_ALLOWLIST), _ALLOWLIST_CEILING)

    def test_sdk_names_lists_every_backend_sdk_name_the_code_uses(self) -> None:
        from auto_improvement.backend import _host

        _private, sdk_names = _used()
        self.assertEqual(_host.SDK_NAMES, tuple(sorted(sdk_names)))

    def test_nothing_reads_the_dashboard_state_or_the_application_beyond_the_record(
        self,
    ) -> None:
        for path in _files():
            module = _rel(path)
            pinned = PINNED_STATE_READS.get(module, {})
            reads = _state_reads(_tree(path))
            with self.subTest(module=module):
                self.assertEqual(
                    {r: n for r, n in reads.items() if n > pinned.get(r, 0)},
                    {},
                    "a read of the gateway's dashboard state or Application that "
                    "PINNED_STATE_READS does not record",
                )

    def test_every_recorded_state_read_is_still_there(self) -> None:
        for module, pinned in PINNED_STATE_READS.items():
            reads = _state_reads(_tree(APP_ROOT / module))
            with self.subTest(module=module):
                self.assertEqual(
                    {r: n for r, n in pinned.items() if reads.get(r, 0) < n},
                    {},
                    "fewer reads than PINNED_STATE_READS records: lower or remove these",
                )

    def test_nothing_names_the_builtin_package(self) -> None:
        for path in _files():
            text = path.read_text(encoding="utf-8")
            with self.subTest(module=_rel(path)):
                self.assertNotIn("apps.builtins", text)

    def test_the_facades_import_only_their_own_owners(self) -> None:
        """``driver`` and ``agent_runner`` import their owner modules by a name built from
        their own ``__package__``, never by a literal, so no host module can be named."""
        for rel in ("spine/driver.py", "spine/agent_runner.py"):
            tree = ast.parse((APP_ROOT / rel).read_text(encoding="utf-8"))
            owners = next(
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "_OWNERS" for t in node.targets)
            )
            with self.subTest(module=rel):
                self.assertIsInstance(owners, ast.Tuple)
                for element in owners.elts:
                    self.assertIsInstance(element, ast.JoinedStr)
                    self.assertIn("__package__", ast.unparse(element))

    def test_the_scan_sees_each_import_form(self) -> None:
        """The detector itself: every spelling it must catch is caught."""
        sample = ast.parse(
            "import kiro_crew\n"
            "import kiro_crew.apps as a\n"
            "from kiro_crew.executors import run_in_embed_pool\n"
            "import importlib\n"
            "importlib.import_module('kiro_crew.embeddings')\n"
            "__import__('kiro_crew')\n"
            "importlib.import_module(name)\n"
            "from . import kiro_crew_like\n"
            "import kiro_crewish\n"
        )
        self.assertEqual(
            _imports(sample),
            [
                "kiro_crew",
                "kiro_crew.apps",
                "kiro_crew.executors",
                "kiro_crew.embeddings",
                "kiro_crew",
                "<computed import at line 7>",
            ],
        )

    def test_the_scan_sees_each_host_call_form(self) -> None:
        sample = ast.parse(
            "a = _host.need('sandbox', 'run_limited')\n"
            "b = _host.require_module('acp')\n"
            "c = _host.need_sdk('files', 'ensure_directory', sdk='ensure_owner_only_dir')\n"
            "d = _host.require_sdk('platform_compat', 'rmtree_force')\n"
            "e = _host.sdk('atomic_write')\n"
            "f = _host.require_sdk('run_sandboxed')\n"
            "g = _host.need('sandbox', name)\n"
            "h = _host.fallback\n"
            "i = other.need('not', 'host')\n"
        )
        private, sdk_names = _host_calls(sample)
        self.assertEqual(
            sorted(private),
            [
                "<_host.fallback taken uncalled at line 8>",
                "<computed _host.need at line 7>",
                "acp.",
                "files.ensure_directory",
                "platform_compat.rmtree_force",
                "sandbox.run_limited",
            ],
        )
        self.assertEqual(
            sorted(sdk_names),
            ["atomic_write", "ensure_owner_only_dir", "rmtree_force", "run_sandboxed"],
        )

    def test_the_scan_sees_each_way_around_the_resolver_name(self) -> None:
        """Each spelling that would hand the resolver a name the host-call scan never
        reads is refused, and the one spelling it reads is not."""
        refused = {
            "from ._host import need\nneed('sandbox', 'run_limited')\n": [
                "<import out of _host at line 1>"
            ],
            "from . import _host as h\nh.require('sandbox', 'run_limited')\n": [
                "<_host bound as h at line 1>"
            ],
            "from . import _host\nhost = _host\nhost.fallback('sandbox', 'run_limited')\n": [
                "<_host used as a value at line 2>"
            ],
            "from . import _host\ngetattr(_host, 'need')('sandbox', 'run_limited')\n": [
                "<_host used as a value at line 2>"
            ],
            "import auto_improvement.backend._host as h\n": ["<import of _host at line 1>"],
            "from .. import backend\nbackend._host.need('sandbox', 'run_limited')\n": [
                "<backend._host at line 2>"
            ],
            "import auto_improvement.backend\n"
            "auto_improvement.backend._host.require('sandbox', 'run_limited')\n": [
                "<auto_improvement.backend._host at line 2>"
            ],
            "from . import store as _host\n": ["<store bound as _host at line 1>"],
            "from . import _host\n_host._host_attr('sandbox', 'run_limited')\n": [
                "<_host._host_attr at line 2>"
            ],
            "import importlib\nimportlib.import_module('auto_improvement.backend._host')\n": [
                "<a string naming _host at line 2>"
            ],
            "import sys\nh = sys.modules[f'{__package__}._host']\n": [
                "<a string naming _host at line 2>"
            ],
        }
        for source, expected in refused.items():
            with self.subTest(source=source):
                self.assertEqual(_resolver_reach(ast.parse(source)), expected)
        allowed = (
            '"""A docstring may name backend._host."""\n'
            "from . import _host\n"
            "from ..backend import _host\n"
            "a = _host.need('sandbox', 'run_limited')\n"
            "b = _host.SDK\n"
            "_host, sep, path = 'git@host:o/r.git'.partition(':')\n"
        )
        self.assertEqual(_resolver_reach(ast.parse(allowed)), [])

    def test_the_scan_sees_each_host_string_form(self) -> None:
        sample = ast.parse(
            '"""A docstring may name kiro_crew.sandbox."""\n'
            "import sys\n"
            "a = 'kiro_crew'\n"
            "b = 'kiro_crew.sandbox'\n"
            "c = sys.modules[f'kiro_crew.{name}']\n"
            "d = 'kiro_crew.' + name\n"
            "e = 'src/kiro_crew'\n"
            "f = 'kiro_crewish'\n"
        )
        self.assertEqual(
            sorted(_host_strings(sample)),
            ["kiro_crew", "kiro_crew.", "kiro_crew.", "kiro_crew.sandbox"],
        )

    def test_the_scan_sees_each_state_read_form(self) -> None:
        sample = ast.parse(
            '"""A docstring may name ctx.http_app and app["state"]."""\n'
            "import logging\n"
            "logger = logging.getLogger('kirocrew.app.probe')\n"
            "a = ctx.http_app\n"
            "b = self.app['state']\n"
            "c = app.get('state')\n"
            "d = state.sessions\n"
            "e = sessions.get_or_create(key)\n"
            "f = runtime.context_builder\n"
            "g = request.app\n"
            "h = request.app_name\n"
        )
        self.assertEqual(
            _state_reads(sample),
            {
                "http_app": 1,
                "app[": 1,
                "app.get(": 1,
                "state.sessions": 1,
                "sessions.get_or_create": 1,
                "context_builder": 1,
                "request.app": 1,
            },
        )


if __name__ == "__main__":
    unittest.main()

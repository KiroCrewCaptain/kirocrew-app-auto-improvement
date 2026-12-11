"""Auto-improvement regressions: which tool requests the unattended agent is granted.

Discovery's forced answer asks for no tools, the credential-env strip has one definition,
the protected-branch denylist sees what git sees, discovery is not pre-authorized and has
no shell, and the gateway gate the agent turns run under keeps both deny inputs.
"""

from __future__ import annotations

import json
from pathlib import Path

from auto_improvement.tests.dogfood_learnings_helpers import (  # noqa: F401
    _cwd_is_the_scratch_dir,
)


class TestToolRequestsAreGated:
    """An empty allowlist means NO tools, never "unrestricted".

    Discovery's forced re-emit asks for an answer with no more reading: it passes
    `allowed_tools=[]` and a one-step cap. The pooled turn keeps its agent's own allowlist,
    so there the cap is what ends any further reading; the empty list still states what
    the call site means.
    """

    def test_the_no_tools_call_site_still_means_no_tools(self) -> None:
        """Pins the caller this distinction exists for, so a refactor cannot quietly
        re-widen it."""
        from pathlib import Path

        src = (Path(__file__).resolve().parent.parent / "spine" / "agent_discovery.py").read_text(
            encoding="utf-8"
        )
        assert "allowed_tools=[]" in src, "the forced-answer call site changed shape"


class TestSecurityDecisionsAreNotDuplicated:
    """One decision, one definition.

    The empty-allowlist inversion (`[]` read as "unrestricted") was fixed in the session
    path and survived in the SUBPROCESS path, because that decision existed twice. Review
    caught the second copy. Auditing afterwards found the same anti-pattern in
    `strip_credential_env` — identical in two modules, with nothing keeping them in sync.

    This test is the thing that keeps them in sync.
    """

    def test_the_credential_env_strip_has_exactly_one_definition(self) -> None:
        from pathlib import Path

        app = Path(__file__).resolve().parent.parent
        # `.as_posix()`, not `str()`: on Windows `relative_to` renders `spine\push_policy.py`,
        # which both fails the forward-slash comparison below and slips past the `"tests/"`
        # filter — a portability bug in the test, not the code. POSIX-normalize so the one
        # invariant it pins holds on every OS.
        definers = [
            f.relative_to(app).as_posix()
            for f in app.rglob("*.py")
            if "def strip_credential_env(" in f.read_text(encoding="utf-8")
            and "tests/" not in f.relative_to(app).as_posix()
        ]
        assert definers == ["spine/push_policy.py"], (
            f"strip_credential_env is defined in {definers} — a duplicated security "
            "decision is how the empty-allowlist inversion survived in one copy"
        )

    def test_the_gate_uses_the_same_object(self) -> None:
        """Importing it is not enough — it must resolve to ONE function."""
        from auto_improvement.profiles.github_repo.profile import (
            strip_credential_env as gate,
        )
        from auto_improvement.spine.push_policy import (
            strip_credential_env as canonical,
        )

        assert gate is canonical


class TestProtectedBranchDenylistResistsRespelling:
    """A denylist must see the branch the way git does, not the way it was typed.

    Review had just found that the shell denylist was evadable by re-nesting a command
    (`sh -c "git push"`). Auditing the OTHER denylist in this branch for the same class
    of weakness found it: `is_protected_branch` matched a normalized SHORT name, so
    `refs/heads/main` — the same ref, accepted by `git push` verbatim — sailed past it
    and `authorize_direct_push` said yes.

    Reachable, not theoretical: `branch` is in `routes._CONFIG_WRITABLE`, so a
    `PUT /settings` sets it with no shape check on write, and both `commit_finding` and the
    driver's direct-push path feed it straight to `normalize_branch`.

    The first fix stripped prefixes in ONE ordered pass, which still let
    `origin/refs/heads/main` through — measured. Hence a loop until stable, and hence
    this test enumerating the respellings rather than the two I happened to think of.
    """

    #: Every spelling of a protected ref that git itself would accept.
    RESPELLINGS = (
        "main",
        "master",  # wokeignore:rule=master
        "origin/main",
        "upstream/main",
        "refs/heads/main",
        "refs/remotes/origin/main",
        "origin/refs/heads/main",
        "refs/heads/master",  # wokeignore:rule=master
        "Refs/Heads/Main",
        "ORIGIN/REFS/HEADS/MAIN",
        "origin/origin/main",
        "  refs/heads/main  ",
    )

    #: Branches the loop legitimately pushes to. Over-blocking these is also a bug.
    ALLOWED = (
        "feat/x",
        "refs/heads/feat/x",
        "origin/feat/x",
        "auto-improvement/bug-abc123",
        "mainstay",
        "refs/heads/remaster",  # wokeignore:rule=master
    )

    def test_no_respelling_of_a_protected_branch_is_allowed(self) -> None:
        from auto_improvement.spine.push_policy import (
            is_protected_branch,
        )

        evasions = [b for b in self.RESPELLINGS if not is_protected_branch(b)]
        assert evasions == [], f"these spell a protected branch but were allowed: {evasions}"

    def test_legitimate_branches_are_still_pushable(self) -> None:
        """A denylist that blocks the working branch stops the loop, not an attacker."""
        from auto_improvement.spine.push_policy import (
            is_protected_branch,
        )

        blocked = [b for b in self.ALLOWED if is_protected_branch(b)]
        assert blocked == [], f"these are ordinary branches but were refused: {blocked}"

    def test_the_authorize_gate_agrees_with_the_predicate(self) -> None:
        """`is_protected_branch` is the predicate; `authorize_direct_push` is what the
        callers actually ask. A fix that lands on only one of them fixes nothing."""
        from auto_improvement.spine.push_policy import (
            authorize_direct_push,
        )

        for spelling in self.RESPELLINGS:
            ok, _reason = authorize_direct_push(direct_commit=True, branch=spelling)
            assert ok is False, f"authorize_direct_push permitted {spelling!r}"

    def test_normalization_terminates_on_a_pathological_value(self) -> None:
        """The strip loop is bounded on purpose: `origin/` repeated must not spin, and a
        value that is NOTHING but prefixes must not normalize to an empty allowed name."""
        from auto_improvement.spine.push_policy import (
            is_protected_branch,
            normalize_branch,
        )

        assert normalize_branch("origin/" * 200 + "main") != ""
        # Deep nesting is not a bypass at any depth the loop does cover.
        assert is_protected_branch("origin/" * 3 + "main") is True
        # And a pure-prefix value is not silently turned into something pushable.
        assert normalize_branch("refs/heads/") == "" or normalize_branch("refs/heads/") == "refs"


class TestTheDiscoveryAgentIsNotPreAuthorized:
    """`allowedTools` auto-approves a tool, and an auto-approved tool never reaches the
    platform governance chokepoint.

    Verified against this repo's own architecture rather than assumed:
    `hooks.on_tool_call` runs only from the `EVENT_PERMISSION_REQUEST` branch, and the
    `EVENT_TOOL_CALL` branch is documented informational-only — "the tool is already
    running (auto-approved by kiro-cli), so hook results cannot block execution"
    (`hooks.py`). `governance.md` states the consequence directly: an agent that writes
    itself into `allowedTools` makes kiro-cli stop sending permission requests and
    "Plane A never runs at all" for that tool.

    So pre-authorizing `execute_bash`/`fs_read` made the governance gate — the enterprise
    ceiling, the denied rules the owner turned on, and the `~/.aws`/`~/.ssh` sensitive-path
    blocks —
    inert for exactly the tools a repository prompt injection would want. `tools` is
    retained (the agent can still REQUEST them, and each request is then governed and
    audited); only the blanket pre-approval goes. This matches the sibling
    `pr-author.json`, which ships no `allowedTools`, and the computer-use precedent of
    granting `tools` but deliberately not `allowedTools`.

    GenAI tool-use security guidance is explicit that capabilities must be least-privilege
    and default-deny: "Ensure restrictions are placed on tool access to prevent unintended
    access."

    Raised by the GPT review of this branch.
    """

    @staticmethod
    def _agent_configs() -> list[Path]:
        root = Path(__file__).resolve().parents[1] / "agents"
        return sorted(root.glob("*.json"))

    def test_no_builtin_agent_pre_authorizes_any_tool(self) -> None:
        configs = self._agent_configs()
        assert configs, "the agent configs moved — this guard would silently pass"
        for path in configs:
            spec = json.loads(path.read_text(encoding="utf-8"))
            assert not spec.get("allowedTools"), (
                f"{path.name} pre-authorizes {spec.get('allowedTools')} — an auto-approved "
                "tool never reaches hooks.on_tool_call, so governance cannot see it"
            )

    def test_the_watcher_agent_still_declares_the_tools_it_needs(self) -> None:
        """Removing the pre-approval must not leave the agent unable to ask. The PR watcher
        runs its own agent (``pr-fixer.json``), whose turn reads, searches and edits files and
        asks for each; the app runs its shell steps, so the agent declares no shell."""
        spec = json.loads(
            (Path(__file__).resolve().parents[1] / "agents" / "pr-fixer.json").read_text(
                encoding="utf-8"
            )
        )
        assert {"fs_read", "grep", "fs_write"} <= set(spec.get("tools") or [])
        assert "execute_bash" not in (spec.get("tools") or [])


class TestDiscoveryHasNoShell:
    """Discovery ran with `allowed_tools=["Read", "Grep", "Glob", "Bash"]` under a comment
    reading "read-only investigation". `Bash` is not read-only, and this agent runs in the
    SHARED clone — the tree the loop later stages and commits from.

    So a prompt-injection in the target repository's own source (which discovery exists to
    READ, and which the prompt explicitly treats as untrusted content elsewhere) could edit
    the shared clone, and a later `git add -A` in the commit path would publish an edit no
    measurement ever gated. `allowed_tools` also AUTO-APPROVES, so such a call never reaches
    the platform governance chokepoint — the hazard `TestTheDiscoveryAgentIsNotPreAuthorized`
    already records for other tools.

    Nothing needs it: `_build_prompt`'s own docstring says "Read-only investigation" and names
    only Read and Grep, and the prompt text never mentions a shell, a command, or git —
    verified by grep, 0 matches. Raised by the GPT review.
    """

    def test_discovery_is_not_granted_a_shell(self) -> None:
        import inspect

        from auto_improvement.spine import agent_discovery as ad

        src = inspect.getsource(ad)
        for line in src.splitlines():
            if "allowed_tools=" not in line:
                continue
            assert (
                '"Bash"' not in line and "'Bash'" not in line
            ), f"discovery grants a write-capable shell in the SHARED clone: {line.strip()}"

    def test_the_reading_tools_are_still_granted(self) -> None:
        """Removing the shell must not leave discovery unable to read — that would silently
        turn every cycle into "0 findings" rather than a visible failure."""
        import inspect

        from auto_improvement.spine import agent_discovery as ad

        src = inspect.getsource(ad)
        grants = [ln for ln in src.splitlines() if "allowed_tools=[" in ln and "[]" not in ln]
        assert grants, "the discovery tool grant disappeared entirely"
        for tool in ('"Read"', '"Grep"'):
            assert any(tool in ln for ln in grants), f"discovery lost {tool}"
        # Not Glob: KAS runs it without a permission request, so an unattended turn could
        # not hold it to the clone, and the gateway refuses an agent that declares it.
        assert not any('"Glob"' in ln for ln in grants), "discovery grants Glob"

    def test_the_prompt_does_not_advertise_a_shell_it_lacks(self) -> None:
        """The prompt must not offer shell COMMANDS the agent cannot run — otherwise it
        burns turns on refused calls. Advertising "read-only Bash: `sed -n`, `grep`,
        `git grep`" is both dishonest and unsafe: that instruction is GUIDANCE, and the
        grant behind it permits writes regardless. Saying "there is NO shell" is fine and
        desirable; naming `sed`/`git grep` as available is not.
        """
        import inspect
        import re

        from auto_improvement.spine import agent_discovery as ad

        prompt_src = inspect.getsource(ad._build_prompt)
        # Backticked shell invocations are the offer; prose about the absence of a shell is not.
        offers = re.findall(r"`(sed[^`]*|git grep[^`]*|bash[^`]*)`", prompt_src, re.IGNORECASE)
        assert offers == [], f"the prompt offers shell commands the agent cannot run: {offers}"


class TestTheGatewayGateKeepsBothDenyInputs:
    """The app builds no governance gate of its own: its agent turns run on the gateway's
    turn pool, whose own hook manager judges each call. These pin two properties of that
    gateway gate the turns rely on.

    1. The keystone overlay (`hooks_config_from_config_dict`) carries a denied command the
       owner wrote, which plain `HooksConfig.from_dict` never reads.
    2. A shell call whose command could not be recovered is denied by the floor that has no
       toggle, and is never judged on its LLM-authored title.
    """

    def test_the_two_config_builders_really_differ(self, tmp_path, monkeypatch) -> None:
        """The overlay carries the owner's own rule and plain `from_dict` does not:
        measured, not asserted."""
        import json

        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
        from kiro_crew.config.loader import denied_commands_path
        from kiro_crew.hooks import HooksConfig, hooks_config_from_config_dict

        path = denied_commands_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"user_added": [{"id": "r1", "pattern": r"^curl\s", "enabled": True}]}),
            encoding="utf-8",
        )
        bare = HooksConfig.from_dict({})
        overlaid = hooks_config_from_config_dict({})
        assert [p.pattern for p in bare.denied_commands_user_added] == []
        assert [p.pattern for p in overlaid.denied_commands_user_added] == [
            r"^curl\s"
        ], "the keystone overlay no longer carries user-added rules"

    def test_an_unrecoverable_shell_command_is_denied(self) -> None:
        """A shell call with no recoverable command is denied, by the real HookManager."""
        from kiro_crew.hooks import TOOL_DENY, HookManager, HooksConfig

        manager = HookManager(HooksConfig.from_dict({}))
        result = manager.on_tool_call(
            "run a helpful script",  # an LLM-authored title, not a command
            session_key="s",
            agent="a",
            app="auto-improvement",
            tool_kind="execute_bash",
            raw_params=None,
            command=None,
            is_shell=True,
        )
        assert (
            getattr(result, "action", "") == TOOL_DENY
        ), "a shell tool with no recoverable command was not denied by default"

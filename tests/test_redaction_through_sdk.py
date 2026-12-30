"""Outbound redaction runs on the backend SDK's ``scrub_outbound``, at least as strong as before.

``backend/redaction.py`` is the one place the app names that SDK function. Every
outbound site (an error payload, the display diff, an MCP result, a commit subject,
PR prose, the activity feed, a watcher log line) and the push secret scan go
through it. These tests hold three things on synthetic credentials built at run
time:

* Nothing the host's own passes removed survives: each of the private functions the
  sites called before is the oracle, and the helper removes every value it removed.
* The push secret scan refuses exactly what it refused before.
* The operational log lines in ``backend/``, ``spine/`` and ``profiles/`` go through
  the backend SDK's ``redact_log_line``, the host's log redactor by reference, which runs the
  credential pass whatever the owner's redaction setting says.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path

import pytest

from auto_improvement.backend import _host, redaction
from auto_improvement.tests.synthetic_credentials_helpers import aws_secret, github_classic, synth

_APP_ROOT = Path(__file__).resolve().parent.parent
_CODE_DIRS = ("backend", "spine", "profiles")

_GLPAT = "glpat-" + synth(20, seed=7)
_GITHUB = github_classic()
_AWS_SECRET = aws_secret()
_PASSWORD = synth(24, seed=5)
_QUERY = synth(400, seed=9)

#: (name, text, the values the text carries that must not leave).
_CASES = (
    ("labelled", f"aws_secret_access_key={_GLPAT}", (_GLPAT,)),
    ("github token", f"push used {_GITHUB} for auth", (_GITHUB,)),
    ("aws secret", f"aws_secret_access_key={_AWS_SECRET}", (_AWS_SECRET,)),
    (
        "userinfo password",
        f"fatal: could not read from https://ci-bot:{_PASSWORD}@git.example.com/r.git",
        (_PASSWORD,),
    ),
    ("long query", f"see https://collector.example.net/c?d={_QUERY} now", (_QUERY,)),
    ("plain", "gate: build GREEN", ()),
)


def _host_passes() -> dict[str, Callable[[str], str]]:
    """The private host functions the sites called before, as text-in, text-out."""
    from kiro_crew import security
    from kiro_crew.platform import context as host_context

    return {
        "security.redact": security.redact,
        "security.redact_and_truncate": lambda t: security.redact_and_truncate(t, 100_000),
        "security.redact_credentials": lambda t: security.redact_credentials(t)[0],
        "security.redact_exfiltration_urls": lambda t: security.redact_exfiltration_urls(t)[0],
        "platform.context.redact_via_context": host_context.redact_via_context,
        "platform.context.redact_log_via_context": host_context.redact_log_via_context,
    }


class TestTheSeam:
    def test_the_helper_is_the_backend_sdks_own_function(self) -> None:
        from kiro_crew.apps import backend_sdk

        assert redaction.scrub_outbound is backend_sdk.scrub_outbound
        assert "scrub_outbound" in _host.SDK_NAMES

    def test_a_gateway_without_the_pass_refuses_rather_than_passing_text_through(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What ``_host.need_sdk`` binds below the app's level: every call raises, so
        each caller lands in its own fail-closed answer."""
        stand_in = _host.Unavailable(f"{_host.SDK}.scrub_outbound")
        monkeypatch.setattr(redaction, "scrub_outbound", stand_in)
        with pytest.raises(_host.HostCapabilityMissing):
            redaction.redact(f"aws_secret_access_key={_GLPAT}")
        with pytest.raises(_host.HostCapabilityMissing):
            redaction.credential_findings(f"aws_secret_access_key={_GLPAT}")


class TestEqualOrStronger:
    def test_the_premise_the_host_passes_remove_these_values(self) -> None:
        """Without this the superset check below could pass on values nothing removes."""
        from kiro_crew import security

        assert _GLPAT not in security.redact(f"aws_secret_access_key={_GLPAT}")
        userinfo = f"https://ci-bot:{_PASSWORD}@git.example.com/r.git"
        assert _PASSWORD not in security.redact(userinfo)

    @pytest.mark.parametrize("name, text, secrets", _CASES, ids=[c[0] for c in _CASES])
    def test_every_value_a_host_pass_removed_is_removed_by_the_helper(
        self, name: str, text: str, secrets: tuple[str, ...]
    ) -> None:
        out = redaction.redact(text)
        for host_name, host_pass in _host_passes().items():
            host_out = host_pass(text)
            for secret in secrets:
                if secret not in host_out:
                    assert secret not in out, f"{name}: {host_name} removed it, the helper did not"

    def test_plain_text_is_left_as_it_is(self) -> None:
        assert redaction.redact("gate: build GREEN") == "gate: build GREEN"

    def test_a_suspicious_link_never_leaves_whole(self) -> None:
        """The SDK's pass also replaces a link the dashboard would block (here a
        400-character query) with a tag naming its host. The text around it stays."""
        from kiro_crew import security

        text = f"see https://collector.example.net/c?d={_QUERY} now"
        out = redaction.redact(text)
        assert _QUERY not in out
        assert out.startswith("see ") and out.endswith(" now")
        if _QUERY in security.redact(text):
            # The credential pass alone kept the value: the link pass is what removed it.
            assert "[REDACTED: suspicious URL to collector.example.net]" in out

    def test_redact_then_bound_keeps_no_fragment(self) -> None:
        """The callers bound the RESULT. A token straddling the bound leaves no run of
        its characters on the near side."""
        text = "x" * 189 + " " + f"aws_secret_access_key={_GLPAT}" + " tail"
        bound = text.index(_GLPAT) + 10
        bounded = redaction.redact(text)[:bound]
        for i in range(len(_GLPAT) - 7):
            assert _GLPAT[i : i + 8] not in bounded


class TestThePushScanRefusesWhatItRefusedBefore:
    @pytest.mark.parametrize("name, text, secrets", _CASES, ids=[c[0] for c in _CASES])
    def test_the_verdict_equals_the_two_host_scanners(
        self, name: str, text: str, secrets: tuple[str, ...]
    ) -> None:
        from kiro_crew import security

        from auto_improvement.spine.push_policy import scan_content_for_secrets

        _, cred_hits = security.redact_credentials(text)
        _, exfil_hits = security.redact_exfiltration_urls(text)
        before = not (list(cred_hits) or list(exfil_hits))
        assert scan_content_for_secrets(text)[0] is before, name

    def test_a_password_in_a_url_is_refused(self) -> None:
        from auto_improvement.spine.push_policy import SCAN_HIT, scan_content_for_secrets

        diff = f"+REMOTE = 'https://ci-bot:{_PASSWORD}@git.example.com/r.git'\n"
        assert scan_content_for_secrets(diff) == (False, SCAN_HIT)


class TestTheLogLinesKeepTheHostsLogRedactor:
    """The operational log lines take the backend SDK's ``redact_log_line``.

    That name is ``platform.context.redact_log_via_context`` by reference, looked up at
    each call: the pass the gateway runs on its own log lines. It runs the credential
    pass whatever the owner's redaction setting says, inside an output seam opened while
    that setting is off too, and it never raises: a log line it cannot scan is withheld.
    Each site cuts the pass's result to its bound, never the text before the pass.
    """

    #: Each module that logs through the pass, and how many log lines call it.
    _CALLS = {
        "backend/routes.py": 1,
        "profiles/pr_recipe_base.py": 2,
        "spine/driver_commit.py": 9,
        "spine/driver_publish.py": 1,
    }
    _SITES = tuple(_CALLS)

    @staticmethod
    def _calls(path: Path) -> list[tuple[ast.Call, ast.AST | None]]:
        """Every ``redact_log_line(...)`` call in *path*, with the node that holds it."""
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        return [
            (node, parents.get(node))
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "redact_log_line"
        ]

    def test_each_log_site_binds_the_hosts_own_helper(self) -> None:
        from kiro_crew.apps import backend_sdk

        from auto_improvement.backend import routes
        from auto_improvement.profiles import pr_recipe_base
        from auto_improvement.spine import driver_commit, driver_publish

        assert "redact_log_line" in _host.SDK_NAMES
        for module in (routes, pr_recipe_base, driver_commit, driver_publish):
            assert module.redact_log_line is backend_sdk.redact_log_line
            assert not hasattr(module, "redact_log_via_context")

    def test_only_those_modules_bind_it_and_each_still_calls_it(self) -> None:
        binders: set[str] = set()
        callers: set[str] = set()
        for top in _CODE_DIRS:
            for path in sorted((_APP_ROOT / top).rglob("*.py")):
                rel = path.relative_to(_APP_ROOT).as_posix()
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    func = node.func
                    if isinstance(func, ast.Name) and func.id == "redact_log_line":
                        callers.add(rel)
                    args = [a.value for a in node.args if isinstance(a, ast.Constant)]
                    if "redact_log_line" in args:
                        binders.add(rel)
        assert binders == set(self._SITES)
        assert callers == set(self._SITES)

    def test_every_log_line_cuts_the_result_and_never_the_input(self) -> None:
        """Each call is the value of a ``[:N]`` cut, and no cut sits inside its argument."""
        for rel, count in self._CALLS.items():
            calls = self._calls(_APP_ROOT / rel)
            assert len(calls) == count, rel
            for call, holder in calls:
                where = f"{rel}:{call.lineno}"
                assert isinstance(holder, ast.Subscript) and holder.value is call, where
                cut = holder.slice
                assert isinstance(cut, ast.Slice) and cut.lower is None, where
                assert isinstance(cut.upper, ast.Constant) and cut.upper.value > 0, where
                inner = [n for a in call.args for n in ast.walk(a) if isinstance(n, ast.Subscript)]
                assert not any(isinstance(n.slice, ast.Slice) for n in inner), where

    def test_it_is_the_gateways_log_pass_looked_up_at_each_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """By reference: a change to the gateway's pass reaches every site's binding."""
        from kiro_crew.platform import context as host_context

        from auto_improvement.spine import driver_commit

        seen: list[str] = []
        answer = "<the gateway's answer>"

        def _owner(text: str) -> str:
            seen.append(text)
            return answer

        monkeypatch.setattr(host_context, "redact_log_via_context", _owner)
        line = "".join(["a log line ", "built at run time"])

        assert driver_commit.redact_log_line(line) is answer
        assert len(seen) == 1 and seen[0] is line

    @pytest.mark.parametrize("seam", ["logs", "chat"])
    def test_a_credential_stays_masked_with_redaction_published_off(
        self, seam: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew import redaction_seams, security
        from kiro_crew.testing.synthetic_credentials import github_classic

        from auto_improvement.spine import driver_commit

        token = github_classic(seed=13)
        line = f"git push failed: the remote said {token} here"
        monkeypatch.setattr(redaction_seams, "_redaction_off", True)
        with redaction_seams.output_seam(seam):
            answer = driver_commit.redact_log_line(line)
            # The control: in this seam the outbound pass stands down, so this test
            # cannot pass on a scope that never stood anything down.
            assert security.redact(line) == line
            assert token in redaction.scrub_outbound(line).text

        assert token not in answer
        assert answer.startswith("git push failed: the remote said ")

    def test_a_cut_after_the_pass_keeps_no_part_of_the_credential(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew import redaction_seams, security
        from kiro_crew.testing.synthetic_credentials import github_classic

        from auto_improvement.spine import driver_commit

        token = github_classic(seed=29)
        text = "x" * 189 + " " + token
        half = len(token) // 2
        end = len(text) - half
        monkeypatch.setattr(redaction_seams, "_redaction_off", True)
        with redaction_seams.output_seam("logs"):
            cut = driver_commit.redact_log_line(text)[:end]
            # The control: a pass that stood down here leaves a fragment for the cut.
            assert token[: half - 1] in security.redact(text)[:end]

        assert token[:half] not in cut
        assert token[half:] not in cut

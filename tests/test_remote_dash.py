"""A stored ``origin_url`` that starts with a dash is no push target.

git reads a dash-led operand of ``fetch``/``push`` as an option, and the upload
program option names a program it runs. The remote check refuses that value, and
each fetch/push of the stored remote puts ``--`` before the URL. Local paths and
allowlisted https/ssh remotes are unchanged, and ``--`` keeps a real local
fetch and push working.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from auto_improvement.backend import clone_setup

_APP = Path(clone_setup.__file__).resolve().parents[1]

#: Every fetch/push of the stored remote: ``(file, git verb, URL variable)``.
_SITES = (
    ("backend/commit.py", "fetch", "remote_url"),
    ("backend/commit.py", "push", "url"),
    ("spine/driver_publish.py", "push", "fetch_url"),
    ("spine/driver_publish.py", "fetch", "fetch_url"),
    ("profiles/pr_recipe_base.py", "push", "url"),
)


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("value", ["--upload-pack=x", "-u x", "--bare", "-"])
def test_a_dash_led_origin_url_is_refused(value: str) -> None:
    assert clone_setup._is_allowed_remote(value) is False
    assert clone_setup.resolve_origin_url({"origin_url": value}) == ""


@pytest.mark.parametrize(
    "value",
    [
        "../bare.git",
        "/tmp/bare.git",
        "file:///tmp/bare.git",
        "my-repo.git",
        "https://github.com/o/r.git",
    ],
)
def test_local_paths_and_allowlisted_remotes_still_pass(value: str) -> None:
    assert clone_setup._is_allowed_remote(value) is True


def test_ssh_origin_still_passes() -> None:
    assert clone_setup._is_allowed_remote("git@github.com:o/r.git") is True


def _sequences(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.List):
            yield node.elts
        elif isinstance(node, ast.Call):
            yield node.args


@pytest.mark.parametrize(("rel", "verb", "var"), _SITES)
def test_each_fetch_and_push_ends_options_before_the_url(rel: str, verb: str, var: str) -> None:
    tree = ast.parse((_APP / rel).read_text(encoding="utf-8"))
    hits = []
    for elts in _sequences(tree):
        consts = [e.value for e in elts if isinstance(e, ast.Constant)]
        at = [i for i, e in enumerate(elts) if isinstance(e, ast.Name) and e.id == var]
        if verb in consts and at:
            hits.append(elts[at[0] - 1])
    assert hits, f"{rel}: no `{verb}` argv with {var}"
    for before in hits:
        assert isinstance(before, ast.Constant) and before.value == "--", rel


def test_end_of_options_keeps_a_relative_path_fetch_and_push_working(tmp_path: Path) -> None:
    """The real git fetch/push shapes with ``--`` against a local bare remote."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-q", "-b", "main", cwd=seed)
    _git(
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "s",
        cwd=seed,
    )
    assert (
        _git(
            "clone", "-q", "--bare", str(seed), str(tmp_path / "bare.git"), cwd=tmp_path
        ).returncode
        == 0
    )
    fetched = _git("fetch", "--quiet", "--", "../bare.git", "+refs/heads/main:refs/x", cwd=seed)
    assert fetched.returncode == 0, fetched.stderr
    pushed = _git("push", "--", "../bare.git", "HEAD:refs/heads/work", cwd=seed)
    assert pushed.returncode == 0, pushed.stderr
    assert _git("rev-parse", "refs/heads/work", cwd=tmp_path / "bare.git").returncode == 0

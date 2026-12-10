"""What the spine's agent prompts and focus lists need to know about a target's language.

The spine is language-neutral in its gates, measurement and keep/revert logic, but two
places still have to SPEAK the target's language: discovery (which files to focus on,
which are tests, what a defect looks like) and fix authoring (where the reproducing test
goes, how to lint). Those words used to be hard-coded Python. A profile now supplies a
:class:`SourceLanguage` as its optional ``language`` attribute; the spine falls back to
:data:`PYTHON` when the attribute is absent, so every existing profile behaves exactly as
before.

This module holds only data and pure predicates. It imports nothing from a profile, so
the dependency arrow still points profile -> spine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

__all__ = ["SourceLanguage", "PYTHON", "language_of"]


def _python_is_test_path(rel: str) -> bool:
    p = rel.replace("\\", "/")
    return (
        p.startswith("test/")
        or p.startswith("tests/")
        or "/test/" in p
        or "/tests/" in p
        or Path(p).name.startswith("test_")
    )


def _python_is_repro_test(name: str) -> bool:
    return name.startswith("test_bug_") and name.endswith(".py")


@dataclass(frozen=True)
class SourceLanguage:
    """The language facts the spine's prompts and file filters consume.

    ``repro_test_block`` and ``lint_block`` are prompt fragments, rendered by the
    profile because only the profile knows its test layout and its linter. Each takes
    the worktree so it can name a real directory. ``None`` means "use the spine's
    built-in Python wording", which keeps the Python prompt byte-identical.
    """

    #: Display name used in prompts ("Python", "Go").
    name: str
    #: File suffixes that count as source (``(".py",)``).
    extensions: tuple[str, ...]
    #: ``git ls-files`` pathspecs that list candidate source files.
    ls_files_pathspecs: tuple[str, ...]
    #: True iff a repo-relative path is a test file (dropped from discovery focus).
    is_test_path: Callable[[str], bool]
    #: True iff a file NAME is the reproducing-test shape the bug track may add.
    is_repro_test: Callable[[str], bool]
    #: An example repo-relative path for the discovery output schema.
    example_path: str
    #: Extra defect examples for the discovery prompt, in this language's idiom.
    defect_examples: str = ""
    #: Whether discovery should grep Python import lines for dependents.
    python_imports: bool = False
    #: ``worktree -> prompt block`` telling the agent where and how to write the repro test.
    repro_test_block: Callable[[Path], str] | None = field(default=None, compare=False)
    #: ``worktree -> prompt block`` telling the agent how to lint before finishing.
    lint_block: Callable[[Path], str] | None = field(default=None, compare=False)

    def is_source(self, rel: str) -> bool:
        return rel.endswith(self.extensions)


PYTHON = SourceLanguage(
    name="Python",
    extensions=(".py",),
    ls_files_pathspecs=("*.py",),
    is_test_path=_python_is_test_path,
    is_repro_test=_python_is_repro_test,
    example_path="src/kiro_crew/foo/bar.py",
    python_imports=True,
)


def language_of(obj: object) -> SourceLanguage:
    """The ``language`` a profile declares, or :data:`PYTHON` when it declares none."""
    lang = getattr(obj, "language", None)
    return lang if isinstance(lang, SourceLanguage) else PYTHON

"""F10 direct-commit push policy — the spine-owned, non-overridable safety gate.

The app's #1 safety control is the push-disabled invariant (08_safety §1.3 /
ROADMAP F10): the driver refuses to start unless the clone's push remote is
``DISABLED_NO_PUSH``, and output is draft-only — a verified change escapes the
sandbox ONLY through a draft CR a human reviews.

F10 "direct-commit mode" deliberately relaxes that into a narrow, explicitly-consented
shape: when the operator ticks "Direct commit" for a project, the app pushes the
verified commit straight to the ONE feature branch they authorized. Supply-chain security
guidance is explicit that the CR / branch-protection review is the mandated trust gate;
relaxing it is only safe when (a) the human explicitly
consented, (b) a *protected* branch is NEVER a valid target, and (c) every verification
gate still runs before the push. This module owns (b): the hard, non-overridable
protected-branch denylist.

WHY SPINE-SIDE (not just the UI): the denylist must be enforced where a hand-edited
``config.json`` cannot widen it (ROADMAP F10 guard rails). The UI also hides the toggle
for a protected branch, but THIS is the authoritative check the driver consults before
any push — a crafted config that sets ``directCommit: true`` + ``branch:
"origin/mainline"`` is refused here, in the spine.

It also holds the sandbox helpers the app's spawns share: the credential-env strip, the
write-protected directories to mask, and those directories as the gate's test child takes
them beside the whole data home it hides.
"""

from __future__ import annotations

from ..backend import _host

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

# Branches that direct-push must NEVER target, even with the operator's checkbox on.
# These are shared / release / integration branches whose protection is the whole point
# of the CR review gate (the mandated control: "code review process enforced through branch
# protection rules"). Direct-commit is for your OWN feature branch; a shared branch always falls
# back to the CR path. Matched after stripping a leading ``origin/`` and lower-cased.
#
# Two forms: exact names (the well-known shared branches in this org + the universal
# primary names) and glob-ish prefixes for release lines. Keep this list TIGHT and
# conservative — when unsure whether a branch is shared, it is treated as protected.
PROTECTED_BRANCH_NAMES = frozenset(
    {
        "mainline",  # a common primary-branch name in some orgs
        "main",
        "master",  # wokeignore:rule=master  # legacy primary: a real protected branch name
        "trunk",
        "develop",
        "development",
        "prod",
        "production",
        "release",
        "stable",
    }
)

# Release/integration line prefixes. These are conventionally protected integration
# lines, never a personal feature branch.
PROTECTED_BRANCH_PREFIXES = (
    "release/",
    "releases/",
    "hotfix/",
    "prod/",
    "production/",
    "mainline/",
)


# The remote prefixes we strip to recover the bare branch name. The app only ever uses
# ``origin``; ``upstream`` is included so a non-origin remote can't smuggle a protected
# name past the check (``upstream/mainline``). We do NOT strip arbitrary first segments —
# that would mangle a real branch path like ``release/2026.1`` → ``2026.1`` and defeat the
# release-line prefix denylist.
_REMOTE_PREFIXES = ("origin/", "upstream/")

#: Fully-qualified ref prefixes. ``refs/heads/main`` names the same branch as ``main``, so a
#: denylist that only knows the short form is trivially bypassed by spelling it out.
_REF_PREFIXES = ("refs/heads/", "refs/remotes/")


def normalize_branch(branch: str) -> str:
    """Strip a leading well-known remote prefix (``origin/`` / ``upstream/``) and whitespace.

    The configured base ref is stored as ``origin/<name>`` (tasks #19/#20); the push target
    is the bare ``<name>``. We strip ONLY a known remote prefix — never an arbitrary first
    segment — so a real branch path like ``release/2026.1`` keeps its protected ``release/``
    prefix (stripping it would let it slip past :func:`is_protected_branch`).
    """
    b = (branch or "").strip()
    # Strip known ref/remote prefixes REPEATEDLY until stable. A single ordered pass is not
    # enough: ``refs/heads/main`` and ``origin/refs/heads/main`` are the same ref as ``main``
    # and git accepts all three, but each needs a different strip order, so a single pass
    # lets ``origin/refs/heads/main`` through — measured. Reachable because ``branch`` is
    # writable through ``PUT /config`` with no shape check on write.
    #
    # The same evasion class as in the shell denylist: a normalization that runs once can
    # always be re-nested.
    #
    # Bounded loop, not ``while True``: a crafted value like ``origin/origin/origin/...``
    # must not spin. Six passes is far more nesting than any real ref.
    for _ in range(6):
        low = b.lower()
        for pfx in _REF_PREFIXES + _REMOTE_PREFIXES:
            if low.startswith(pfx):
                b = b[len(pfx) :]
                break
        else:
            break
    return b


def is_protected_branch(branch: str) -> bool:
    """True iff ``branch`` is a protected/shared branch that direct-push must refuse.

    Conservative: an empty/blank branch is treated as protected (refuse rather than push
    to an ambiguous target). Matching is case-insensitive on the ``origin/``-stripped
    name, against the exact denylist and the release-line prefixes.
    """
    name = normalize_branch(branch).lower()
    if not name:
        return True  # ambiguous/empty target → refuse (fail closed)
    if name in PROTECTED_BRANCH_NAMES:
        return True
    return any(name.startswith(p) for p in PROTECTED_BRANCH_PREFIXES)


def authorize_direct_push(*, direct_commit: bool, branch: str) -> tuple[bool, str]:
    """The single authorization decision for an F10 direct push.

    Returns ``(allowed, reason)``. A push is authorized ONLY when the operator opted in
    (``direct_commit``) AND the target is a real, non-protected feature branch. ``reason``
    is a human-readable refusal cause when not allowed (surfaced to the ledger/UI), or a
    confirmation string when allowed — never silent.

    This is the ONE place that says "yes" to escaping the sandbox via push; the driver
    must call it and honor the result. It does not itself push (no side effects) — it is
    a pure policy decision so it is trivially testable and auditable.
    """
    if not direct_commit:
        return False, "direct-commit mode is off (default) — falling back to the CR path"
    name = normalize_branch(branch)
    if not name:
        return False, "no authorized branch configured — refusing to direct-push"
    if is_protected_branch(branch):
        return False, (
            f"branch {name!r} is protected/shared — direct-push is refused "
            "(use the CR path; the protected-branch denylist is non-overridable)"
        )
    return True, f"direct-commit authorized for non-protected branch {name!r}"


#: Refusal codes from :func:`scan_content_for_secrets`. A caller renders its own message
#: from these, so no string built inside the scanner is ever logged — which is what makes
#: "the log line carries no scanned content" true by construction rather than by review.
SCAN_OK = "ok"
SCAN_HIT = "hit"
SCAN_NO_SCANNER = "no_scanner"

#: Human-readable text per refusal code, for a caller that needs to log or record one.
#: A pure literal table: no scanned text, no exception message, no finding can enter it.
SCAN_REASON_TEXT = {
    SCAN_OK: "",
    SCAN_HIT: "content scan found credential/exfiltration finding(s)",
    SCAN_NO_SCANNER: "credential scanners unavailable",
}


def describe_scan(code: str) -> str:
    """The log-safe message for a scan refusal code. Unknown code -> a fixed literal."""
    return SCAN_REASON_TEXT.get(code, "content scan refused the push")


def scan_content_for_secrets(text: str) -> tuple[bool, str]:
    """Return ``(clean, note)`` for content that is about to leave the host.

    Every push path in this app funnels through here: the PR-draft push
    (``profiles/github_repo/pr_recipe.py``), the driver's F10 direct push, and the
    operator's one-click commit. One implementation rather than three, because a
    credential scan that only guards *some* of the exits is not a gate — and the exit
    that was missed is the one that publishes.

    The driver already redacts the commit MESSAGE, but nothing scanned the committed
    CONTENT. A pushed commit is as unwipeable as its message, and the diff is
    agent-authored, which CLAUDE.md treats as untrusted.

    DETECT, never rewrite. Redacting a code diff would corrupt the very fix the gate
    proved, so a hit refuses the push and leaves the change in the durable local queue
    for a human. That is why this returns a verdict rather than cleaned text.

    FAIL-CLOSED: if the scanners cannot be imported, the content is treated as unsafe.
    An unscannable push is indistinguishable from an unscanned one.

    The note is built from LITERALS and an integer COUNT only — never from the scanned
    text, the scanner's own findings, or an exception's message. Two reasons, and the
    second is why the count is formatted separately below:

    1. A credential-scanner warning can quote the text it matched, so interpolating a
       finding would write the secret into the very log this exists to keep it out of.
    2. Callers LOG this note (``driver`` at direct-push refusal, ``pr_recipe`` on a
       degraded draft). CodeQL's clear-text-logging query follows dataflow, and any path
       from ``text`` to the returned string makes those log calls look like they publish
       a secret — a "high severity" alert that is really about provenance, not content.
       Keeping the note demonstrably independent of ``text`` is what makes the property
       checkable by a machine instead of arguable in a comment.
    """
    try:
        redact_credentials = _host.require("security", "redact_credentials")
        redact_exfiltration_urls = _host.require("security", "redact_exfiltration_urls")
    except Exception:  # noqa: BLE001 - no scanner, no push
        # The exception message is deliberately dropped rather than interpolated: an
        # ImportError text can carry a filesystem path, and this string gets logged.
        logger.warning("credential scanners unavailable — refusing the push", exc_info=True)
        return False, SCAN_NO_SCANNER
    if not (text or "").strip():
        return True, SCAN_OK
    _, cred_hits = redact_credentials(text)
    _, exfil_hits = redact_exfiltration_urls(text)
    # Only the COUNT crosses out of this function. The findings themselves are discarded
    # here, in the one place that has them, so no caller can log them by accident.
    total = int(len(list(cred_hits)) + len(list(exfil_hits)))
    del cred_hits, exfil_hits
    if total:
        # Only a CODE leaves this function — not a message, and not the count. The count
        # was still a value derived from `text`, which is enough for a taint-tracking
        # query to follow it into a caller's log call and report a leak. A constant code
        # cannot carry anything, so the property holds by construction.
        logger.warning("content scan found %d credential/exfiltration finding(s)", total)
        return False, SCAN_HIT
    return True, SCAN_OK


#: Credential-shaped env names to drop before untrusted code runs. Matched by NAME, never
#: by value. ONE definition shared by the gate and the agent spawn: a duplicated security
#: decision can be fixed in one copy and left inverted in the other, which is how the
#: empty-allowlist inversion survives.
#:
#: Needed because the shared `kiro_crew.sandbox` scrub does not cover every family —
#: measured on the author's host, `GITHUB_TOKEN` survives `scrub_env` (its list has
#: AWS_SECRET/SLACK_*/TELEGRAM_* but not GITHUB_*).
CREDENTIAL_ENV_MARKERS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "APIKEY",
    "API_KEY",
    "CREDENTIAL",
)


def strip_credential_env(env: dict[str, str]) -> dict[str, str]:
    """Drop credential-shaped names from ``env``.

    Applied at BOTH places untrusted code runs — the gate's test execution and the agent
    spawn — because the sandbox's own scrub misses families like ``GITHUB_*``.
    """
    return {
        k: v
        for k, v in env.items()
        if not any(marker in k.upper() for marker in CREDENTIAL_ENV_MARKERS)
    }


def write_protected_targets() -> tuple[str, ...]:
    """Directories to bind-mount empty so agent-authored tests cannot write Kiro Crew's config.

    Derived from ``security.write_protected_home_paths()`` rather than hardcoded, so a path
    added to the platform list is covered automatically instead of drifting. Two details that
    were wrong in the first attempt, both found by measuring rather than reasoning:

    * The PARENT DIRECTORY is masked, not the file. ``sandboxed_spawn_argv``'s
      ``extra_hidden_dirs`` reaches the launcher's ``sensitive_dirs`` loop, which is guarded
      by ``os.path.isdir(target)``, so a FILE path is silently skipped and the mask
      no-ops. (Files are masked through a separate ``sensitive_files`` list the public helper
      does not expose.) Measured: passing the file paths left the child able to append to
      ``~/.kiro/crew/config.json`` and exit 0; passing the parent blocked it.
    * Only EXISTING directories are returned: the launcher mounts over each target, and a
      mount over a missing path is a needless failure on a fresh install.

    Masking the whole ``~/.kiro/crew`` directory is safe for both callers: the sandboxed
    child is the TARGET REPOSITORY's pytest or the candidate admission checker, and neither
    has a legitimate reason to read Kiro Crew's own configuration. It is a superset of the 18
    per-file entries ``strict`` already hides there, and measured not to disturb the
    interpreter. The admission checker takes this list as it is; the gate's test child
    hides the whole data home through the SDK and takes it through
    :func:`write_protected_targets_beside`.

    Each harness's own permission files (``native_allow_stores``) are left out: they are on
    the write tier only to refuse the agent's file-edit tools, and masking their parents
    would hide whole harness config directories (``~/.claude``, ``~/.codex`` ...) from the
    child, reads included. The kiro-cli permission-rule leaves are left out for the same
    reason: masking their parents would hide all of ``~/.kiro``.

    Fail-soft: if the helper is unavailable the sandbox is still applied without the extra
    masking, which beats refusing to run any test at all.
    """
    try:
        home_leaves = _host.require("agent_sdk.native_allow_stores", "home_leaves")
        write_protected_home_paths = _host.require("security", "write_protected_home_paths")
        # A gateway without this list puts no kiro-cli permission-rule leaf on its write
        # tier, so there is nothing of its own to leave out: the stand-in is falsy.
        rule_leaves = _host.fallback("security.paths_lists", "_KIRO_PERMISSION_RULE_LEAVES")

        home = Path.home()
        write_only_leaves = set(home_leaves()) | set(rule_leaves or ())
        parents = {
            (home / rel).parent
            for rel in write_protected_home_paths()
            if rel not in write_only_leaves
        }
        return tuple(sorted(str(p) for p in parents if p.is_dir()))
    except Exception:  # noqa: BLE001 (masking is defense-in-depth, not the only control)
        logger.debug("could not resolve write-protected paths to mask", exc_info=True)
        return ()


#: Where Kiro Crew keeps a data home under ``$HOME`` by default, the two spellings the
#: sandbox hides with ``hide_data_home`` (``kiro_crew.security.crew_home_prefixes()``;
#: ``tests/test_gate_data_home_mask.py`` holds them equal).
CREW_HOME_PREFIXES: tuple[str, ...] = (".kiro/crew", ".kirocrew")


def _spellings(path: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(os.path.normcase(p) for p in (os.path.abspath(path), os.path.realpath(path)))
    )


def _within(child: str, parent: str) -> bool:
    """Whether *child* is *parent* or lies inside it; both absolute and normcased."""
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:  # another drive
        return False


def _relation(path: str, homes: tuple[str, ...]) -> str:
    """``"in"`` a data home (or one itself), ``"holds"`` one, or ``"apart"`` from them all."""
    mine = _spellings(path)
    if any(_within(m, h) for m in mine for h in homes):
        return "in"
    if any(_within(h, m) for m in mine for h in homes):
        return "holds"
    return "apart"


def _beside_the_homes(path: str, homes: tuple[str, ...]) -> list[str]:
    """*path*, or the folders in it that hold no data home, or nothing (see the caller)."""
    relation = _relation(path, homes)
    if relation != "holds":
        return [path] if relation == "apart" else []
    beside: list[str] = []
    try:
        entries = sorted(os.scandir(path), key=lambda entry: entry.name)
    except OSError:
        return []
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                beside.extend(_beside_the_homes(entry.path, homes))
            elif entry.is_dir() and _relation(entry.path, homes) == "apart":
                # A link to a folder is hidden by its name, and never followed: what it
                # reaches is hidden only when it holds no data home.
                beside.append(entry.path)
        except OSError:
            continue
    return beside


def write_protected_targets_beside(data_home: str | os.PathLike[str] | None) -> tuple[str, ...]:
    """:func:`write_protected_targets` for a child that also hides the whole data home.

    ``hide_data_home`` hides every data home (the live one, *data_home*, and both default
    spellings under ``$HOME``) and keeps its four governance ceilings readable, and the SDK
    refuses an extra mask that is, holds or sits in one of those ceilings, because hiding a
    ceiling would remove it. So a target in a data home is left to that mask, and a target
    that holds one is replaced by each folder in it that holds none. That case is real:
    ``~/.kiro`` is the parent of ``~/.kiro/agents`` and ``~/.kiro/hooks``, and of the default
    data home. Every other folder in it stays hidden, the kiro-cli sessions, identities
    and steering among them; only files directly in it, and a folder made there after the
    child starts, are not.
    """
    home = Path.home()
    named = [str(home / prefix) for prefix in CREW_HOME_PREFIXES]
    if data_home:
        named.append(os.fspath(data_home))
    homes = tuple(dict.fromkeys(s for path in named for s in _spellings(path)))
    beside: list[str] = []
    for target in write_protected_targets():
        beside.extend(_beside_the_homes(target, homes))
    return tuple(dict.fromkeys(beside))

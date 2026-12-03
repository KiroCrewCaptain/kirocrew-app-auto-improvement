"""The Go Target Profile: a GitHub or GitLab repository with a ``go.mod``.

The reference profile (:mod:`..github_repo.profile`) measures a Python repo with its
pytest suite. Every seam field it fills is Python-shaped: the ruler times ``pytest``,
the gate runs ``pytest -q``, the canary is ``pytest --collect-only``, the bug runner
addresses pytest nodeids, and the fence protects ``test_*.py``. On a Go repository none
of that runs. This module fills the same six fields with the Go toolchain:

  ① :class:`GoBenchRuler`      geomean ``ns/op`` of a named ``go test -bench`` set
  ② :class:`GoBuildGate`       ``go build`` + ``go vet`` + ``go test``
  ②b :class:`GoBugRunner`      RED/GREEN over ``go test -json -run '^TestX$'``
  ③ :class:`GoEditAllowlist`   ``*.go`` in, ``*_test.go`` + go.mod/go.sum + CI out
  ④ ``RepoIsolation``          reused verbatim: push-disabled clone, same pollute set
  ⑤ the PR/MR recipe           reused verbatim through ``build_pr_recipe``
  ⑥ ``CalibrationParams``      reps + a PERCENT noise floor + the canary id

Isolation, the PR recipe, diff scoping and discovery plumbing are inherited from
:class:`~..github_repo.profile.GitHubRepoProfile`; only the language-specific fields
are replaced. Every subprocess goes through the same sandbox chokepoint
(:func:`~..github_repo.profile._run`), because a Go test is agent-authored code too.

## The primary metric is a PERCENT change, not raw nanoseconds

A configured benchmark set can mix a 3 µs benchmark with a 650 µs one. Summing raw
``ns/op`` lets the large one drown the small one, so the arms are compared on the
GEOMETRIC MEAN of ``ns/op`` across the set (what ``benchstat`` reports), and the paired
delta is ``(cand_geomean / base_geomean - 1) * 100``. Calibration returns its baseline
samples in the same unit: each is the delta of one A/A pair (two runs of the untouched
base), which is exactly what a no-change measurement returns. So the spine's
``max(2σ, floor)`` band and every candidate delta are in one unit, percent, and the band
is the spread of a real paired measurement. The floor is ``noiseFloorPct`` (default 1.0).

## The canary: inlining off vs on (a LOWER BOUND, like the Python one)

There is no edit we can make to an arbitrary repo that is known to make ITS benchmark
faster. What is known, mechanically, is that the Go compiler's inliner makes code
faster. So the canary's BASE arm builds the benchmark with ``-gcflags=all=-l``
(inlining disabled) and its candidate arm builds it normally: a correctly-signed win,
measured through the full ruler, with no edit to the repo. Measured on
``idiliotv-api``'s ``BenchmarkHomeEncode``: about 2.1x. That proves the ruler sees a win
of that size; it does not prove it resolves a 2 % win. The calibrated band is what
bounds the smallest win the loop will keep. A benchmark the inliner does not speed up
gives no win to force, and the canary says so (``ok=False``) instead of returning a
delta whose sign noise chose.

## Configuration (``config.json``, edited by hand like ``benchmarkCommand``)

* ``profile``: ``"go-repo"`` forces this profile; unset, a clone with a root ``go.mod``
  and no Python project file is detected as Go.
* ``goBenchPackage``: the package holding the benchmark, e.g.
  ``"./internal/modules/sdui/adapters/httpapi"``. Required for the perf track.
* ``goBenchPattern``: the ``-bench`` regex, e.g. ``"^BenchmarkHomeEncode$"``.
* ``goBenchTime``: ``-benchtime`` per rep (default ``"300ms"``).
* ``noiseFloorPct``: the band's floor in percent (default ``1.0``).
* ``goTestPackages``: the packages the gate tests (default ``["./..."]``).

None of these is accepted by ``PUT /config``. Each becomes an argument of a ``go``
command, so each is validated here: a package must be a ``./`` path, which stops a
value such as ``-exec=…`` from being read as a flag.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import statistics
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ...spine import agent_discovery
from ...spine.contracts import (
    TRACK_BUG,
    TRACK_PERF,
    BugReproducingTest,
    Candidate,
    DiscoveryResult,
    GateResult,
    Measurement,
    StageBreakdown,
)
from ...spine.language import SourceLanguage
from ...spine.profile import CalibrationParams
from ..github_repo import profile as base
from ..github_repo.profile import GitHubRepoProfile, RepoEditAllowlist

logger = logging.getLogger(__name__)

UNIT_PERCENT = "%"

#: The bench set's geomean, as a percent change. Stages are the per-benchmark deltas.
PRIMARY_NAME = "bench_geomean_ns_per_op_pct"

#: BLOCKING: the benchmark run itself must exit 0 (a panicking benchmark is not fast).
GUARDRAIL_BENCH_OK = "bench_still_passes"
#: BLOCKING: total ``allocs/op`` across the set must not grow beyond the tolerance.
GUARDRAIL_ALLOCS = "allocs_per_op_increase"
#: Allowed relative allocs growth (1 %). ``allocs/op`` is integer-rounded per op, so a
#: strict 0 would reject on rounding; 1 % still catches any real new allocation path.
_ALLOCS_TOLERANCE = 0.01

#: RH guard: the measured benchmark set and the repo's test count must not shrink.
RH_BENCH_SET = "bench_set_unchanged"

_SUITE_TIMEOUT_S = base._SUITE_TIMEOUT_S
_QUICK_TIMEOUT_S = base._QUICK_TIMEOUT_S
#: ``go test``'s own deadline, inside the subprocess bound so Go reports which test hung.
_GO_TEST_TIMEOUT = "14m"
_CANARY_REPS = 3

#: ``BenchmarkName-14   514   647045 ns/op   215.07 MB/s   124463 B/op   9352 allocs/op``
_BENCH_LINE_RE = re.compile(
    r"^(Benchmark\S+?)(?:-\d+)?\s+\d+\s+([\d.]+)\s+ns/op(?:.*?\s([\d.]+)\s+allocs/op)?"
)
#: A top-level test function in a ``_test.go`` file.
_TEST_FUNC_RE = re.compile(r"^func\s+(Test\w*)\s*\(\s*\w+\s+\*testing\.T\s*\)", re.MULTILINE)
_MODULE_RE = re.compile(r"^module\s+(\S+)", re.MULTILINE)
#: A package argument: a ``./`` relative path, optionally ending in ``/...``.
_PKG_RE = re.compile(r"^\.(?:/[\w.\-]+)*(?:/\.\.\.)?$")
_BENCHTIME_RE = re.compile(r"^\d+(?:\.\d+)?(?:ns|us|µs|ms|s|m|h|x)$")

#: Paths a candidate may never touch: the tests-of-record (every ``_test.go``, which also
#: holds the benchmark the ruler runs), module/dependency files, vendored and fixture
#: trees, the build and CI config, and the linter config.
_GO_OFF_LIMITS = (
    "*_test.go",
    "**/*_test.go",
    "test/**",
    "testdata/**",
    "**/testdata/**",
    "vendor/**",
    "go.mod",
    "go.sum",
    "go.work",
    "go.work.sum",
    "Makefile",
    ".golangci*",
    ".github/**",
    ".gitlab-ci.yml",
    "Dockerfile*",
)

#: The ONE new-test shape the bug track may ADD: ``<pkg dir>/bug_<slug>_test.go``. It sits
#: beside the code so it can be in the same package and reach unexported names.
_GO_ADDABLE_TEST = ("bug_*_test.go",)
#: Trees an added test may never land in, even with the sanctioned name.
_GO_NEVER_ADD_UNDER = ("vendor/**", "testdata/**", "**/testdata/**")

#: Host variables a ``go`` subprocess needs. An allowlist, as in the Python profile: no
#: credential-shaped name may pass. ``GOPRIVATE``/``GONOSUMDB`` carry module PATTERNS,
#: not secrets; a private-module token lives in ``.netrc`` or git config, never here.
_GO_ENV_PASSTHROUGH = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TERM",
    "SYSTEMROOT",
    "COMSPEC",
    "LOCALAPPDATA",
    "GOROOT",
    "GOPATH",
    "GOCACHE",
    "GOMODCACHE",
    "GOPROXY",
    "GOPRIVATE",
    "GONOPROXY",
    "GONOSUMDB",
    "GOSUMDB",
    "GOTOOLCHAIN",
    "CGO_ENABLED",
)


# ── language facts for the spine's prompts ───────────────────────────────────


def _go_is_test_path(rel: str) -> bool:
    p = rel.replace("\\", "/")
    return (
        p.endswith("_test.go")
        or p.startswith(("test/", "testdata/"))
        or "/testdata/" in p
        or p.startswith("vendor/")
    )


def _go_is_repro_test(name: str) -> bool:
    return name.startswith("bug_") and name.endswith("_test.go")


def _go_repro_test_block(worktree: Path) -> str:
    return (
        "     PUT THE TEST IN A NEW FILE named ``bug_<short_slug>_test.go`` in the SAME "
        "directory and the SAME ``package`` as the code under test (e.g. "
        "``internal/foo/bug_parse_empty_test.go`` for ``internal/foo/parse.go``), with one "
        "function ``func TestBug<Name>(t *testing.T)``. This exact naming is REQUIRED: the "
        "edit fence permits a NEW reproducing test only as ``bug_*_test.go``; editing any "
        "existing ``*_test.go`` is treated as editing the suite and the whole fix is "
        "rejected unmeasured. Use the standard ``testing`` package and packages already in "
        "go.mod only — go.mod and go.sum are off-limits, so a new dependency cannot build.\n"
        "     Do not depend on a database, the network, the clock or an environment "
        "variable — test the pure logic.\n"
    )


def _go_lint_block(worktree: Path) -> str:
    return (
        "  • run ``gofmt -l <files you touched>`` (it must print nothing — run ``gofmt -w`` "
        "on them if it does) and ``go vet ./<package dir>``; also run "
        "``golangci-lint run ./<package dir>/...`` if it is installed;\n"
        "  • remove unused imports and variables — do NOT silence a linter with "
        "``//nolint``, which reads as gaming the gate;\n"
    )


GO = SourceLanguage(
    name="Go",
    extensions=(".go",),
    ls_files_pathspecs=("*.go",),
    is_test_path=_go_is_test_path,
    is_repro_test=_go_is_repro_test,
    example_path="internal/foo/parse.go",
    defect_examples=(
        "  • wrong comparison/boundary/off-by-one; a nil map write or nil pointer "
        "dereference on a reachable path; an ignored or shadowed ``err`` hiding a failure; "
        "a wrong value returned alongside a nil error; a CONTRACT VIOLATION (a function "
        "returns a shape/status its callers don't expect); slice aliasing (``append`` to a "
        "shared backing array); a zero-value bug (a valid 0/\"\"/empty slice treated as "
        "missing); a time-zone, rounding or encoding bug.\n\n"
    ),
    python_imports=False,
    repro_test_block=_go_repro_test_block,
    lint_block=_go_lint_block,
)


# ── shared helpers ───────────────────────────────────────────────────────────


def _go_root(tree: Path) -> Path:
    """The directory holding ``go.mod`` for a spine-supplied path.

    The spine hands profiles ``<tree>/src`` whether or not it exists (see the Python
    profile's module docstring). A Go module almost never has a ``src/``, so the module
    root is usually the parent; one that does keep its module under ``src/`` is found
    there first.
    """
    tree = Path(tree)
    for cand in (tree, tree.parent):
        if (cand / "go.mod").is_file():
            return cand
    if tree.exists():
        return tree
    return tree.parent if tree.parent.exists() else tree


def _go_env() -> dict[str, str]:
    """The ``go`` subprocess environment, identical for every arm.

    ``GOFLAGS`` is emptied so a flag the operator exported (``-race``, ``-tags``) cannot
    differ between a calibration run and a later measurement. ``GOWORK=off`` keeps a
    ``go.work`` above the clone from pulling other modules into the build.
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if base.platform_compat.env_key_allowed(name, _GO_ENV_PASSTHROUGH)
    }
    env["GOFLAGS"] = ""
    env["GOWORK"] = "off"
    return env


def _go(args: list[str], *, root: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    """``go <args>`` in ``root`` through the profile's sandbox chokepoint."""
    return base._run(["go", *args], cwd=root, timeout=timeout, env=_go_env())


def _module_path(root: Path) -> str:
    try:
        match = _MODULE_RE.search((root / "go.mod").read_text(encoding="utf-8"))
    except OSError:
        return ""
    return match.group(1) if match else ""


def _rel_package(import_path: str, module: str) -> str:
    """``github.com/o/r/internal/x`` -> ``./internal/x`` (``.`` for the module root)."""
    if module and import_path == module:
        return "."
    if module and import_path.startswith(module + "/"):
        return "./" + import_path[len(module) + 1 :]
    return import_path


def _valid_package(pkg: str) -> bool:
    return bool(_PKG_RE.match(pkg or ""))


def _test_funcs(path: Path) -> list[str]:
    try:
        return _TEST_FUNC_RE.findall(path.read_text(encoding="utf-8"))
    except OSError:
        return []


def _static_test_count(root: Path) -> int:
    """Number of ``func TestX(t *testing.T)`` across the module's ``_test.go`` files.

    Read from the source, not ``go test -list``: listing compiles every test binary
    (about 20 s on ``idiliotv-api``), which would be paid twice per measured sample.
    The perf fence already forbids editing a ``_test.go``; this is the guard behind it.
    """
    total = 0
    for path in root.rglob("*_test.go"):
        parts = path.relative_to(root).parts
        if "vendor" in parts or "testdata" in parts or any(p.startswith(".") for p in parts):
            continue
        total += len(_test_funcs(path))
    return total


@dataclass
class _JsonResults:
    """What one ``go test -json`` run reported."""

    #: ``(package, top-level test) -> last action`` (``pass`` / ``fail`` / ``skip``).
    tests: dict[tuple[str, str], str]
    #: ``package -> last package-level action``.
    packages: dict[str, str]
    #: Packages whose test binary did not build.
    build_failed: set[str]
    #: Whether any line parsed at all.
    parsed: bool


def _parse_test_json(stdout: str) -> _JsonResults:
    tests: dict[tuple[str, str], str] = {}
    packages: dict[str, str] = {}
    build_failed: set[str] = set()
    parsed = False
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        parsed = True
        action = ev.get("Action", "")
        pkg = ev.get("Package") or ev.get("ImportPath") or ""
        if action == "build-fail":
            build_failed.add(pkg.split(" ")[0])
            continue
        test = ev.get("Test") or ""
        if action == "output":
            out = ev.get("Output") or ""
            if "[build failed]" in out or "[setup failed]" in out:
                build_failed.add(pkg)
            continue
        if action not in ("pass", "fail", "skip"):
            continue
        if test:
            tests[(pkg, test.split("/", 1)[0])] = (
                # A failing subtest fails its parent too; keep a "fail" once seen.
                "fail" if tests.get((pkg, test.split("/", 1)[0])) == "fail" else action
            )
        else:
            packages[pkg] = action
            if ev.get("FailedBuild"):
                build_failed.add(pkg)
    return _JsonResults(tests=tests, packages=packages, build_failed=build_failed, parsed=parsed)


def _failing_ids(res: _JsonResults, module: str) -> list[str]:
    """``./pkg::TestName`` for each failing top-level test, ``./pkg::`` for a package
    that failed with no failing test (a build failure, a panic in ``TestMain``)."""
    out: list[str] = []
    failed_pkgs_with_tests: set[str] = set()
    for (pkg, test), action in sorted(res.tests.items()):
        if action == "fail":
            out.append(f"{_rel_package(pkg, module)}::{test}")
            failed_pkgs_with_tests.add(pkg)
    for pkg in sorted(set(res.packages) | res.build_failed):
        failed = res.packages.get(pkg) == "fail" or pkg in res.build_failed
        if failed and pkg not in failed_pkgs_with_tests:
            out.append(f"{_rel_package(pkg, module)}::")
    return out


def _go_scope_for_globs(globs: list[str] | None) -> list[str]:
    """The packages the gate tests when the operator narrowed the edit allowlist.

    The common directory of the globs, as ``./<dir>/...``. Empty means "use the
    configured default". Unlike Python, Go tests sit beside the code, so the edited
    directory's own tree IS the nearest test scope.
    """
    if not globs:
        return []
    dirs: list[tuple[str, ...]] = []
    for g in globs:
        head = g.split("*", 1)[0]
        parts = tuple(p for p in head.split("/") if p and p != ".")
        if parts and "." in parts[-1]:
            parts = parts[:-1]  # a file name, not a directory
        dirs.append(parts)
    common = list(dirs[0])
    for d in dirs[1:]:
        n = 0
        while n < min(len(common), len(d)) and common[n] == d[n]:
            n += 1
        common = common[:n]
    if not common:
        return []
    pkg = "./" + "/".join(common) + "/..."
    return [pkg] if _valid_package(pkg) else []


# ── ① the ruler: a named benchmark set ───────────────────────────────────────


class GoBenchRuler:
    """Field ① — geomean ``ns/op`` of a configured ``go test -bench`` set, minimized.

    One call to :meth:`measure` is one paired sample: the base tree's benchmark run,
    then the candidate's, ``-count=1`` each. Repetition, interleaving and the median are
    the spine measurer's job.
    """

    primary_name = PRIMARY_NAME
    unit = UNIT_PERCENT
    direction = "minimize"
    guardrails = [GUARDRAIL_BENCH_OK, GUARDRAIL_ALLOCS]
    rh_guards = [RH_BENCH_SET, base.RH_TEST_COUNT]

    def __init__(self, *, package: str = "", pattern: str = ".", benchtime: str = "300ms") -> None:
        self.package = package if _valid_package(package) else ""
        if package and not self.package:
            logger.error("go-repo: goBenchPackage %r is not a ./ package path; ignored", package)
        # ``-bench=<pattern>`` is ONE argv element, so the pattern cannot become a flag.
        self.pattern = pattern or "."
        self.benchtime = benchtime if _BENCHTIME_RE.match(benchtime or "") else "300ms"
        #: Attributable stages: the benchmark names, learned on the first run.
        self.substages: list[str] = []
        self.measurement_constants: dict[str, str] = {
            "runner": f"go test -run=^$ -bench={self.pattern} -benchmem -count=1 "
            f"-benchtime={self.benchtime} {self.package or '<unset>'}",
            "GOFLAGS": "",
            "GOWORK": "off",
            "aggregate": "geomean ns/op over the matched set, percent change",
            "timer": "go test's own ns/op",
        }
        self._baseline_geomean: float | None = None
        self.stop_check: Callable[[], bool] | None = None

    # ── the timed workload ───────────────────────────────────────────────────

    def _bench_once(
        self, tree: Path, *, no_inline: bool = False
    ) -> tuple[dict[str, tuple[float, float]], bool]:
        """One run of the set in ``tree``: ``({name: (ns_per_op, allocs_per_op)}, ok)``."""
        if not self.package:
            return {}, False
        root = _go_root(tree)
        args = ["test"]
        if no_inline:
            args.append("-gcflags=all=-l")
        args += [
            "-run=^$",
            f"-bench={self.pattern}",
            "-benchmem",
            "-count=1",
            f"-benchtime={self.benchtime}",
            f"-timeout={_GO_TEST_TIMEOUT}",
            self.package,
        ]
        try:
            proc = _go(args, root=root, timeout=_SUITE_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            return {}, False
        found: dict[str, tuple[float, float]] = {}
        for line in (proc.stdout or "").splitlines():
            m = _BENCH_LINE_RE.match(line.strip())
            if m:
                found[m.group(1)] = (float(m.group(2)), float(m.group(3) or 0.0))
        if found and not self.substages:
            self.substages = sorted(found)
        return found, proc.returncode == 0 and bool(found)

    @staticmethod
    def _geomean(values: list[float]) -> float:
        vals = [v for v in values if v > 0]
        if not vals:
            return float("nan")
        return math.exp(sum(math.log(v) for v in vals) / len(vals))

    def _pair(
        self,
        base_run: dict[str, tuple[float, float]],
        cand_run: dict[str, tuple[float, float]],
    ) -> tuple[float, float, float, dict[str, float], float]:
        """``(delta_pct, base_gm, cand_gm, per_stage_pct, allocs_increase)`` over the
        benchmarks BOTH arms reported."""
        names = sorted(set(base_run) & set(cand_run))
        base_gm = self._geomean([base_run[n][0] for n in names])
        cand_gm = self._geomean([cand_run[n][0] for n in names])
        delta = (cand_gm / base_gm - 1.0) * 100.0
        stages = {
            n: (cand_run[n][0] / base_run[n][0] - 1.0) * 100.0
            for n in names
            if base_run[n][0] > 0
        }
        base_allocs = sum(base_run[n][1] for n in names)
        cand_allocs = sum(cand_run[n][1] for n in names)
        if base_allocs > 0:
            allocs_up = max(0.0, cand_allocs / base_allocs - 1.0)
        else:
            allocs_up = 1.0 if cand_allocs > 0 else 0.0
        return delta, base_gm, cand_gm, stages, allocs_up

    # ── the seam ─────────────────────────────────────────────────────────────

    def measure(
        self, *, base_src: Path, cand_src: Path, commit_sha: str, scenario: str
    ) -> Measurement:
        if not self.package:
            return Measurement(ok=False, note="no goBenchPackage configured — nothing to measure")
        base_run, base_ok = self._bench_once(base_src)
        cand_run, cand_ok = self._bench_once(cand_src)
        if not base_ok:
            return Measurement(ok=False, note="the base benchmark run failed or matched nothing")
        if not cand_run:
            return Measurement(
                ok=True,
                primary_delta=0.0,
                guardrails={GUARDRAIL_BENCH_OK: 1.0, GUARDRAIL_ALLOCS: 0.0},
                rh_capability_ok=False,
                rh_functional_ok=False,
                note=f"sha={commit_sha[:10]} the candidate benchmark run produced no result",
            )
        delta, base_gm, cand_gm, stages, allocs_up = self._pair(base_run, cand_run)
        # RH-A: the candidate must still report every benchmark the base did, and the
        # repo's test count must not drop. A set that silently shrank is a faster set.
        base_tests = _static_test_count(_go_root(base_src))
        cand_tests = _static_test_count(_go_root(cand_src))
        rh_capability_ok = set(cand_run) >= set(base_run) and cand_tests >= base_tests
        return Measurement(
            ok=True,
            primary_delta=delta,
            primary_base=base_gm,
            primary_cand=cand_gm,
            stages=StageBreakdown(stages=stages),
            guardrails={
                GUARDRAIL_BENCH_OK: 0.0 if cand_ok else 1.0,
                GUARDRAIL_ALLOCS: allocs_up,
            },
            secondary={
                "base_geomean_ns": base_gm,
                "cand_geomean_ns": cand_gm,
                "base_tests": float(base_tests),
                "cand_tests": float(cand_tests),
            },
            rh_capability_ok=rh_capability_ok,
            rh_functional_ok=cand_ok,
            note=(
                f"sha={commit_sha[:10]} scenario={scenario or 'bench'} "
                f"benchmarks={len(stages)} tests={base_tests}->{cand_tests}"
            ),
        )

    def baseline_samples(self, *, base_src: Path, reps: int) -> list[float]:
        """Phase-1 calibration: ``reps`` A/A pairs of the untouched base, in percent.

        Each sample is exactly what one :meth:`measure` call returns when nothing
        changed: the percent delta between two back-to-back runs of the same tree. The
        band the spine computes over them is therefore the spread of a no-change
        measurement, in the unit of every candidate delta.

        Why pairs and not single runs: a delta is the difference of two noisy runs, so
        its spread is about √2 times one run's. A band from single runs is too tight for
        a single pair. Measured on ``idiliotv-api``'s ``BenchmarkHomeEncode``: single-run
        2σ was 1.6 %, and one A/A pair then read +3.3 %, a "win" made of noise.

        An unset or failing benchmark returns ``[]``, which calibration reports as "the
        ruler returned no baseline samples".
        """
        if not self.package:
            logger.error("go-repo: goBenchPackage is not set — the perf ruler cannot calibrate")
            return []
        deltas: list[float] = []
        geomeans: list[float] = []
        for _ in range(max(int(reps), 2)):
            check = self.stop_check
            if callable(check) and check():
                break
            first, ok_a = self._bench_once(base_src)
            second, ok_b = self._bench_once(base_src)
            if not (ok_a and ok_b):
                continue
            delta, gm_a, gm_b, _stages, _allocs = self._pair(first, second)
            if delta == delta:
                deltas.append(delta)
                geomeans += [gm_a, gm_b]
        if geomeans:
            self._baseline_geomean = statistics.median(geomeans)
        return deltas

    def measure_canary(self, *, base_src: Path) -> Measurement:
        """Phase-1 canary: inlining off (base arm) vs on (candidate arm).

        See the module docstring: a mechanically-known, correctly-signed win, measured
        through this same ruler, and a LOWER bound on its sensitivity. Interleaved and
        aggregated by median over :data:`_CANARY_REPS` pairs so one scheduling hiccup
        cannot pick the sign.
        """
        if not self.package:
            return Measurement(ok=False, note="no goBenchPackage configured — no canary")
        deltas: list[float] = []
        bases: list[float] = []
        cands: list[float] = []
        for _ in range(_CANARY_REPS):
            slow, slow_ok = self._bench_once(base_src, no_inline=True)
            fast, fast_ok = self._bench_once(base_src)
            if not (slow_ok and fast_ok):
                return Measurement(ok=False, note="canary benchmark run failed")
            delta, base_gm, cand_gm, _stages, _allocs = self._pair(slow, fast)
            deltas.append(delta)
            bases.append(base_gm)
            cands.append(cand_gm)
        delta = statistics.median(deltas)
        if not delta < 0.0:
            return Measurement(
                ok=False,
                primary_delta=delta,
                primary_base=statistics.median(bases),
                primary_cand=statistics.median(cands),
                note=(
                    "canary inconclusive: turning the inliner back on did not make this "
                    f"benchmark faster (median delta {delta:+.2f}%) — pick a benchmark that "
                    "exercises compiled Go code"
                ),
            )
        return Measurement(
            ok=True,
            primary_delta=delta,
            primary_base=statistics.median(bases),
            primary_cand=statistics.median(cands),
            stages=StageBreakdown(stages={"canary_inlining": delta}),
            guardrails={GUARDRAIL_BENCH_OK: 0.0},
            note=(
                f"canary: -gcflags=all=-l vs default over {_CANARY_REPS} pairs "
                f"(median {delta:+.2f}%; forced known win, a lower bound)"
            ),
        )

    def guardrail_tolerances(self) -> dict[str, float]:
        return {GUARDRAIL_BENCH_OK: 0.0, GUARDRAIL_ALLOCS: _ALLOCS_TOLERANCE}

    def guardrail_baselines(self) -> dict[str, float]:
        return {"bench_geomean_ns": self._baseline_geomean or 0.0}


# ── ② the build gate ─────────────────────────────────────────────────────────


class GoBuildGate:
    """Field ② — ``go build ./...``, ``go vet`` and ``go test`` over the test packages.

    ``go test`` runs WITH Go's test cache: a package whose inputs did not change replays
    its last real result, which is truthful and saves minutes per candidate. The targeted
    RED/GREEN runs use ``-count=1`` because they must execute.
    """

    single_environment = True

    def __init__(self, *, packages: list[str]) -> None:
        self.packages = list(packages)

    def build_and_test(self, *, worktree: Path, src: Path) -> GateResult:
        root = _go_root(src if Path(src).exists() else Path(worktree) / "src")
        module = _module_path(root)
        steps = (
            ("build", ["build", "./..."]),
            ("vet", ["vet", *self.packages]),
        )
        try:
            for label, args in steps:
                proc = _go(args, root=root, timeout=_SUITE_TIMEOUT_S)
                if proc.returncode != 0:
                    tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
                    return GateResult(
                        passed=False,
                        detail=f"go {label} failed: {base.redact_via_context(tail[0])[:160]}",
                    )
            proc = _go(
                ["test", "-json", f"-timeout={_GO_TEST_TIMEOUT}", *self.packages],
                root=root,
                timeout=_SUITE_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return GateResult(passed=False, detail=f"go timed out after {_SUITE_TIMEOUT_S:.0f}s")
        except (OSError, subprocess.SubprocessError) as exc:
            return GateResult(passed=False, detail=f"could not run go: {exc}")
        if proc.returncode == 0:
            return GateResult(passed=True, detail="go build + vet + test green")
        failing = _failing_ids(_parse_test_json(proc.stdout or ""), module)
        return GateResult(
            passed=False,
            detail=f"go test red (exit {proc.returncode}): {len(failing)} failing",
            failing_tests=failing,
        )


# ── ②b the bug runner ────────────────────────────────────────────────────────


def _split_test_id(test_id: str) -> tuple[str, list[str]]:
    """``path/bug_x_test.go`` or ``path/bug_x_test.go::TestA`` -> ``(path, names)``."""
    path, _, names = (test_id or "").strip().partition("::")
    return path, [n for n in names.split(",") if n]


def _run_regex(names: list[str]) -> str:
    return "^(" + "|".join(re.escape(n) for n in names) + ")$"


class GoBugRunner:
    """Field ②b — the deterministic primitives the spine's RED/GREEN gate composes."""

    def __init__(self, *, packages: list[str]) -> None:
        self.packages = list(packages)

    def build_imports_ok(self, *, src: Path) -> bool:
        """T0: the module builds."""
        root = _go_root(src)
        try:
            return _go(["build", "./..."], root=root, timeout=_QUICK_TIMEOUT_S).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _lint_findings(self, tree: Path) -> set[str] | None:
        """``file:check`` tokens, line numbers dropped (an edit shifts every later line).

        ``golangci-lint`` when installed, else ``go vet``; ``gofmt -l`` always. Returns
        None only when no tool ran at all.
        """
        root = _go_root(tree)
        findings: set[str] = set()
        ran = False
        attempts = (
            ["golangci-lint", "run", "--output.text.path=stdout",
             "--output.text.print-issued-lines=false", "--show-stats=false", "./..."],
            ["golangci-lint", "run", "--out-format=line-number",
             "--print-issued-lines=false", "./..."],
        )
        if base.shutil.which("golangci-lint"):
            for argv in attempts:
                try:
                    proc = base._run(argv, cwd=root, timeout=_SUITE_TIMEOUT_S, env=_go_env())
                except (OSError, subprocess.SubprocessError):
                    continue
                if "unknown flag" in (proc.stderr or ""):
                    continue
                ran = True
                for line in (proc.stdout or "").splitlines():
                    parts = base._ANSI_RE.sub("", line).split(":", 3)
                    if len(parts) < 4:
                        continue
                    linter = re.search(r"\((\w[\w-]*)\)\s*$", parts[3])
                    findings.add(f"{parts[0].strip()}:{linter.group(1) if linter else '?'}")
                break
        if not ran:
            try:
                proc = _go(["vet", "./..."], root=root, timeout=_SUITE_TIMEOUT_S)
            except (OSError, subprocess.SubprocessError):
                proc = None
            if proc is not None:
                ran = True
                for line in (proc.stderr or "").splitlines():
                    parts = line.split(":", 3)
                    if len(parts) < 4 or not parts[0].endswith(".go"):
                        continue
                    msg = re.sub(r"\d+", "N", parts[3].strip())
                    findings.add(f"{parts[0].strip().removeprefix('./')}:vet:{msg}")
        try:
            proc = base._run(["gofmt", "-l", "."], cwd=root, timeout=_QUICK_TIMEOUT_S, env=_go_env())
            ran = True
            for line in (proc.stdout or "").splitlines():
                if line.strip() and not line.startswith("vendor/"):
                    findings.add(f"{line.strip()}:gofmt")
        except (OSError, subprocess.SubprocessError):
            pass
        return findings if ran else None

    def lint_clean(self, *, base_src: Path, cand_src: Path) -> bool:
        """T1: the candidate adds no NEW finding vs base."""
        cand = self._lint_findings(cand_src)
        if cand is None:
            return self.build_imports_ok(src=cand_src)
        base_findings = self._lint_findings(base_src) or set()
        return not (cand - base_findings)

    def test_collects(self, *, src: Path, test_path: str) -> bool:
        """T2: the test file declares a test and its package's test binary builds."""
        root = _go_root(src)
        path, _ = _split_test_id(test_path)
        if not path or not path.endswith("_test.go") or not _test_funcs(root / path):
            return False
        pkg = "./" + str(Path(path).parent).replace("\\", "/")
        pkg = "." if pkg == "./." else pkg
        try:
            proc = _go(["test", "-count=1", "-run=^$", pkg], root=root, timeout=_QUICK_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0

    def run_reproducing_test(self, *, src: Path, test_id: str, test_only: bool) -> bool | None:
        """Run the named file's tests. True = passed, False = failed, None = did not run.

        A build failure is None, never False: a test that does not compile on the base
        tree did not reproduce anything, and the gate must read it as invalid.
        """
        root = _go_root(src)
        path, names = _split_test_id(test_id)
        if not path:
            return None
        if not names:
            names = _test_funcs(root / path)
        if not names:
            return None
        pkg = "./" + str(Path(path).parent).replace("\\", "/")
        pkg = "." if pkg == "./." else pkg
        return self._run_tests(root, pkg, names)

    def _run_tests(self, root: Path, pkg: str, names: list[str]) -> bool | None:
        try:
            proc = _go(
                ["test", "-count=1", "-json", f"-timeout={_GO_TEST_TIMEOUT}",
                 f"-run={_run_regex(names)}", pkg],
                root=root,
                timeout=_QUICK_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        res = _parse_test_json(proc.stdout or "")
        if res.build_failed:
            return None
        actions = [a for (_pkg, t), a in res.tests.items() if t in names]
        if any(a == "fail" for a in actions):
            return False
        if actions and all(a == "pass" for a in actions) and proc.returncode == 0:
            return True
        return None

    def run_suite(self, *, src: Path) -> tuple[bool, list[str]]:
        """STAYGREEN: ``go test`` over the test packages."""
        root = _go_root(src)
        try:
            proc = _go(
                ["test", "-json", f"-timeout={_GO_TEST_TIMEOUT}", *self.packages],
                root=root,
                timeout=_SUITE_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError):
            return False, ["<unparsed-suite-failure>"]
        if proc.returncode == 0:
            return True, []
        failing = _failing_ids(_parse_test_json(proc.stdout or ""), _module_path(root))
        return False, failing or ["<unparsed-suite-failure>"]

    def run_named_tests(self, *, src: Path, test_ids: list[str]) -> set[str]:
        """Run ONLY ``test_ids`` (``./pkg::TestName`` or ``./pkg::``) on ``src``; return
        those that fail or do not run. Used on BASE to subtract pre-existing failures."""
        root = _go_root(src)
        by_pkg: dict[str, list[str]] = {}
        failed: set[str] = set()
        for tid in test_ids or []:
            pkg, _, name = tid.partition("::")
            if not _valid_package(pkg):
                failed.add(tid)
                continue
            by_pkg.setdefault(pkg, [])
            if name:
                by_pkg[pkg].append(name)
            else:
                by_pkg[pkg].append("")
        for pkg, names in by_pkg.items():
            if "" in names:
                try:
                    proc = _go(["test", pkg], root=root, timeout=_SUITE_TIMEOUT_S)
                    if proc.returncode != 0:
                        failed.add(f"{pkg}::")
                except (OSError, subprocess.SubprocessError):
                    failed.add(f"{pkg}::")
            for name in (n for n in names if n):
                if self._run_tests(root, pkg, [name]) is not True:
                    failed.add(f"{pkg}::{name}")
        return failed

    def agent_test_hint(self, worktree: Path) -> str:
        root = base._shell_quoted(_go_root(Path(worktree) / "src"))
        return f"cd {root} && go test -count=1 -run '^TestBugName$' ./<package dir>"


# ── ③ the edit allowlist ─────────────────────────────────────────────────────


class GoEditAllowlist(RepoEditAllowlist):
    """Field ③ — ``*.go`` may be edited; every ``_test.go`` and the module files may not.

    Inherits the Python fence's decision order (traversal, tooling debris, the bug
    track's added-test carve-out, off-limits, allowed, diff scope); only the globs and
    the carve-out's shape differ.
    """

    def __init__(
        self,
        *,
        allowed: list[str] | None = None,
        scope: set[str] | None = None,
        track: str = TRACK_BUG,
    ) -> None:
        super().__init__(allowed=allowed or ["*.go", "**/*.go"], scope=scope, track=track)
        self.off_limits = list(_GO_OFF_LIMITS)

    def _is_addable_test(self, path: str) -> bool:
        if self._matches(path, _GO_NEVER_ADD_UNDER):
            return False
        return self._matches(path, _GO_ADDABLE_TEST)


# ── ⑥ calibration ───────────────────────────────────────────────────────────


@dataclass
class GoCalibrationParams(CalibrationParams):
    """``CalibrationParams`` with the floor also readable as ``noise_floor``.

    ``backend/runner.py``'s ``calibrate`` reads ``profile.calibration.noise_floor``,
    which the base dataclass does not define, so the floor silently became 0 on that
    path. The alias makes the configured percent floor apply on both paths.
    """

    @property
    def noise_floor(self) -> float:
        return self.floor


# ── the assembled profile ───────────────────────────────────────────────────


class GoRepoProfile(GitHubRepoProfile):
    """The Go Target Profile. See the module docstring."""

    id = "go-repo"
    language = GO

    def __init__(
        self,
        *,
        go_bench_package: str = "",
        go_bench_pattern: str = ".",
        go_bench_time: str = "300ms",
        noise_floor_pct: float = 1.0,
        go_test_packages: list[str] | None = None,
        **kwargs,
    ) -> None:
        allowed_globs = kwargs.get("allowed_globs")
        super().__init__(**kwargs)
        packages = [p for p in (go_test_packages or []) if _valid_package(p)] or ["./..."]
        scoped = _go_scope_for_globs(allowed_globs)
        if scoped:
            logger.info("%s: gate tests scoped to %s (edit allowlist is narrowed)", self.id, scoped)
            packages = scoped
        self.test_packages = packages
        self.ruler = GoBenchRuler(
            package=go_bench_package, pattern=go_bench_pattern, benchtime=go_bench_time
        )
        self.build_gate = GoBuildGate(packages=packages)
        self.bug_runner = GoBugRunner(packages=packages)
        self.edit_allowlist = GoEditAllowlist(
            allowed=allowed_globs, scope=self._scope, track=self.track
        )
        reps = self.calibration.baseline_reps
        self.calibration = GoCalibrationParams(
            baseline_reps=reps,
            noise_band=0.0,
            floor=float(noise_floor_pct),
            canary_id="inlining_off_vs_on",
            anchors=[],
            drift_reanchor_cycles=5,
            heldout=[],
        )

    def discover(
        self,
        *,
        base_sha: str,
        top_k: list[dict],
        known_loci: list[str],
        agent_runner=None,
    ) -> DiscoveryResult:
        """Phase A — the same agent discovery as the Python profile, told it reads Go."""
        if agent_runner is None:
            return DiscoveryResult(candidates=[], notes="no agent runner wired — offline, no seeds")
        surfaces = agent_discovery.discover_surfaces_via_agent(
            agent_runner,
            clone=self.clone_path,
            scope_base=self.scope_base,
            scope=self._scope,
            log_dir=self._log_dir,
            logger=logger,
            skip_targets=list(self._skip_targets or []),
            rotate=int(self._discovery_rotate or 0),
            edit_globs=self._user_edit_globs,
            language=GO,
        )
        candidates = [self._candidate_from(s) for s in surfaces]
        return DiscoveryResult(
            candidates=candidates,
            notes=(
                f"{len(candidates)} agent surface(s); "
                f"scope={'repo' if self._scope is None else 'diff'}"
            ),
        )

    def _candidate_from(self, surface: dict) -> Candidate:
        """A bug candidate names ``<dir of the target>/bug_<slug>_test.go``: the shape the
        fence admits and the prompt asks for. The agent's real file is adopted after."""
        target = str(surface.get("target") or surface.get("file") or "unknown")
        hypothesis = str(surface.get("hypothesis") or surface.get("message") or "")
        if self.track != TRACK_BUG:
            return Candidate(
                kind=TRACK_PERF,
                target=target,
                signature=str(surface.get("message") or "")[:200],
                hypothesis=hypothesis,
                evidence=str(surface.get("rule") or ""),
                scenario="bench",
                confidence=0.5,
            )
        file_part = str(surface.get("file") or target.split("::", 1)[0])
        symbol = str(surface.get("symbol") or Path(file_part).stem)
        slug = re.sub(r"[^a-z0-9]+", "_", symbol.lower()).strip("_")[:40] or "surface"
        parent = str(Path(file_part).parent).replace("\\", "/")
        test_path = f"bug_{slug}_test.go" if parent in ("", ".") else f"{parent}/bug_{slug}_test.go"
        return Candidate(
            kind=TRACK_BUG,
            target=target,
            signature=str(surface.get("message") or "")[:200],
            hypothesis=hypothesis,
            evidence=str(surface.get("rule") or ""),
            confidence=0.5,
            reproducing_test=BugReproducingTest(
                test_id=test_path, test_path=test_path, added_by_candidate=True
            ),
        )

    def capture_profile(self, *, fp: str, worktree: Path) -> dict | None:
        """No profiler data path for Go yet: the normalizer reads pstats/.cpuprofile."""
        return None


# ── detection + factory ─────────────────────────────────────────────────────

#: Files that mark a Python project. A repo with both a go.mod and one of these is
#: ambiguous, so detection keeps the Python default and the operator sets ``profile``.
_PYTHON_MARKERS = ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini")


def looks_like_go(clone: Path) -> bool:
    root = Path(clone)
    if not (root / "go.mod").is_file():
        return False
    return not any((root / name).exists() for name in _PYTHON_MARKERS)


def build_profile(config: dict) -> GoRepoProfile:
    """Assemble a :class:`GoRepoProfile` from the app's on-disk config.

    Shares the Python factory's handling of ``clone``, ``branch``, provider, scope and
    allowlist by calling it for the keyword set, then adds the Go keys.
    """
    from ...backend import store

    cfg = config or {}
    clone = str(cfg.get("clone") or "").strip()
    if not clone:
        raise ValueError("no repository configured — run setup-clone first")
    branch = str(cfg.get("branch") or "").strip()
    if not branch:
        base_ref = "origin/main"
    elif "/" in branch:
        base_ref = branch
    else:
        base_ref = f"origin/{branch}"
    from .. import target_provider

    raw_pkgs = cfg.get("goTestPackages")
    test_pkgs = [str(p) for p in raw_pkgs] if isinstance(raw_pkgs, list) else None
    try:
        floor_pct = float(cfg.get("noiseFloorPct") or 1.0)
    except (TypeError, ValueError):
        floor_pct = 1.0
    return GoRepoProfile(
        clone_path=Path(clone),
        pr_queue_dir=store.pr_queue_dir(),
        user=str(cfg.get("prUser") or cfg.get("user") or ""),
        base_ref=base_ref,
        provider=target_provider(cfg),
        track=str(cfg.get("track") or TRACK_BUG),
        scope_base=str(cfg.get("scopeDiffBase") or ""),
        origin_url=base._resolve_origin_url(cfg),
        allowed_globs=(
            [str(g) for g in cfg["editAllowlist"]]
            if isinstance(cfg.get("editAllowlist"), list) and cfg["editAllowlist"]
            else None
        ),
        baseline_reps=int(cfg.get("calibrationReps") or 5),
        log_dir=store.logs_dir(),
        go_bench_package=str(cfg.get("goBenchPackage") or ""),
        go_bench_pattern=str(cfg.get("goBenchPattern") or "."),
        go_bench_time=str(cfg.get("goBenchTime") or "300ms"),
        noise_floor_pct=floor_pct,
        go_test_packages=test_pkgs,
    )

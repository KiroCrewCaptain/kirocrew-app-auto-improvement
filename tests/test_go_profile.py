"""The Go profile satisfies the spine's seam, fences the right files, and really runs Go.

Three layers. CONFORMANCE: the profile and every sub-adapter satisfy the spine's
``@runtime_checkable`` protocols. PURE LOGIC: the fence, profile selection, ``go test
-json`` parsing, benchmark parsing and the percent math, with no subprocess. REAL GO: a
throwaway module with a known bug and a benchmark, driven through the profile's own
sandboxed runner, proving RED -> GREEN, the gate, the noise band samples and the canary
work end to end. That layer is skipped where ``go`` is not installed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from auto_improvement.profiles import build_profile
from auto_improvement.profiles.github_repo import profile as gp
from auto_improvement.profiles.go_repo import profile as go
from auto_improvement.spine.contracts import TRACK_BUG, TRACK_PERF
from auto_improvement.spine.language import PYTHON, language_of
from auto_improvement.spine.profile import (
    BugRunner,
    BuildGate,
    CalibrationParams,
    EditAllowlist,
    IsolationRecipe,
    PRRecipe,
    Ruler,
    TargetProfile,
)


def _profile(tmp_path: Path, **kw) -> go.GoRepoProfile:
    kw.setdefault("clone_path", tmp_path / "clone")
    kw.setdefault("pr_queue_dir", tmp_path / "queue")
    return go.GoRepoProfile(**kw)


class TestConformance:
    def test_profile_satisfies_target_profile(self, tmp_path: Path) -> None:
        assert isinstance(_profile(tmp_path), TargetProfile)

    def test_each_subfield_satisfies_its_protocol(self, tmp_path: Path) -> None:
        p = _profile(tmp_path)
        assert isinstance(p.ruler, Ruler)
        assert isinstance(p.build_gate, BuildGate)
        assert isinstance(p.bug_runner, BugRunner)
        assert isinstance(p.edit_allowlist, EditAllowlist)
        assert isinstance(p.isolation, IsolationRecipe)
        assert isinstance(p.pr_recipe, PRRecipe)
        assert isinstance(p.calibration, CalibrationParams)

    def test_ruler_declares_a_minimized_percent_metric(self, tmp_path: Path) -> None:
        r = _profile(tmp_path).ruler
        assert r.direction == "minimize"
        assert r.unit == "%"
        assert go.GUARDRAIL_BENCH_OK in r.guardrails
        assert go.GUARDRAIL_ALLOCS in r.guardrails
        assert go.RH_BENCH_SET in r.rh_guards

    def test_calibration_floor_is_readable_on_both_paths(self, tmp_path: Path) -> None:
        """``runner.calibrate`` reads ``noise_floor``; the preflight reads ``floor``."""
        cal = _profile(tmp_path, noise_floor_pct=2.5).calibration
        assert cal.floor == 2.5
        assert cal.noise_floor == 2.5
        assert cal.canary_id == "inlining_off_vs_on"

    def test_profile_declares_go_and_python_profile_does_not(self, tmp_path: Path) -> None:
        assert language_of(_profile(tmp_path)) is go.GO
        py = gp.GitHubRepoProfile(clone_path=tmp_path / "c", pr_queue_dir=tmp_path / "q")
        assert language_of(py) is PYTHON


class TestEditFence:
    @pytest.mark.parametrize(
        "path",
        ["internal/x/parse.go", "main.go", "cmd/api/main.go"],
    )
    def test_source_is_editable_on_both_tracks(self, tmp_path: Path, path: str) -> None:
        for track in (TRACK_BUG, TRACK_PERF):
            fence = go.GoEditAllowlist(track=track)
            assert fence.allows_changes([("M", path)]) == (True, [])

    @pytest.mark.parametrize(
        "path",
        [
            "internal/x/parse_test.go",
            "internal/x/bench_test.go",
            "go.mod",
            "go.sum",
            "vendor/a/b.go",
            "test/architecture/names_test.go",
            "test/golden/compare.go",
            "internal/x/testdata/in.go",
            "Makefile",
            ".github/workflows/ci.yml",
            ".golangci.yml",
            "README.md",
        ],
    )
    def test_tests_of_record_and_module_files_are_off_limits(self, path: str) -> None:
        fence = go.GoEditAllowlist(track=TRACK_PERF)
        ok, bad = fence.allows_changes([("M", path)])
        assert not ok and bad == [path]

    def test_bug_track_may_add_its_repro_test(self) -> None:
        fence = go.GoEditAllowlist(track=TRACK_BUG)
        assert fence.allows_changes([("A", "internal/x/bug_empty_input_test.go")])[0]

    def test_bug_track_may_not_modify_a_repro_shaped_test(self) -> None:
        fence = go.GoEditAllowlist(track=TRACK_BUG)
        assert not fence.allows_changes([("M", "internal/x/bug_empty_input_test.go")])[0]

    def test_perf_track_may_not_add_a_test(self) -> None:
        fence = go.GoEditAllowlist(track=TRACK_PERF)
        assert not fence.allows_changes([("A", "internal/x/bug_empty_input_test.go")])[0]

    @pytest.mark.parametrize("path", ["vendor/x/bug_a_test.go", "internal/testdata/bug_a_test.go"])
    def test_repro_test_cannot_land_in_vendor_or_testdata(self, path: str) -> None:
        fence = go.GoEditAllowlist(track=TRACK_BUG)
        assert not fence.allows_changes([("A", path)])[0]

    def test_traversal_is_refused(self) -> None:
        fence = go.GoEditAllowlist(track=TRACK_BUG)
        assert not fence.allows_changes([("M", "../escape.go")])[0]


class TestLanguage:
    @pytest.mark.parametrize(
        ("path", "is_test"),
        [
            ("internal/x/a_test.go", True),
            ("test/arch/a.go", True),
            ("internal/x/testdata/a.go", True),
            ("vendor/a/b.go", True),
            ("internal/x/a.go", False),
            ("internal/test_helpers/a.go", False),
        ],
    )
    def test_is_test_path(self, path: str, is_test: bool) -> None:
        assert go.GO.is_test_path(path) is is_test

    def test_repro_test_name(self) -> None:
        assert go.GO.is_repro_test("bug_parse_test.go")
        assert not go.GO.is_repro_test("parse_test.go")
        assert not go.GO.is_repro_test("bug_parse.go")

    def test_prompt_blocks_name_the_go_shape(self, tmp_path: Path) -> None:
        assert "bug_<short_slug>_test.go" in go.GO.repro_test_block(tmp_path)
        assert "gofmt" in go.GO.lint_block(tmp_path)


class TestSelection:
    def _clone(self, tmp_path: Path, *files: str) -> Path:
        clone = tmp_path / "clone"
        clone.mkdir()
        for name in files:
            (clone / name).write_text("module example.com/x\n" if name == "go.mod" else "")
        return clone

    def _cfg(self, clone: Path, **kw) -> dict:
        return {"clone": str(clone), "target_url": "https://github.com/o/r", **kw}

    def test_go_mod_selects_go(self, tmp_path: Path) -> None:
        clone = self._clone(tmp_path, "go.mod")
        assert isinstance(build_profile(self._cfg(clone)), go.GoRepoProfile)

    def test_python_marker_keeps_the_python_default(self, tmp_path: Path) -> None:
        clone = self._clone(tmp_path, "go.mod", "pyproject.toml")
        prof = build_profile(self._cfg(clone))
        assert not isinstance(prof, go.GoRepoProfile)
        assert isinstance(prof, gp.GitHubRepoProfile)

    def test_explicit_profile_wins(self, tmp_path: Path) -> None:
        clone = self._clone(tmp_path, "pyproject.toml")
        prof = build_profile(self._cfg(clone, profile="go-repo"))
        assert isinstance(prof, go.GoRepoProfile)
        clone2 = tmp_path / "c2"
        clone2.mkdir()
        (clone2 / "go.mod").write_text("module m\n")
        prof2 = build_profile(self._cfg(clone2, profile="github-repo"))
        assert not isinstance(prof2, go.GoRepoProfile)

    def test_go_config_keys_reach_the_ruler(self, tmp_path: Path) -> None:
        clone = self._clone(tmp_path, "go.mod")
        prof = build_profile(
            self._cfg(
                clone,
                goBenchPackage="./internal/x",
                goBenchPattern="^BenchmarkA$",
                goBenchTime="100x",
                noiseFloorPct=0.5,
                goTestPackages=["./internal/..."],
            )
        )
        assert prof.ruler.package == "./internal/x"
        assert prof.ruler.pattern == "^BenchmarkA$"
        assert prof.ruler.benchtime == "100x"
        assert prof.calibration.floor == 0.5
        assert prof.test_packages == ["./internal/..."]

    @pytest.mark.parametrize("bad", ["-exec=/bin/sh", "internal/x", "./a b", "/abs", "./x;rm"])
    def test_a_package_that_could_be_a_flag_is_refused(self, tmp_path: Path, bad: str) -> None:
        clone = self._clone(tmp_path, "go.mod")
        prof = build_profile(self._cfg(clone, goBenchPackage=bad, goTestPackages=[bad]))
        assert prof.ruler.package == ""
        assert prof.test_packages == ["./..."]

    def test_bad_benchtime_falls_back(self, tmp_path: Path) -> None:
        assert go.GoBenchRuler(package="./x", benchtime="-cpu=1").benchtime == "300ms"

    def test_narrowed_allowlist_scopes_the_gate(self, tmp_path: Path) -> None:
        p = _profile(tmp_path, allowed_globs=["internal/modules/sdui/**/*.go"])
        assert p.test_packages == ["./internal/modules/sdui/..."]


class TestCandidates:
    def test_bug_candidate_names_a_test_beside_the_code(self, tmp_path: Path) -> None:
        p = _profile(tmp_path, track=TRACK_BUG)
        c = p._candidate_from(
            {"target": "internal/x/parse.go::ParseAge", "file": "internal/x/parse.go",
             "symbol": "ParseAge"}
        )
        assert c.reproducing_test.test_path == "internal/x/bug_parseage_test.go"
        assert p.edit_allowlist.allows_changes([("A", c.reproducing_test.test_path)])[0]

    def test_root_package_candidate(self, tmp_path: Path) -> None:
        p = _profile(tmp_path, track=TRACK_BUG)
        c = p._candidate_from({"target": "main.go::run", "file": "main.go", "symbol": "run"})
        assert c.reproducing_test.test_path == "bug_run_test.go"

    def test_perf_candidate(self, tmp_path: Path) -> None:
        p = _profile(tmp_path, track=TRACK_PERF)
        c = p._candidate_from({"target": "a.go::F", "file": "a.go"})
        assert c.kind == TRACK_PERF and c.scenario == "bench"


class TestParsing:
    def test_test_json(self) -> None:
        out = "\n".join(
            [
                '{"Action":"run","Package":"m/a","Test":"TestA"}',
                '{"Action":"fail","Package":"m/a","Test":"TestA/sub"}',
                '{"Action":"pass","Package":"m/a","Test":"TestA"}',
                '{"Action":"pass","Package":"m/a","Test":"TestB"}',
                '{"Action":"fail","Package":"m/a"}',
                '{"Action":"build-fail","ImportPath":"m/b [m/b.test]"}',
                '{"Action":"fail","Package":"m/b","FailedBuild":"m/b [m/b.test]"}',
                "not json",
            ]
        )
        res = go._parse_test_json(out)
        assert res.parsed
        assert res.tests[("m/a", "TestA")] == "fail", "a failing subtest fails its parent"
        assert res.tests[("m/a", "TestB")] == "pass"
        assert "m/b" in res.build_failed
        assert go._failing_ids(res, "m") == ["./a::TestA", "./b::"]

    def test_rel_package(self) -> None:
        assert go._rel_package("m", "m") == "."
        assert go._rel_package("m/x/y", "m") == "./x/y"

    def test_bench_lines_and_percent_math(self) -> None:
        line = "BenchmarkHomeEncode-14 514 647045 ns/op 215.07 MB/s 124463 B/op 9352 allocs/op"
        m = go._BENCH_LINE_RE.match(line)
        assert m and m.group(1) == "BenchmarkHomeEncode" and m.group(3) == "9352"
        r = go.GoBenchRuler(package="./x")
        base_run = {"A": (100.0, 10.0), "B": (400.0, 10.0)}
        cand_run = {"A": (50.0, 10.0), "B": (400.0, 11.0)}
        delta, base_gm, cand_gm, stages, allocs = r._pair(base_run, cand_run)
        assert base_gm == pytest.approx(200.0)
        assert delta == pytest.approx((cand_gm / base_gm - 1) * 100)
        assert stages["A"] == pytest.approx(-50.0)
        assert stages["B"] == pytest.approx(0.0)
        assert allocs == pytest.approx(0.05)

    def test_unset_ruler_refuses_honestly(self, tmp_path: Path) -> None:
        r = go.GoBenchRuler()
        assert r.baseline_samples(base_src=tmp_path, reps=3) == []
        assert not r.measure_canary(base_src=tmp_path).ok
        assert not r.measure(base_src=tmp_path, cand_src=tmp_path, commit_sha="x", scenario="").ok


# ── real Go ───────────────────────────────────────────────────────────────────

needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go is not installed")

_BUGGY = """\
package calc

// Clamp limits v to [lo, hi].
func Clamp(v, lo, hi int) int {
    if v < lo {
        return lo
    }
    if v >= hi { // BUG: Clamp(hi, lo, hi) returns hi - 1
        return hi - 1
    }
    return v
}

// Sum adds the slice.
func Sum(xs []int) int {
    total := 0
    for _, x := range xs {
        total += add(total, x) - total
    }
    return total
}

func add(a, b int) int { return a + b }
"""

_FIXED_CLAMP = _BUGGY.replace("if v >= hi {", "if v > hi {").replace("return hi - 1", "return hi")
assert _FIXED_CLAMP != _BUGGY

_EXISTING_TEST = """\
package calc

import "testing"

func TestClampLow(t *testing.T) {
    if Clamp(-5, 0, 10) != 0 {
        t.Fatal("low")
    }
}

func BenchmarkSum(b *testing.B) {
    xs := make([]int, 512)
    for i := range xs {
        xs[i] = i
    }
    for i := 0; i < b.N; i++ {
        _ = Sum(xs)
    }
}
"""

_REPRO = """\
package calc

import "testing"

func TestBugClampHigh(t *testing.T) {
    if got := Clamp(10, 0, 10); got != 10 {
        t.Fatalf("Clamp(10, 0, 10) = %d, want 10", got)
    }
}
"""

_BROKEN_REPRO = """\
package calc

import "testing"

func TestBugUsesFixOnly(t *testing.T) {
    _ = ClampStrict(1, 0, 2)
}
"""


@pytest.fixture
def module(tmp_path: Path) -> Path:
    root = tmp_path / "mod"
    (root / "calc").mkdir(parents=True)
    (root / "go.mod").write_text("module example.com/mod\n\ngo 1.21\n")
    (root / "calc" / "calc.go").write_text(_BUGGY)
    (root / "calc" / "calc_test.go").write_text(_EXISTING_TEST)
    return root


@needs_go
class TestRealGo:
    def test_red_then_green(self, module: Path) -> None:
        runner = go.GoBugRunner(packages=["./..."])
        (module / "calc" / "bug_clamp_test.go").write_text(_REPRO)
        tid = "calc/bug_clamp_test.go"
        # The spine hands ``<tree>/src``; the module root is found above it.
        src = module / "src"
        assert runner.test_collects(src=src, test_path=tid)
        assert runner.run_reproducing_test(src=src, test_id=tid, test_only=True) is False
        (module / "calc" / "calc.go").write_text(_FIXED_CLAMP)
        assert runner.run_reproducing_test(src=src, test_id=tid, test_only=False) is True
        assert runner.run_suite(src=src) == (True, [])

    def test_a_test_that_does_not_compile_is_invalid_not_red(self, module: Path) -> None:
        runner = go.GoBugRunner(packages=["./..."])
        (module / "calc" / "bug_fixonly_test.go").write_text(_BROKEN_REPRO)
        tid = "calc/bug_fixonly_test.go"
        assert not runner.test_collects(src=module, test_path=tid)
        assert runner.run_reproducing_test(src=module, test_id=tid, test_only=True) is None

    def test_suite_reports_failing_ids_and_base_recheck(self, module: Path) -> None:
        runner = go.GoBugRunner(packages=["./..."])
        (module / "calc" / "bug_clamp_test.go").write_text(_REPRO)
        green, failing = runner.run_suite(src=module)
        assert not green
        assert failing == ["./calc::TestBugClampHigh"]
        assert runner.run_named_tests(src=module, test_ids=failing) == set(failing)

    def test_gate(self, module: Path) -> None:
        gate = go.GoBuildGate(packages=["./..."])
        assert gate.build_and_test(worktree=module, src=module / "src").passed
        (module / "calc" / "bug_clamp_test.go").write_text(_REPRO)
        res = gate.build_and_test(worktree=module, src=module / "src")
        assert not res.passed
        assert res.failing_tests == ["./calc::TestBugClampHigh"]

    def test_lint_sees_a_new_gofmt_finding(self, module: Path, tmp_path: Path) -> None:
        runner = go.GoBugRunner(packages=["./..."])
        cand = tmp_path / "cand"
        shutil.copytree(module, cand)
        assert runner.lint_clean(base_src=module, cand_src=cand)
        (cand / "calc" / "extra.go").write_text("package calc\nfunc   Ugly( ) int {return 1}\n")
        assert not runner.lint_clean(base_src=module, cand_src=cand)

    def test_ruler_baseline_measure_and_canary(self, module: Path, tmp_path: Path) -> None:
        ruler = go.GoBenchRuler(package="./calc", pattern="^BenchmarkSum$", benchtime="20000x")
        samples = ruler.baseline_samples(base_src=module, reps=3)
        assert len(samples) == 3, "one A/A delta per rep"
        assert all(abs(s) < 50.0 for s in samples), "an A/A pair is a no-change delta"
        assert ruler.guardrail_baselines()["bench_geomean_ns"] > 0
        assert ruler.substages == ["BenchmarkSum"]
        m = ruler.measure(base_src=module, cand_src=module, commit_sha="abc", scenario="")
        assert m.ok and m.rh_capability_ok and m.rh_functional_ok
        assert m.guardrails[go.GUARDRAIL_BENCH_OK] == 0.0
        canary = ruler.measure_canary(base_src=module)
        assert canary.ok, canary.note
        assert canary.primary_delta < 0

    def test_ruler_sees_a_removed_benchmark(self, module: Path, tmp_path: Path) -> None:
        ruler = go.GoBenchRuler(package="./calc", pattern=".", benchtime="2000x")
        cand = tmp_path / "cand"
        shutil.copytree(module, cand)
        test = cand / "calc" / "calc_test.go"
        test.write_text(test.read_text().split("func BenchmarkSum")[0])
        m = ruler.measure(base_src=module, cand_src=cand, commit_sha="abc", scenario="")
        assert m.ok
        assert not m.rh_capability_ok


def test_python_prompt_is_unchanged_without_a_language() -> None:
    """The Python discovery prompt must not move: the Go plumbing defaults to it."""
    from auto_improvement.spine import agent_discovery as ad

    text = ad._build_prompt(src_label="src", changed=[], dependents={}, scoped=False, limit=3)
    assert "You are reviewing a Python codebase." in text
    assert "mutable default arg" in text
    assert "src/kiro_crew/foo/bar.py" in text
    go_text = ad._build_prompt(
        src_label="src", changed=[], dependents={}, scoped=False, limit=3, language=go.GO
    )
    assert "You are reviewing a Go codebase." in go_text
    assert "mutable default arg" not in go_text
    assert "internal/foo/parse.go" in go_text


def test_bug_prompt_uses_the_language_blocks(tmp_path: Path) -> None:
    """The authoring prompt names ``bug_*_test.go`` for Go and ``test_bug_*.py`` otherwise."""
    from auto_improvement.spine import agent_runner_authoring as ara

    seen: list[str] = []

    class _Res:
        ok = False
        error = "provider died"
        text = ""

    class _Runner:
        def run(self, prompt, **_kw):
            seen.append(prompt)
            return _Res()

    class _Cand:
        target = "calc/calc.go::Clamp"
        signature = "s"
        hypothesis = "h"
        reproducing_test = None

    ara.author_bug_fix(_Runner(), candidate=_Cand(), worktree=tmp_path, language=go.GO)
    ara.author_bug_fix(_Runner(), candidate=_Cand(), worktree=tmp_path)
    go_prompt, py_prompt = seen
    assert "bug_<short_slug>_test.go" in go_prompt
    assert "test_bug_<short_slug>.py" not in go_prompt
    assert "monkeypatch" not in go_prompt
    assert "test_bug_<short_slug>.py" in py_prompt and "monkeypatch" in py_prompt

# Porting notes: built-in → external app

This repository was ported from Kiro Crew's built-in Auto-Improvement app at
KiroCrew `main` `55439d8770`:

- the app, `src/kiro_crew/apps/builtins/auto_improvement/` (`app.json`, `backend/`,
  `spine/`, `profiles/`, `agents/`, `skills/`, `docs/MANUAL.md`, `docs/PORT_PLAN.md`,
  and the 54 files of its own `tests/`);
- the dashboard page, `website/src/apps/auto-improvement/` (`AutoImprovementPage.tsx`,
  `SetupPanel.tsx`, `FindingDetail.tsx`, `lib/agentSession.ts`, `lib/prompts.ts` and
  three tests), and its store art, `website/public/app-assets/auto-improvement/`;
- the `apps.autoImprovement.*` and `autoImprovement.*` strings of
  `website/src/i18n/locales/*.json` (plus `en.manual.json`);
- the tests in Kiro Crew's own tree whose subject is this app: every
  `test/test_ai_*.py` but the `test_ai_review_*` CI-workflow suites,
  `test/test_auto_improvement_*.py`, `test/test_bug_keeper_*.py`,
  `test/test_bug_proposal_skip_status_default.py`,
  `test/test_bug_proposer_fan_out_overlap.py`, `test/test_spine_json_extraction.py`,
  `test/test_agent_runner_owner_bindings.py`, `test/test_driver_owner_bindings.py` (with
  their facade inventories), the helpers `test/ai_spine_driver_coverage_helpers.py` and
  `test/auto_improvement_member_helpers.py`, the auto-improvement cases of eleven mixed
  suites (listed under "Tests"), and `website/src/test/autoImprovement*.test.ts(x)`,
  `agentSessionFolderResolve.test.ts` and `agentSessionSeedReceipt.test.ts`.

Fixes the wheel copy took after that commit are ported here, each with its tests:
`5a679d8` (#30672, a run ended by a stop is recorded as `stopped`, not `done`),
`5941a9c` (#32231, `POST /setup-clone` saves only the repository part of the pasted
URL, so a token pasted after the repository name never reaches `config.json`), and
kirodotdev/KiroCrew#33449 (a tighter push destination check in
`backend/clone_setup.py`, with its tests in `tests/test_dogfood_learnings_clone.py`). The
wheel copy's other changes since then are test relocations into its own `tests/` and
comment rewording (#30076, #30043), which carry no behaviour. The test suite runs
against Kiro Crew `main` `0c80aef64ec` (App Kit level 71, `tests/requirements.txt`).

The opt-in candidate admission check of kirodotdev/KiroCrew#32301 (#28012) is ported
with its tests: `candidateAdmissionCommand` names a project evidence checker that both
keep paths ask before the provisional commit, and only a fresh, matching `admitted`
answer keeps the candidate (`spine/candidate_admission.py`, `spine/driver.py`,
`backend/runner.py`, `docs/MANUAL.md` section 7, `tests/test_candidate_admission.py`).
The checker runs in a `strict` sandbox like the tests', so `write_protected_targets` moved
from `profiles/github_repo/profile.py` to `spine/push_policy.py`, which both spawns share,
and `popen_limited` and `sandboxed_spawn_argv` resolve through `_host.need` as the other
`kiro_crew.sandbox` names do. The tests' own spawn has since moved onto the backend SDK's
`run_sandboxed` with `hide_data_home` (below); the checker keeps the private pair until
its child can be stopped as a process group through the SDK. The checker leads its own process group, and when the
check ends, by an answer or a timeout, the whole group is killed before the clone is
checked (`platform_compat.kill_popen_tree`, `kill_process_group` and `pgroup_exists`,
through `_host.need`). The checker is POSIX only: a configured command refuses the run
on Windows, where a process it left running could not be stopped with it. Both as
kirodotdev/KiroCrew#32301 does.

GitLab support, kirodotdev/KiroCrew#22408, is ported with its tests: a repository URL
on gitlab.com, or on a self-managed GitLab host the operator lists in
`dashboard.gitlab_hosts`, connects like a GitHub one; survivors are drafted with
`glab mr create --draft` behind the same recipe protocol (`profiles/pr_recipe_base.py`
holds what both recipes share, `profiles/gitlab_repo/` the GitLab half), the watchers
read a merge request through `glab`, and the agent tool gate refuses `glab` writes as it
refuses `gh` ones. `gh` and `glab` are `optionalCommands`, `git` the only required
command. The self-managed allowlist is the gateway's own
(`dashboard.source_providers.hosts.gitlab_hosts_blocking`) and the cross-host token
fence is `github_runner.gitlab_ambient_token_allowed`, both reached through `_host`; a
gateway without the allowlist reader accepts only gitlab.com. The listing copy, the
`apps.autoImprovement.setupPanel.repo_url_placeholder` and `autoImprovement.repoLabel`
strings and `docs/MANUAL.md` follow the wheel copy; `autoImprovement.intro` and
`autoImprovement.rulerNotReady` keep this repository's wording (see "UI").

Five later wheel-copy fixes are ported, each with its tests:
kirodotdev/KiroCrew#33556 (on Windows the dependency check resolves `git`, `gh` and
`glab` from PATH's absolute entries only, never the working directory,
`backend/deps.py`), kirodotdev/KiroCrew#33565 (pinning git attributes refuses a Windows
directory junction as it refuses a symlink, `spine/git_safety.py`),
kirodotdev/KiroCrew#34238 (a session key ending in a newline is refused,
`backend/store.py`), kirodotdev/KiroCrew#33510 (a member session and a runner-built
session name this app as their `owning_app`, so the gateway judges their governance
reads under the same app as their tool calls, `spine/crew_runner.py`,
`spine/agent_runner.py`) and kirodotdev/KiroCrew#35779 (the suite's git reads no host
global config, so a host `core.hooksPath` cannot refuse a fixture commit,
`tests/conftest.py`). kirodotdev/KiroCrew#35858 is not needed here: it loads a test
helper from Kiro Crew's `test/` by path, and this repository keeps that helper beside
its tests.

kirodotdev/KiroCrew#30602 is ported with its tests: the runner's shell-command gate
re-checks the script that `eval`, `script -c` and `watch` run, and finds the commands of
a text with a quote-aware split as well as the quote-blind one, so a quoted separator
stays data while every command the quote-blind split finds stays refused
(`spine/agent_runner_gate.py`). Its `shell_command_refusal` cases moved out of
`tests/test_ai_agent_runner_coverage.py` into `tests/test_ai_agent_runner_shell_gate.py`,
as they did in the wheel copy.

The setup panel takes two later wheel-copy fixes. kirodotdev/KiroCrew#33128: the Clone
button stays in the tab order while a clone runs (`aria-disabled`, not `disabled`), a
second press in the same tick starts no second clone, and a request that fails outright
is announced in an alert as well as a refusal the backend explains.
kirodotdev/KiroCrew#33344: the current-repository line is one message with a `<repo/>`
slot (`autoImprovement.currentRepoLine`, translated in all 12 locales), so each language
places the repository name where its word order puts it.

kirodotdev/KiroCrew#36083 is ported with its tests: the tests' sandbox mask leaves out
the kiro-cli permission-rule leaves the gateway puts on its write tier, as it leaves out
each harness's own permission files, so the mask never hides all of `~/.kiro` from the
target repository's pytest or the admission checker (`spine/push_policy.py`). The leaves
come from the gateway's own list (`_host.fallback`); a gateway without that list has none
of them on its write tier, and the mask is what it was. kirodotdev/KiroCrew#31863
(synthetic credentials in four test fixtures, from a test helper the pinned test host
does not have) and kirodotdev/KiroCrew#35994 (a test docstring this copy never carried)
change no behaviour and are not ported.

kirodotdev/KiroCrew#38827 (kirodotdev/KiroCrew#38522) is ported with its tests: a spine
`--dry-run` removes its `auto_improvement_dry_*` run root when it ends, on success and on
error, with the gateway's `platform_compat.rmtree_force` (through `_host.need`). A clone
the run retired as unsafe stays where its log line points, an explicit `--data-dir`
keeps its data, and a partial removal prints the path left (`spine/dry_run_root.py`,
`spine/driver.py`, `tests/test_ai_spine_driver_coverage_cycle.py`).

kirodotdev/KiroCrew#42447 is ported with its tests: on Windows the setup clone writes
`core.longpaths=true` into the new repository's own config, so a tracked path past 260
characters checks out; a failed checkout reports git's `fatal:` line instead of the
recovery hint that follows it; and the clone error is bounded at 500 characters, so a long
tracked path fits (`backend/clone_setup.py`, `tests/test_clone_setup_windows_longpaths.py`,
`tests/test_clone_setup_git_failure_detail.py`).

kirodotdev/KiroCrew#42898 (kirodotdev/KiroCrew#42343) is ported with its tests:
`author_bug_fix` and `author_perf_fix` raise when `git status --porcelain` exits
non-zero, naming the exit code and git's first stderr line, so a failed status is
recorded as `STATUS_ERROR` instead of reading as "no change" and dropping the agent's fix
as `no_defect` (`spine/agent_runner_authoring.py`, `spine/agent_runner.py`,
`tests/test_ai_agent_runner_coverage.py`, `tests/test_dogfood_learnings_tracks.py`,
`tests/test_agent_runner_owner_bindings.py`).

Paths with a line number below refer to the snapshot commit. A **gap** is something the
built-in gets from Kiro Crew that an external app has no public way to get yet;
closing one is a Kiro Crew change (a generic, app-agnostic App Kit seam), not a
change here.

## What carried over unchanged

- `app.json` `name` (`auto-improvement`), `version` (`1.0.0`), `author`,
  `permissions`, `dependencies`, `platform`, `defaultEnabled: false`, `agents`,
  `skills`, the MCP server's key and auto-approved tools, and every display field
  (`displayName`, `description`, `tags`, `highlights`, `useCases`, `configuration`).
  `tests/test_manifest_contract.py` compares them with the built-in's manifest
  (`tests/fixtures/builtin-app.json`), because adoption refuses a manifest that
  widens a grant or forces the app off. `permissions.members` (App Kit level 31: the
  app's own Bots, created, run through `ctx.turns` and retired, never anyone else's)
  is declared by the built-in too, so adoption sees no widening; the Scout and
  Engineer move onto `ctx.members` in their own change.
- `agents/*.json` and `skills/*/SKILL.md`, byte for byte, so the materialized agent
  names (`auto-improvement-discovery`, `-pr-author`, `-scout`, `-engineer`) and skill
  names (`ai-discover`, `metric-design`) are the built-in's.
- The whole improvement loop: `spine/` (discover, propose, gate, measure, keep or
  revert, archive, ledger, push policy, git safety, the PR pipeline), `profiles/`
  (the `github_repo` profile and its PR recipe) and `backend/` (clone setup, the run
  supervisor, the PR watchers, the commit path, the ledger admin, dependency checks,
  progress, SSE, the stdio MCP server). The files are the built-in's with their
  imports changed, the call sites listed below, and formatting by Kiro Crew's own
  `black` (26.10.1, line length 100).
- Every route's method, path, validation, status codes and response shape; the
  facades (`spine.driver`, `spine.agent_runner`) and the owner modules behind them;
  the run record and the restart rule that reports a run cut off by a restart as
  interrupted; every refusal (push not disabled, the sandbox below strict without
  consent, a protected branch, the watcher egress-risk opt-in, a project shadow of a
  member's agent).
- Where the app's data lives: `<data home>/apps/auto-improvement/data/` (the
  config, `repos/<key>/` per repository and branch, `sessions/`, `crew.json`),
  which is `ctx.data_dir`. A user's existing data is read as it is: nothing of it
  lives beside `app.json`, so an update or adoption that keeps `data/` keeps all of
  it. Disposable clones and worktrees are the exception: they moved into the data
  directory (below). The one exception is the quarantine
  markers for refused clones, which move to the app's sealed record (below), so every
  clone an earlier version made is set aside once.
- The two persistent crew members (`auto-improvement-scout`,
  `auto-improvement-engineer`), with their ids, memory stores and workspaces. The row
  for an allowed owner action is now the app's own (`ctx.audit`, below), and the
  `auto-improvement-subprocess` rows went with the runner that wrote them (below).

## What changed, and why

| Built-in | Here | Why |
|---|---|---|
| `"backend": {"routes": "backend.routes:register_routes", "hooks": {"on_startup": "backend.crew:on_startup", "on_shutdown": "backend.crew:on_shutdown"}}` (`app.json:27-33`) | `"backend": {"hooks": {"routes", "on_startup", "on_shutdown"}}`, all three in `backend/hooks.py` | Top-level `backend.routes` is read only by the built-in boot loop (`apps/builtins/__init__.py`, `BUILTIN_NAMES`). The gateway executes a hook entry file once per hook it names, so `hooks.py` holds no state; everything it touches lives in the modules it imports once. |
| `register_routes(app)` adding 32 absolute routes, each wrapped in `_require_enabled` (`backend/routes.py:123-133`, `:1573-1612`) | `register_routes(ctx) -> list[Route]` (relative paths, `_ROUTE_TABLE`), handlers looked up by name at call time | The `hooks.routes` contract. `Route` is the app's own frozen dataclass (`backend/_host.py`), accepted structurally from App Kit level 1. The registry takes an app's routes down on disable, so a disabled app answers 404 and no handler reads the enabled flag; the `app_disabled` 403 is gone except at run start (below). |
| `app.on_startup` (`_bind_watcher_loop`: the watcher loop and `attach_gateway(app["state"])`), `app.on_cleanup` (`_stop_watchers`, `_stop_run`) and `teardown.register_app_disable_hook` (`backend/routes.py:1614-1729`) | `hooks.on_startup(ctx)` (loop, `ctx.http_app["state"]`, then the members and the supervisor) and `hooks.on_shutdown(ctx)` (watchers, then the run, each contained) | The gateway's application is frozen once it serves; an app must not append to it. The gateway calls `on_shutdown` inside the disable request before the enabled flag is written, and at uninstall, reload and exit, so one hook covers both of the built-in's stop paths. |
| `require_owner_dashboard_request(request, "auto_improvement.<verb>")` on 17 routes (`backend/routes.py:288-1556`) | `ctx.require_owner(request, "<verb>")` (`routes._require_owner`) | The level-1 owner gate, the same host predicate. The host prefixes the app's own name, so a DENIAL is now audited as `auto-improvement.<verb>`. A gateway without the seam refuses every caller, the owner included. |
| `sel().log_api_access(caller=<dashboard caller>, operation="auto_improvement.<verb>", outcome="allowed", source="dashboard", resources="owner_route")` after each allowed owner action, and `"auto_improvement.deps_install"` / `"install_deps"` for the dependency install (`backend/routes.py:1402` `backend/routes.py:1432`) | `ctx.audit.record("<verb>", "allowed", resources="owner_route principal=<caller>")`, and `"deps_install"` / `"install_deps principal=<caller>"` (`routes._require_owner`, through the context the gate asked) | The level-0 audit seam. The gateway writes these rows as the app (caller `app:auto-improvement`, source `app`, operation `auto-improvement.<verb>`), so an allowed row and the owner gate's denial row share one operation name, and these rows can no longer read as the dashboard's; the requesting principal moves to `resources`. The agent runner's and the stdio MCP server's rows still go through the private `sel.sel`, so this holds for the route rows only. An operator's SEL query on the old caller, source or operation misses the new rows. |
| `store.data_dir()` = `app_data_dir("auto-improvement")` (`backend/store.py:52-56`) | `ctx.data_dir` of the bound context, created owner-only; the gateway's `app_data_dir` only where there is no context (the stdio MCP server) | An external app's data root is its context's. It is the same directory. |
| `"command": "python3", "args": ["-m", "kiro_crew.apps.builtins.auto_improvement.backend.mcp_server"]` (`app.json:34-50`) | `"args": ["backend/mcp_launch.py"]` | The gateway resolves a bare `python3` to its own interpreter and a `.py` operand inside the app to its absolute path. The launcher registers the app root as a package under a private name (and drops its own directory from `sys.path` first) so the server's relative imports resolve. |
| Absolute self-imports `kiro_crew.apps.builtins.auto_improvement.*` (`spine/driver.py:1579`, `spine/agent_runner.py:1368-1379`) | Relative imports | Hook files load into a synthetic package named after the app (App Kit `manifest-reference.md`, "Importing your own modules"). |
| 121 `from kiro_crew... import ...` statements across 30 modules | `name = _host.need("<module>", "<name>")` where the built-in bound the name at import, `_host.require(...)` where it imported inside a function | See "Gateway services with no App Kit seam" below. A test that patches a name on the app's module still reaches it, exactly as before. |
| `_redact_activity` returned a dict or list verbatim when the redactor could not be imported (`backend/runner.py:407-410`, pinned as a known defect by `test/test_ai_runner_coverage.py`) | It recurses and replaces each string leaf with the placeholder | A fail-open on an egress path (`GET /run`): fixed, and the test now pins the fail-closed behaviour. |
| `iconUrl` / `heroImage*` as `/app-assets/auto-improvement/*.svg`, `screenshots` `/app-assets/…` (`app.json:76-89`) | `iconPath` / `heroImage*` / `screenshots` as repo-relative PNGs under `assets/` | A registry app's art is repo-relative, and the catalog's publish step refuses SVG for a non-builtin source. The PNGs were rendered from the built-in SVGs (kept beside them): the icon at 512×512 on an opaque tile with `--ico-a` / `--ico-b` resolved to fixed colours, the heroes at 1200×675 and the detail heroes at 1200×288. The store screenshot is the README's light hero. |
| `ui.pages` `[{"route": "/auto-improvement", "label": "Auto-Improve", "icon": "Brain"}]`, page compiled into the dashboard (`app.json:67-75`, `website/src/apps/builtinRegistry.ts:60`) | `ui.entry: "dist/index.mjs"` (a committed ESM bundle built from `ui/src/`), `ui.pages` `[{"route": "/apps/auto-improvement", "label": "Auto-Improve"}]`, no `icon` | An installed app ships its page as a bundle AppHost loads. The legacy `/auto-improvement` route and `Brain` glyph of an adopted record come from Kiro Crew's adoption pin, never from this manifest. |
| App Store copy keys in the dashboard catalogs (`website/src/components/appstore/appManifest.ts:84-98`) | `l10n` block in `app.json` for the 11 non-English locales | The listing copy travels with the app. It is the `apps.autoImprovement.manifest` subtree of `ui/i18n/<locale>.json`, kept equal by a test. |
| Refused clones quarantined by a marker file under `<data home>/quarantined-clones/`, a leaf every agent sandbox masks (`backend/clone_setup.py:487-642`, `sandbox._CREW_HIDDEN_LEAVES`) | One entry per refused clone (the SHA-256 of its path, and why) in the app's sealed record, `ctx.sealed_record` (App Kit level 54): `<data home>/host-exec-grants/auto-improvement.record.json`, which only the gateway writes, with a Security Event Log row on each write, and which every sandbox mounts read-only. Every clone an earlier version made, and the configured one, is set aside once (`clone_setup.retire_legacy_clones`), before clone setup, run start or calibration first decides on reuse, and the record says it ran. Run start and calibration also refuse a marked clone, as setup does | The folder was a private Kiro Crew path, and the sealed record is the public seam for a record an agent must not write. A marker is now readable by sandboxed code but still not writable. The old markers are not read, so the clones they could have refused are retired instead: each is renamed aside (the three newest set-aside copies of a clone are kept), and the next setup clones fresh. Without the seam, with an unreadable record, a record that cannot be written or one with no room left for a marker, every clone is refused; a marker that cannot be written (64 KiB cap included) leaves the clone renamed aside or removed. |
| Disposable clones and worktrees under `AUTO_IMPROVEMENT_SCRATCH`, default `~/.autoimprove-scratch` (`backend/store.py`) | The `scratch` folder of `ctx.data_dir`, or an `AUTO_IMPROVEMENT_SCRATCH` that resolves strictly inside `ctx.data_dir` (`store.scratch_path`, `store.recorded_clone`, `store.lies_in_scratch`). Any other override is refused (`store.ScratchRootRefused`; the setup route answers 400 `scratch_refused`), with no fallback | A child's working directory stays open under the backend SDK's `hide_data_home` mask only when it lies strictly inside the app's own data directory (App Kit level 71), so the gate's test run can keep its worktree while the rest of the data home is hidden. The copies now count against the data directory: an uninstall that does not keep app data deletes them. `~/.autoimprove-scratch` is named once in the log and never read, moved or deleted, since it can hold candidate branches that were never pushed. A recorded clone outside the new root reads as no clone, so the next connect clones fresh; the PR watchers' sweep and cleanup, and the quarantine's set-aside, act on nothing outside it. |
| The gate's test child through `sandbox.sandboxed_spawn_argv` and `sandbox.run_limited`, with the worktree as a visible dir and `write_protected_targets()` masked (`profiles/github_repo/profile.py` `_run`) | `run_sandboxed(mode="strict", cwd=<worktree>, hide_data_home=ctx, extra_hidden_dirs=write_protected_targets_beside(ctx.data_home))` from the backend SDK (`_host.need_sdk`); no visible-dir lift | `hide_data_home` hides every root of the data home except the child's working directory and the four governance ceilings, which stay readable and never writable. The gate runs in the gateway's process (an in-process hook, the run's worker thread or a route), where `hide_data_home=True` names no app, so it passes the context. The old mask hid `~/.kiro` whole, and that folder holds the default data home, which the SDK refuses to hide by an ancestor; `spine/push_policy.write_protected_targets_beside` replaces such a folder with the folders in it, the data home left out, so kiro-cli's agents, hooks, mates and sessions stay hidden. `~/.kiro` is split even when the live data home is elsewhere: the SDK names the ceilings at both default spellings whether or not they exist, so it refuses to hide `~/.kiro` whole in every layout. The default data homes it leaves out are `push_policy.CREW_HOME_PREFIXES`, a copy of `security.crew_home_prefixes()` that `tests/test_gate_data_home_mask.py` holds equal to the pinned host's, so no private name is added. Costs: the target repository's tests can read the four ceilings; the gate creates each write-protected folder missing from `~/.kiro` (`agents`, `hooks`, `mates`, `settings`, and `crew` when the live data home is elsewhere), empty and owner-only and never over a file, before each spawn (`push_policy.make_write_protected_folders`), because the child could otherwise create one with a hook or an agent spec inside; a linked `~/.kiro` is followed at that one level, so the folders are made where it points, and no link below it is followed; each folder is named under its parent's resolved path, the spelling a Seatbelt rule matches; a file or a broken link at one of those folders' names, or a folder that cannot be made, now refuses the gate (`push_policy.WriteProtectedFolderRefused`, naming the path, with no unmasked fallback), where the old mask hid `~/.kiro` whole; a regular file directly in `~/.kiro`, and a folder that is not write-protected made there after the child starts, are no longer hidden; for a worktree, the clone's `.git` it points at is hidden, so a test that runs `git` in it fails; when `src` itself holds the tests only `src` is open, not the repository root beside it. Where no mask can apply the step refuses, except on Windows, which has no sandbox backend and runs it unmasked as before; a Linux or macOS host with no backend that opted into unsandboxed runs now refuses the gate. |
| No `minKiroCrewVersion`, no `license` | `"minKiroCrewVersion": "0.16.0"`, `"license": "Apache-2.0"` | The first Kiro Crew release line whose App Kit level carries every backend SDK name and context seam the app takes (`_host.REQUIRED_SDK_LEVEL`, 71, for `hide_data_home` on `run_sandboxed`) and `permissions.members` (level 36), the grant this manifest declares. The 0.15.x line (level 59) predates `hide_data_home`, and the 0.13.x (level 9) and 0.14.x (level 20) lines predate the grant. The 0.16.0 release, its release candidates included, must be cut from a commit at or after `0c80aef64ec`, the commit that brought level 71. Level 1 (structural route records, `ctx.require_owner`) came with 0.13.0, and a 0.12.x gateway's registry skips every record that is not its own `AppRoute`, so every route would answer 404 there. The licence is the repository's. |
| `AgentRunner`, a `claude -p --dangerously-skip-permissions` subprocess runner beside `SessionAgentRunner`, with its launch and per-tool `auto-improvement-subprocess` audit rows (`spine/agent_runner.py`) and its `stream-json` feed parser (`spine/agent_runner_feed.py`) | Deleted | No path constructs it: the run supervisor and the PR watchers take `SessionAgentRunner` or the member team, or run offline, and never fall back to a subprocess (`backend/runner.py` `_build_runner`, `backend/pr_watchers.py` `_make_runner`). The private names only it used went with it; `platform_compat.kill_process_tree` left the allowlist. |
| The pre-push review read `base_ref...HEAD` itself through the reviewer's `Bash` (`spine/driver_publish.py` `_prepush_review_clean`) | The driver reads the fix commit's own diff with its pinned git (`git diff-tree -p -r --root HEAD`, the credential scan's range), cuts it at 120,000 characters with a notice, and hands it to the Scout fenced as untrusted data under a per-call token; the review may only read and search | `base_ref...HEAD` is empty when `base_ref` is the local branch the commit sits on, so the old review could pass a change it never saw. A review with no shell cannot run git, so the driver reads the diff. A diff the driver cannot read is an unavailable review, which falls back to the build and test signal as before. |
| Loggers named for `kiro_crew.apps.builtins.auto_improvement.*` | `__name__` under the gateway's loader (`_kirocrew_app_auto-improvement.<module>`), plus `kirocrew.app.auto-improvement` for the hooks and the shim | Hook files load into a synthetic package. An operator filter on the old names needs the new ones. |

## Gateway services with no App Kit seam: resolved from the gateway, fail closed

Nothing in `backend/`, `spine/` or `profiles/` but `backend/_host.py` names
`kiro_crew`, and `_host.py` has no `import kiro_crew` statement: every host name goes
through `_host._host_attr` (`importlib`), so a missing one never breaks the load
(`tests/test_no_host_imports.py`). The app uses three seams of App Kit level 1 —
`ctx.require_owner`, `ctx.data_dir` and `ctx.sdk_level` (read with `getattr`, with
`ctx.http_app` and `ctx.health`) — plus `ctx.lifecycle` of level 2 when the gateway has
it, `ctx.data_home` of level 26, `ctx.sealed_record` of level 54 (the clone quarantine
markers), and no `ctx.embed`, because the app embeds nothing.

Everything else it needs is a gateway internal. Where the built-in bound a name at
import, `_host.need` binds the gateway's own object, or, when the gateway has none, a
stand-in that REFUSES every use (calling it, reading an attribute, iterating, entering
it raises `HostCapabilityMissing`, an `ImportError`) and is falsy; a pure constant
falls back to the host's current literal (`_host._LITERALS`, each checked against the
pinned host by `tests/test_host_seams.py`), and an exception class to a
`HostCapabilityMissing` subclass. Where the built-in imported inside a function,
`_host.require` raises `HostCapabilityMissing` there, so the function's own
`try`/`except ImportError` (or `except Exception`) is its fail-closed branch, as it was.
A missing sandbox therefore never becomes an unsandboxed spawn, a missing redactor never
becomes unredacted text, and a missing tool gate never becomes an approved tool call.
`register_routes` reports every missing name through `ctx.health`
(`_host.capability_issues`).

A name the gateway's public backend SDK (`kiro_crew.apps.backend_sdk`) publishes is
taken from that SDK alone, from an SDK at `_host.REQUIRED_SDK_LEVEL` (71, the level of
`hide_data_home` on `run_sandboxed`) or later, and
never as the private name it wraps: `_host.need_sdk(name)` binds it at import, with the
same refusing stand-in as `_host.need` when the gateway lacks it (this interpreter's own
value for `IS_WINDOWS`, and a `HostCapabilityMissing` subclass for `GitHookScanError`,
`SandboxUnavailableError` and `SealedRecordUnreadable`, so an `except` clause naming one still works), and `_host.require_sdk(name)` resolves it at
call time and raises. The binding names are unchanged, so a test that patches the app's
binding still reaches it. Taken that way: `atomic_write`, `read_json_or`,
`replace_with_retry`, `ensure_owner_only_dir` (bound as `ensure_directory`) and
`owner_only_opener_for`, which also opens the run archive's files
in place of `write_text_owner_only_in_home`; `reap_stale_tmp_packs`; `IS_WINDOWS`,
`first_linked_ancestor`, `is_link_or_junction` and `rmtree_force`; `GitHookScanError`
(bound as `ConfigHookScanError`, the same class); `SealedRecordUnreadable`, the
quarantine record's unreadable state; `gitlab_hosts` and
`gitlab_ambient_token_allowed`; `current_process_identity` and `pid_identity_alive`;
`configured_sandbox_mode` and `effective_sandbox_mode`, the run start's strict-or-consent
check; `isolated_python_argv`, the dependency install's pip argv; and `run_sandboxed` and
`SandboxUnavailableError`, the gate's test child and the refusal when its mask cannot apply. The do-not-pollute
snapshot covers the home `ctx.data_home` names (level 26, read through `_host.seam`). The
table below no longer lists any of them.

`git_config_hooks.config_hook_disable_args` stays private, although the SDK publishes
`git_hook_disable_args`. The SDK's listing runs inside the gateway's sandbox, for a git
call run in that sandbox at the same tier and environment, while the app's host-side git
calls run outside it: the listing would read the repository through another view than
the call it guards, and on a host with no sandbox backend every host-side git call the
app makes would be refused, not only the listing. It moves when those calls do. The SDK
names that would change behaviour are not switched yet: `scrub_outbound` for
`security.redact`, `security.redact_and_truncate` and `platform.context.redact_via_context`
adds the blocked-link pass and changes what the tests patch.

The shape every name moves onto is already in `_host.py`. `_host.SDK` is the one host
name the app spells out (every private name is built from it). `_host.sdk(name)`,
`_host.need_sdk(name)` and `_host.require_sdk(name)` read the backend SDK and nothing
else, from an SDK at `REQUIRED_SDK_LEVEL` or later. `_host.seam(name, level=)` reads a context attribute at
the App Kit level that published it, and `_host.SDK_NAMES` lists the SDK names the app
takes. `tests/test_no_host_imports.py` holds the reach to what it is today and lets it
only shrink: every private name handed to `_host` is on a frozen allowlist (107 names
when it landed, 83 now), and a change that stops using one removes it from the list. The reads of the dashboard state and `ctx.http_app`, which are the member session
runtime the crew runner borrows, are pinned the same way.

| Kiro Crew module | Names | Built-in call sites | What it does for the app | Without it | Seam Kiro Crew needs |
|---|---|---|---|---|---|
| `kiro_crew` | `_facade_mirror`, `agent`, `platform_compat` | `profiles/github_repo/profile.py:83` `spine/agent_runner.py:45` `spine/agent_runner.py:772` `spine/driver.py:44` | `_facade_mirror` keeps the `spine.driver` / `spine.agent_runner` facades' patch seams whole; `agent` (the shared agents-spec lock and foreign-spec decision); `platform_compat` (`env_key_allowed`, the measurement environment's allowlist match) | `driver` / `agent_runner` refuse to load (an import-time stand-in that refuses); no agent self-registration; no measurement environment (refused) | `platform_compat` is the module App Kit already names for platform decisions (`docs/app-kit/manifest-reference.md`); the facade mirror is a pure helper an SDK could export; an agent-spec install seam for an app's own agents |
| `kiro_crew.acp` | (the module) | `backend/pr_watchers.py:929` `backend/runner.py:614` | imported for its side effect before the provider factory is built | no agent run (`require_module` raises) | an app-scoped agent-session API (below) |
| `kiro_crew.acp.types` | `EVENT_COMPLETE`, `EVENT_PERMISSION_REQUEST`, `EVENT_TEXT_CHUNK`, `EVENT_TOOL_CALL`, `EVENT_TOOL_CALL_UPDATE`, `STOP_REASON_STALE_RECOVER` | `spine/agent_runner.py:893` | ACP event names the runner switches on | the host's current literals (`_host._LITERALS`) | none: names, not policy |
| `kiro_crew.agent_discovery` | `_read_agent_spec`, `list_agents`, `served_provider_label`, `spec_str` | `spine/crew_runner.py:9` `spine/crew_runner.py:90` | read a member's agent spec and its served provider label | no member run | an app-scoped crew-member runtime |
| `kiro_crew.agent_sdk.kas_floor_wait` | `wait_kas_floor_verdict_blocking` | `spine/agent_runner.py:830` | wait for the gateway's KAS floor verdict before a config load on the runner's own thread | no agent run | part of the agent-session API |
| `kiro_crew.agent_sdk.native_allow_stores` | `home_leaves` | `spine/push_policy.py:300` | each harness's own permission files, which the write-protected mask of the measurement and admission-check children leaves out | no measurement (refused) | a sensitive-path predicate on the context |
| `kiro_crew.agent_spec_format` | `is_agent_spec_name`, `is_markdown_spec`, `spec_stem` | `spine/crew_runner.py:10` | spec-name rules for the crew runner's project-shadow refusal | no member run | part of the crew-member runtime |
| `kiro_crew.apps` | `teardown` | `backend/routes.py:26` | `teardown.register_app_disable_hook` | not used: `on_shutdown` replaces it | none |
| `kiro_crew.apps.manager` | `app_data_dir`, `app_lifecycle_lock`, `is_app_enabled` | `backend/routes.py:27` `backend/store.py:31` | `app_data_dir` (only for the stdio MCP server, which has no context); `app_lifecycle_lock` and `is_app_enabled` (the run-start admission that disable races) only on a gateway below App Kit level 2, bound by `_host.fallback`, which records no gap when they are gone: a level-2 gateway admits through `ctx.lifecycle.admit` | the MCP server has no data root (its tools refuse); with neither `ctx.lifecycle` nor the lock a run start is refused (reported through `ctx.health`) | the data directory as an environment variable for an app's own child processes; the lifecycle read is `ctx.lifecycle` (#32648) |
| `kiro_crew.config` | `KiroCrewConfig` | `backend/crew.py:11` `spine/agent_runner.py:46` `spine/agent_runner_gate.py:24` | `KiroCrewConfig.load()`: the provider factory, the hook config, members | no run, no member, no gate (refused) | part of the agent-session and crew-member APIs |
| `kiro_crew.config.loader` | `_session_work_dir` | `spine/crew_runner.py:11` | `_session_work_dir`, a member session's work directory | no member run | part of the crew-member runtime |
| `kiro_crew.config.paths` | `kiro_agents_dir`, `project_agents_dir` | `spine/agent_runner.py:773` `spine/crew_runner.py:12` | `kiro_agents_dir`, `project_agents_dir` | no agent self-registration; no member run | an agent-spec install seam |
| `kiro_crew.config.resolution` | `DEGRADED_WHOLE_CONFIG` | none in the snapshot: this app binds it at `backend/crew.py:18` | the marker a config load carries when it could not read a whole file, so a recorded member that load lacks is not taken as deleted | the host's current literal (`_host._LITERALS`) | none: a marker, not policy |
| `kiro_crew.config.sections` | `KiroCrewAgentConfig` | `backend/crew.py:12` | `KiroCrewAgentConfig`, the Scout and Engineer member records | no members (refused) | an app-owned crew-member API |
| `kiro_crew.constants` | `DENY_CAUSE_AUDIT_UNAVAILABLE`, `DENY_CAUSE_HOOK_ERROR`, `DENY_CAUSE_POLICY`, `DENY_CAUSE_SURFACE_POLICY` | `spine/agent_runner.py:47` `spine/agent_runner_gate.py:25` | the deny-cause codes the steer notice names | the host's current literals | none: codes, not policy |
| `kiro_crew.crew_avatar_seed` | `default_icon_avatar` | `backend/crew.py:13` | the name-seeded icon a new member is born with | no members | part of the crew-member API |
| `kiro_crew.dashboard.handlers` | `source_providers` | `backend/pr_checks.py:187` | `source_providers.fetch_pull_request{,_checks}`, the gateway's own GitHub client | no PR status (the page shows Unavailable) | a source-provider read API on the context |
| `kiro_crew.dashboard.handlers._shared` | `require_owner_dashboard_request` | `backend/routes.py:28` | `require_owner_dashboard_request` | not used: `ctx.require_owner` (level 1) replaces it | none |
| `kiro_crew.execution_context` | `bind_session_execution`, `member_config_for_id`, `resolve_member_execution` | `backend/crew.py:14` `spine/crew_runner.py:13` | resolve and bind a member's execution identity for its session | no member run | part of the crew-member runtime |
| `kiro_crew.git_config_hooks` | `config_hook_disable_args` | `spine/git_safety.py:77` | disable `hook.<name>.command` config hooks on every host-side git call over an agent-writable tree | no host-side git (every call refuses) | a hook listing for a host-side git call the SDK does not sandbox, or the host-side git calls moved into the sandbox |
| `kiro_crew.history` | `ConversationLog` | `spine/crew_runner.py:14` | `ConversationLog`, a member session's transcript | no member run | part of the crew-member runtime |
| `kiro_crew.hooks` | `HOOK_REPLY`, `HookManager`, `TOOL_DENY`, `hook_gate_kwargs`, `hooks_config_from_config_dict` | `spine/agent_runner.py:53` `spine/agent_runner_gate.py:26` `spine/crew_runner.py:15` | the gateway's PreToolUse `HookManager` and its config, so every tool call the unattended runner approves passes the gateway's own gate | no agent run (a tool call cannot be gated, so none is approved) | a tool-gate API on the context |
| `kiro_crew.json_line` | `parse_json_object_line`, `recover_line_id` | `backend/mcp_server.py:25` | the line-delimited JSON reader contract (stdio MCP server) | no MCP server | none needed: pure, could be restated |
| `kiro_crew.llm_helpers` | `_extract_json_of_type`, `_steer_host_deny` | `spine/agent_discovery.py:58` `spine/agent_runner.py:60` | `_extract_json_of_type` (parse a model's JSON answer) and `_steer_host_deny` (the in-band deny notice) | no discovery parse; no steer (a deny is still a deny) | the steer-notice helper on the agent-session API |
| `kiro_crew.member_workspace` | `AUTO_WORKSPACE`, `provision_member_workspace`, `retire_unpublished_workspace` | `backend/crew.py:15` | provision and retire a member's workspace | no members | part of the crew-member API |
| `kiro_crew.members` | `record_activity` | `spine/crew_runner.py:16` | `record_activity` on the member roster | no member run | part of the crew-member API |
| `kiro_crew.memory_stores` | `persist_member_config`, `provision_member_memory`, `require_member_memory_store`, `retire_unpublished_allocation` | `backend/crew.py:20` | provision, persist and retire a member's private memory store | no members | part of the crew-member API |
| `kiro_crew.permission_floor` | `OUTCOME_PENDING_APPROVAL`, `OUTCOME_REJECTED_TRANSPORT_FLOOR` | `spine/agent_runner.py:61` | the transport-floor outcome codes | the host's current literals | none: codes, not policy |
| `kiro_crew.platform.context` | `redact_log_via_context`, `redact_via_context` | `backend/clone_setup.py:34` `backend/commit.py:24` `backend/pr_watchers.py:62` `profiles/github_repo/pr_recipe.py:46` `profiles/github_repo/profile.py:84` `spine/crew_runner.py:17` `spine/driver.py:45` `spine/driver_commit.py:25` `spine/driver_publish.py:25` `spine/gate.py:36` | `redact_via_context` / `redact_log_via_context`: the active platform context's redaction (enterprise policy on top of the baseline) | every redaction refuses, so the text is withheld | `ctx.scrub` covers the in-gateway hooks; the worker threads and the stdio server need the same scrubber outside a request |
| `kiro_crew.platform.update_governance` | `nested_repo_exec_driver_reason` | `spine/git_safety.py:78` | `nested_repo_exec_driver_reason`: refuse a nested repository's exec drivers | no host-side git (refused) | part of the hardened host-git helper |
| `kiro_crew.platform_compat` | `SIGKILL`, `kill_popen_tree`, `kill_process_group`, `pgroup_exists` | `spine/candidate_admission.py` (kirodotdev/KiroCrew#32301) | `SIGKILL` (a literal), and the admission checker's process-group kill | the literal falls back; the helpers refuse | none: App Kit names `platform_compat` as the module apps route platform decisions through |
| `kiro_crew.sandbox` | `LAUNCHER_EXIT_PREFIXES`, `_LAUNCHER_SCRIPT_SUFFIX`, `_SANDBOX_ARTIFACT_PREFIX`, `popen_limited`, `sandboxed_spawn_argv` | `backend/clone_setup.py:51` `spine/candidate_admission.py:36` (kirodotdev/KiroCrew#32301) | `sandboxed_spawn_argv` and `popen_limited` (the admission-check child in the gateway's OS sandbox), and the launcher's refusal prefixes and file-name affixes; the measurement child moved to the SDK's `run_sandboxed`, so `run_limited` left the list | no child process at all (never an unsandboxed one); the affixes fall back to the host's literals | an app-scoped sandboxed subprocess on the context |
| `kiro_crew.sandbox_spawn` | `scrub_env` | `backend/deps.py:25` | `scrub_env`, the credential scrub of a child's environment | no dependency install (refused) | part of the sandboxed-subprocess seam |
| `kiro_crew.security` | `redact`, `redact_and_truncate`, `redact_credentials`, `redact_exfiltration_urls`, `write_protected_home_paths` | `backend/commit.py:25` `backend/deps.py:26` `backend/mcp_server.py:26` `backend/pr_watchers.py:1615` `backend/routes.py:29` `backend/runner.py:408` `profiles/github_repo/pr_recipe.py:116` `spine/driver_commit.py:110` `spine/push_policy.py:211` `spine/push_policy.py:301` | `redact`, `redact_and_truncate`, `redact_credentials`, `redact_exfiltration_urls`, `write_protected_home_paths` | every redaction refuses and its text is withheld; a push is refused as unscannable; no measurement | `ctx.scrub` in the hooks; a scrubber reachable from the app's own threads and child processes |
| `kiro_crew.security.paths_lists` | `_KIRO_PERMISSION_RULE_LEAVES` | `spine/push_policy.py:304` | the kiro-cli permission-rule leaves on the write tier, which the write-protected mask of the tests and the checker leaves out | nothing is left out: a gateway without the list has none of them on its write tier | part of a sensitive-path predicate on the context |
| `kiro_crew.sel` | `sel` | `backend/mcp_server.py:27` `spine/agent_runner.py:1232` `spine/agent_runner.py:1278` | `sel()`: the Security Event Log rows the built-in wrote for agent approvals and MCP tool calls (the owner-route allows go through `ctx.audit`, below) | the audit write fails, and an approval that requires its row is refused | `ctx.audit` covers in-gateway rows; the stdio server and the runner threads need the same sink |
| `kiro_crew.shared_crew.admission` | `OperationKind` | `spine/crew_runner.py:163` | `OperationKind` for shared-crew turn admission | no member run | part of the crew-member runtime |
| `kiro_crew.shared_crew.turn_gate` | `run_admitted_or_raise` | `spine/crew_runner.py:164` | `run_admitted_or_raise`: a member turn is admitted like every other turn | no member run | part of the crew-member runtime |
| `kiro_crew.subprocess_utf8` | `UTF8_TEXT` | `backend/clone_setup.py:46` `backend/deps.py:27` `backend/pr_watchers.py:64` `profiles/github_repo/pr_recipe.py:47` `spine/agent_discovery.py:60` `spine/agent_runner.py:68` `spine/agent_runner_authoring.py:24` `spine/driver.py:46` `spine/driver_publish.py:26` `spine/gate.py:38` `spine/proposer.py:29` `spine/scope.py:26` | `UTF8_TEXT`, the UTF-8 subprocess keywords | the host's current literal | none: a literal |
| `kiro_crew.user_json` | `loads_user_json` | `backend/crew.py:26` | `loads_user_json`, the BOM-tolerant reader for `crew.json` | no member roster read | none needed: pure |
| `kiro_crew.validation` | `validate_mcp_tool_arguments` | `backend/mcp_server.py:312` | `validate_mcp_tool_arguments` for the stdio server's tool calls | the call is refused | none needed: pure |
| `kiro_crew.workflows.registry` | `_await_owned` | `backend/crew.py:27` `spine/crew_runner.py:18` | `_await_owned`, the gateway's owned-task wait | no member run; startup refuses | none needed: a small asyncio helper |

The redaction and audit rows deserve a note. `ctx.scrub` and `ctx.audit` are App Kit
level-0 seams. The row a route writes when the owner gate allows an action, and the row
for an allowed dependency install, go through `ctx.audit` (`_host.audit`), written by
the gate itself through the same context it asked, off the event loop (`record` queues
the row, but the first write of a process builds the log). The gateway attributes them
to the app itself (caller `app:auto-improvement`, source `app`), names the operation
`auto-improvement.<verb>` with the verb the owner gate was asked about, so an allowed
row and the gate's own denial row share one name, and the requesting principal travels
in `resources` (`owner_route principal=<caller>`, `install_deps principal=<caller>`).
The built-in wrote those rows as the dashboard caller with source `dashboard` and
operation `auto_improvement.<verb>`, so an operator's SEL query on the old names misses
the new rows. These route rows can no longer read as the dashboard's; that is not yet
true of the app as a whole, because the agent runner's approval rows and the stdio MCP
server's rows still go through the private `sel.sel`. A context without `ctx.audit`
writes no row, the action still runs, and `ctx.health` names the gap. Redaction is not
moved: it runs in the run supervisor's worker thread, the PR watchers' threads and the
stdio MCP server's own process, none of which has a context, and one redactor for every
path is what the built-in had. The agent approval rows and the MCP server's rows stay on
`sel()` until those paths get the same sink.

## Remaining gaps

1. **The private names above.** Each is a module a Kiro Crew refactor can move. The
   stand-ins keep that failure closed and reported (`ctx.health`), but the part of the
   app that needs the name stops working until the name is back or a seam replaces it.
   The seams that would retire most of them: an app-scoped sandboxed subprocess, an
   app-owned crew-member and agent-session API with the gateway's tool gate and
   transport floor, a scrubber and an audit sink reachable from an app's own threads
   and child processes, and a public file helper.
2. **The MCP server's own-tool auto-approve after adoption (closed).** Adoption carries
   the app's stdio MCP server (#32637, E10 in
   `docs/system-specs/modules/app-kit-platform.md`): this tree starts it with a bare
   `python3` and `backend/mcp_launch.py`, the shape the gateway anchors to the adopted
   root, with the built-in's server key, its six `autoApprove` tools and no `env`, and
   Kiro Crew's own check accepts it
   (`tests/test_manifest_contract.py::test_adoption_carries_the_server_from_this_tree`).
   kirodotdev/KiroCrew#33088 carries the tool gate's trust in an app's OWN server to an
   adopted record whose execution grant is bound to the pinned repository, so the six
   read-only tools keep running without a prompt after adoption.
3. **Core still names the app.** `apps/builtins/__init__.py:4` (`BUILTIN_NAMES`),
   `security_posture.py:583-612` and `security_posture_sinks_gateway.py:628-738`
   (posture rows naming the built-in's files), `sandbox_leaves.py:174-182` and
   `security/paths_lists.py:263` (the `quarantined-clones` leaf, which this copy no
   longer reads or writes), `sandbox_unavailable.py:824`, `apps/execution.py:109`,
   `skill_runtime/catalog.py:68`, `members_parts/member_activity.py:65`,
   `dashboard/handlers/members_drawer.py:228`, `docs/apps.md:59`, the spec
   `docs/system-specs/modules/auto-improvement.md`, the dashboard's
   `website/src/apps/builtinRegistry.ts:60`, `components/appstore/appManifest.ts:84`,
   `utils/seedReceipt.ts:4`, `api/client/agents.ts:147`, the catalog keys, and the
   ratchet rows in Kiro Crew's tests (`test/spawn_audit_app_spawns.py`,
   `test/link_screen_sites.py:63-70`, `test/test_hooks.py:873-1114`,
   `test/test_transport_permission_floor.py:802`,
   `test/test_reconcile_sandbox_tool_exclusion.py:60`,
   `test/test_agent_spec_hardened_reads.py:1087`,
   `test/test_internal_python_isolation.py:27`, `test/test_link_screen_hold_pin.py:184`,
   `test/windows-expected-failures.txt`, `test/requires-real-symlinks.txt`). They go
   when the built-in does. The member-activity `via` value `auto-improvement` needs a
   generic replacement (an app-declared activity source) before then. The
   `quarantined-clones` leaf needs none: the markers are in `ctx.sealed_record`, so the
   leaf goes with the built-in's copy.
4. **Execution trust.** A built-in's in-gateway Python is exempt from the third-party
   execution gate (`apps/execution.py`, `is_builtin_app`). This copy's hooks load only
   when the operator trusts it (`agent.apps_trusted`, or `agent.apps_allow_third_party`).
   For an existing user, Kiro Crew's adoption writes that grant for this repository; a
   fresh install goes through the normal trust dialog.
5. **Run-start admission (closed on App Kit level 2).** The built-in admitted a run
   under the app's lifecycle lock after reading the enabled flag
   (`backend/routes.py:1493-1513`), so a disable racing the start either sees the app
   off or stops the run it admitted. On a level-2 gateway the app asks
   `ctx.lifecycle.admit` for exactly that, with the supervisor's stop count as its
   check, and touches no private name; a timed-out admission is a retryable `409`
   `app_busy`. Only a gateway below level 2 still goes through
   `apps.manager.app_lifecycle_lock` / `is_app_enabled`
   (`tests/test_run_start_admission.py`).
6. **Agent self-registration (closed).** The built-in wrote its discovery agent's spec
   into the kiro-cli agents directory under the bare name, under the shared agents-spec
   lock. The gateway registers every agent the manifest lists as `<app>--<name>.json`,
   and a second file declaring the same name makes its resolver refuse the name as
   ambiguous, so nothing is written any more: the PR watcher's session runner runs its
   own manifest agent (`agents/pr-fixer.json`) and only asks the gateway's listing
   whether it is registered (`SessionAgentRunner.ensure_agent_registered`). The `agent`
   module and `config.paths.kiro_agents_dir` left the allowlist. A copy an earlier
   version wrote is left where it is.
7. **Styles.** The page keeps the built-in's Tailwind utility class strings. They render
   because the dashboard's stylesheet still carries them while the compiled built-in
   page ships with Kiro Crew.
8. **Store listing localization.** The catalog's publish step does not carry `l10n` yet,
   so a store row that is not installed shows the English fields.
9. **Sidebar icon on a fresh install.** The `Brain` glyph and the `/auto-improvement`
   route are shown only for an adopted record (from Kiro Crew's pin). A fresh install
   lives at `/apps/auto-improvement` with the `iconPath` image.
10. **The session's folder row.** The built-in asked the sidebar to expand the app's
    chat folder after opening a session (`requestSlotFolderOpen`,
    `lib/agentSession.ts:283`). The App Kit's chat launcher opens the session but has no
    such call, so a collapsed `Auto-Improve - <repo>` folder stays collapsed.
11. **Author.** `app.json` keeps `"author": "zedmor"`, the built-in's value.
12. **Opening a session the app just created.** `useChatLauncher().openChat({slotKey})`
    opens `/chat?sid=<key>`, and the dashboard's chat page keeps that `sid` only when
    its own session list already holds the slot. A slot this app created through
    `POST /api/chat/slots` moments earlier reaches that list through the gateway's
    create broadcast, so an immediate open lost the race on the capture gateway: the
    page dropped the `sid` and stayed on the previously active chat. The built-in
    never raced, because it switched the dashboard's store itself (`switchSlot`)
    before navigating. `lib/agentSession.ts` therefore waits a bounded 1.5 s
    (`sessionOpenTiming`) before opening a NEW session; a resumed one opens at once.
    The App Kit gives an app no "the host lists this slot" signal; a launcher that
    fetches an unknown `sid` (or a create call on the SDK that returns once the host
    lists the slot) would remove the wait. **Closed on App Kit level 2** (#32648): that
    host's chat page waits (up to 5 s) for its own list to show a slot the app just
    created before it opens it, so the page opens a new session at once when the host
    exports `APP_SDK_LEVEL >= 2` (`ui/src/hostSdk.ts`, `hostSdkLevel`); the 1.5 s wait
    is kept only below level 2.
13. **A Bot on one of the app's own agents (App Kit level 63, not used yet).** From
    level 63, `ctx.members.create(name, agent=...)` makes a Bot the dashboard's way, on its
    own file, and gives it one of the app's own agents through the Bot editor's Add
    abilities. This app still makes its Scout and Engineer bound to their agent specs
    (`backend/crew.py`, as the built-in does) and runs their turns on that binding
    (`spine/crew_runner.py`), for two reasons. Add abilities carries an agent's `@server`
    selectors and its `excludedTools`, not a list of built-in `tools`, so a Scout made
    that way would run its unattended turns with the worker's default tools instead of
    the list its spec names (the Scout's has no `fs_write`): a wider reach than the
    built-in's.
    And the turns resolve the agent to run from the member's binding, which on such a
    Bot names the Bot's own file. Moving onto it needs the role's tool list carried as
    a restriction, and `ctx.members.run` to take the run controls the worktree loop
    uses (a work directory, unattended approvals, a tool allowlist, a step cap and tool
    events); then `crew.py`'s eight member-provisioning names and the crew runner's
    member-execution names go.
14. **The admission checker's sandbox.** The gate's test child runs through the backend
    SDK's `run_sandboxed` with `hide_data_home`, but the candidate admission checker still
    goes through the private `sandbox.sandboxed_spawn_argv` and `sandbox.popen_limited`
    with `write_protected_targets()`, because it must lead its own process group so that
    the whole group can be stopped when the check ends, and the SDK has no sandboxed
    `Popen` that does that yet. Its request names no clone and its child starts in the
    checker's own directory. Under the default data home the clones now sit inside the
    `~/.kiro` that mask hides, so a checker that went looking for one no longer finds it;
    under a relocated data home nothing changes for it. When the SDK grows
    that spawn the checker moves onto it with `hide_data_home`, and the four private names
    go.
15. **Discovery on the gateway's turn pool (App Kit levels 38, 43, 44).** Discovery's
    read-only turn is an unattended pooled task (`spine/turn_pool.py`,
    `ctx.turns.pool().run(..., unattended=True)`) on the app's own
    `auto-improvement-discovery` agent, whose spec declares exactly `fs_read` and `grep`
    (and `includeMcpJson: false`, without which the gateway reads a spec as approving
    calls itself). The gateway approves a call only when its tool is on the allowlist and
    every path is inside the clone, the task's work dir under `ctx.data_dir/scratch`;
    it refuses the rest without asking and writes the SEL rows. It needs
    `permissions.agentTurns` and `permissions.unattended`, both held on the update that
    adds them, so discovery is refused until the owner approves them on the app's page.
    The engine is the gateway's to judge, by its positive identity
    (`agent_turn_unattended.unasked_tools_refusal`, keyed on `ACP_BACKEND_KAS` and
    `ACP_BACKEND_KIRO`): KAS asks before every read and search, so discovery runs there;
    Kiro CLI does not, so it is refused there, and any other engine is refused as
    unknown, each with its own message. The adoption pin cannot move to a tree that
    declares `permissions.unattended` until Kiro Crew's built-in copy declares it too:
    adoption refuses an unattended grant the copy did not hold
    (`builtin_adoption_checks.widening_refusal`), so `tests/test_manifest_contract.py`
    names the two flags and the new agent as the only difference from that copy.
    The PR watcher's turn is a pooled task too, on its own `auto-improvement-pr-fixer`
    agent, which declares exactly `fs_read`, `grep` and `fs_write`. The shell steps its
    agent used to run are the app's (`backend/pr_watcher_steps.py`): the suite through the
    gate's strict sandboxed runner, the base merge and the commit through the watcher's
    pinned host-side git, and the review threads from the gateway's pull-request read
    (`pr_checks.review_threads`). They run only in the watcher's isolated clone.

## UI

The page is `ui/src/`, ported from `website/src/apps/auto-improvement/` with the same
markup, class strings and behaviour. `npm run build` in `ui/` writes the committed
`ui/dist/index.mjs`; CI rebuilds it and fails on a difference. Every request goes
through the host's scoped client (`useAppApi().raw`, handed to `setTransport` by the
root), so a path outside `permissions.api` is refused in the browser; the backend's
`error` sentence is read back out of the client's refusal. Strings are `t()` over
`ui/i18n/<locale>.json` for all 12 dashboard locales, under the dashboard's own key
paths, plural forms by `Intl.PluralRules`.

| Built-in | Here |
|---|---|
| bare `fetch('/api/apps/auto-improvement/...')` | `ui/src/api.ts` over the scoped client |
| `components/ui` `Badge`, `Btn`, `Card`, `CardTitle`, `Input`, `StatCard`; `components/Clickable` | The same components from `@kirocrew/app-sdk/ui` |
| `components/SimpleSelect` | `Select` from `@kirocrew/app-sdk/ui` (a native `<select>` on an older host, `ui/src/hostSdk.ts`) |
| `hooks/useImeGuard` | `useImeGuard` from `@kirocrew/app-sdk` |
| `components/ErrorNotice` (the clone failure, kirodotdev/KiroCrew#33128) | `ErrorNotice` from `@kirocrew/app-sdk/ui` |
| `Trans` from `react-i18next` (`autoImprovement.currentRepoLine`, kirodotdev/KiroCrew#33344) | `tSlot` in `ui/src/i18n.ts`: the catalog text split on the `<repo/>` tag, with the repository name a component child, never a translated value |
| `i18n/t.i18nT`, `i18n/format.fmtDateFields` | `ui/src/i18n.ts` over the app's own catalogs (`fmtDateFields` reads the host's active locale) |
| `store/chatSlice` `createSlot`, `deleteSlot`, `switchSlot`, `requestSlotFolderOpen` and `api.chatFolders` / `createChatFolder` / `chatSlotDetail` (`lib/agentSession.ts:24-30`) | `ui/src/host/chat.ts`: the same `POST /api/chat/slots`, `DELETE /api/chat/slots/<key>`, `GET /api/chat/slots/<key>?limit=1`, `GET`/`POST /api/chat/folders` over the scoped client; the session is opened with `useChatLauncher().openChat({slotKey})`; no folder expand (gap 10) |
| `chat-core/transport/sendTurn` | `ui/src/host/sendTurn.ts`, the receipt contract restated, over a wire that posts `/api/chat?ws=1` through the scoped client |
| `utils/seedReceipt.settleSeedReceipt`, `utils/thunkError.isMissingSlotError` | `ui/src/host/seedReceipt.ts`, `ui/src/host/chat.ts`, the same rules |
| `utils/ensureChatFolder`, `utils/sha256Hex` | `ui/src/host/ensureChatFolder.ts`, `ui/src/host/sha256Hex.ts`, unchanged |
| `react-router-dom` `useNavigate('/chat')` | the chat launcher navigates; below App Kit level 2, after a bounded wait for a new session (gap 12) |
| `autoImprovement.rulerNotReady`: "The ruler is not calibrated yet, so no improvement cycle will run." | "The ruler is not calibrated yet. It is only used to judge speed-ups; the runs started from this page fix bugs, and the repository's tests judge each fix instead." in all 12 locales. The old sentence was false: a run started from the page is a bug-track run (`track` is not writable through `PUT /config`), which skips the ruler (`spine/driver.py`, `run`), and nothing on the page writes the `ruler.json` the card reads |
| `autoImprovement.intro`: "Measures a repository before it changes it: the metric is calibrated and proved first, ..." | "Fixes bugs in a repository and keeps only what its tests prove ..." in all 12 locales. The old wording described a perf-track run; a run started from the page is a bug-track run, which no ruler gates |

## Tests

`tests/` holds the built-in's own 54 test files and every Kiro Crew test whose subject
is this app; `ui/tests/` the page's. They run offline: Kiro Crew is a pinned test
dependency (`tests/requirements.txt`, one commit of its public source), so the sandbox,
the hook manager, the members, the redactor and the file helpers are the real ones.

| Built-in test | Here | Change |
|---|---|---|
| `src/kiro_crew/apps/builtins/auto_improvement/tests/*` | `tests/`, same names | Module paths are `auto_improvement.*` (the root `conftest.py` registers the app root as that package, as the gateway registers it under its own name). `tests/conftest.py` keeps the built-in's fixtures and adds the floor Kiro Crew's rootdir conftest gave them: the data home pinned per test (`_isolated_kirocrew_home`), `_floor_monkeypatch`, the git maintenance floor, and the host's own `AppContext` bound for every test (`bound_ctx`). |
| `test_disable_stops_run.py`, `test_shutdown_stops_run.py`, `test_run_start_honors_stop.py` | same | The disable and shutdown paths are `hooks.on_shutdown`; the routes are mounted through `tests/harness.py`, which serves `register_routes(ctx)` the way the registry does. |
| `test_finding_detail.py`, `test_metric_design_skill.py`, `test_runner.py` | same | Routes mounted through the harness; the skill's route claim reads the route table. |
| `test/test_ai_backend_routes_coverage.py` | `tests/` | The `_require_enabled` and `app.on_startup` / `on_cleanup` cases become the registry's enabled gate and the three hooks. |
| `test/test_ai_runner_coverage.py` | `tests/` | `test_import_failure_fails_OPEN_for_containers_known_defect` pinned a defect; the port fixes it and the test pins fail-closed. |
| `test/test_ai_agent_discovery_helpers.py` | `tests/` | "The real repository" is this one (a flat layout, `.`); the diag-log test compares before and after, since the floor makes its own directories. |
| `test/test_agent_runner_owner_bindings.py`, `test/test_driver_owner_bindings.py` | `tests/` | The scans read this repository (`tests/app_corpus.py`) instead of `test/source_corpus.py`; a `_host` binding is an import, not a definition; the app-loader probes load this tree. Dropped: `test_leaf_test_scope_derives_this_file_as_a_corpus_gate`, which reads Kiro Crew's `scripts/leaf_test_scope.py`. |
| `test/test_pr_recipe.py` scanner cases | `tests/` | The "no security module" double is the gateway lacking `kiro_crew.security`, as the shim resolves it. |
| Every other `test/test_ai_*`, `test_auto_improvement_*`, `test_bug_*`, `test_spine_json_extraction.py` | `tests/` | Import paths; `from conftest import ...` helpers come from `tests/symlink_capability.py`; Kiro Crew test helpers they import (`facade_mirror_scan.py`, `git_maintenance_helpers.py`, `windows_sim.py`) are copied beside them. |
| The auto-improvement cases of `test/test_owner_gate_round10_misc.py`, `test_git_tree_removal_windows.py`, `test_git_config_hooks.py`, `test_windows_replace_retry_sweep.py`, `test_owner_only_files.py`, `test_sandbox_launcher_refusal.py`, `test_sandbox_launcher_import_hoist.py`, `test_git_tmp_packs.py`, `test_env_allowlist_consolidation.py`, `test_handlers_auto_improvement_deny_notice.py` | `tests/test_deps_install_owner_gate.py`, `test_git_tree_removal_windows.py`, `test_git_safety_config_hooks.py`, `test_store_replace_retry.py`, `test_run_archive_owner_only.py`, `test_launcher_parity.py` (both launcher suites, with `sandbox_launcher_helpers.py`), `test_fetch_timeout_reaps_tmp_packs.py`, `test_measure_env_allowlist.py`, `test_agent_runner_deny_notice.py` | The app's cases only; the core halves stay in Kiro Crew. |
| `src/kiro_crew/apps/builtins/auto_improvement/tests/test_ai_agent_runner_shell_gate.py` (kirodotdev/KiroCrew#30602) | `tests/`, same name | The runner gate's refused and allowed shapes, split out of `test_ai_agent_runner_coverage.py` as in the wheel copy; import path only. |
| (none) | `tests/test_host_seams.py`, `tests/test_no_host_imports.py`, `tests/test_manifest_contract.py` | Every fail-closed path of the shim, the capability report, the owner gate, the data root, the hooks, the MCP launcher; only the shim reaches `kiro_crew`, and its private names and the dashboard-state reads only shrink; manifest parity, the bundle's imports, the hooks loading through the gateway's own module loader and serving a request through its `RouteRegistry`, no hardcoded model id, an adoptable tree, the MCP server accepted by Kiro Crew's own adoption check. |
| (none) | `tests/test_run_start_admission.py` | Run start through `ctx.lifecycle.admit` (admitted, disabled, timed out, the host's real `AppLifecycleSDK`), never the private names on a level-2 gateway; the refusal and the capability report on a gateway with neither. |
| The quarantine-marker cases of `src/kiro_crew/apps/builtins/auto_improvement/tests/test_clone_setup_idempotent.py` | `tests/test_clone_quarantine_record.py` | The markers are entries of the real `ctx.sealed_record` (location, read-only leaf, the Security Event Log row); no context, a gateway below level 54, an unreadable record, a failed write, the 64 KiB cap and a record with no room for another marker each fail closed; the one-time retirement of an earlier version's clones, the configured one included, before clone setup, run start and calibration; and run start and calibration refusing a marked clone. `tests/conftest.py` starts every other test after that retirement. |
| (none) | `tests/test_scratch_root.py` | The clones' root is `<data_dir>/scratch`; an `AUTO_IMPROVEMENT_SCRATCH` that is relative, holds `..`, is the data directory itself, lies outside it, in another app's folder or behind a link out is refused with no fallback; `~/.autoimprove-scratch` is logged once and left as it is; a recorded clone outside the root reads as none; the PR watchers' sweep and cleanup never remove through a link out of the root. |
| (none) | `tests/test_gate_data_home_mask.py` | The gate's spawn through the SDK's real checks with the gateway's chokepoint recorded: a worktree in the scratch folder is the one open folder and the data home is hidden; a repository outside the data home opens none; without the app's context a worktree in the data home is refused; the write-protected folders beside the data home stay hidden; only Windows falls back to an unmasked run; `write_protected_targets_beside`'s walk, links included, and the SDK refusing `~/.kiro` whole under a relocated data home; the missing write-protected folders made empty and owner-only, only where the mask splits, never over a file or through a link below a linked `~/.kiro`, which is followed and its folders hidden by their resolved names; a broken link or a file at a folder's name refusing the gate before any child is prepared, and a link to a folder there hidden by its name; the rows directly in `~/.kiro` pinned to its two folders; the host's own namespace and Seatbelt plans masking each folder under a linked `~/.kiro`; and a real child, through a linked `~/.kiro` too, that cannot plant a file in a folder that was missing. |
| `website/src/apps/auto-improvement/*.test.tsx`, `website/src/test/autoImprovement*.test.ts(x)` | `ui/tests/` | No Redux store or router; requests go through the stub host client (`ui/tests/stubs/`). |
| The auto-improvement halves of `website/src/test/agentSessionFolderResolve.test.ts` and `agentSessionSeedReceipt.test.ts` | `ui/tests/agentSession.test.ts` | Against `ui/src/host/chat.ts`, plus resume. The folder-expand cases are gone with the call (gap 10). |
| (none) | `ui/tests/externalSeams.test.tsx` | The chat endpoints' requests, the refusal mapping, the seed wire, catalog coverage and fallback, the host `Select`. |

Kiro Crew tests that use `auto-improvement` only as a sample app name, slot key or
member source (`test_mate_chat_agent_resolution.py`, `test_mcp_apply.py`,
`test_ws_event_scoping.py`, `test_skill_browser_containment.py`,
`test_legacy_member_session_backfill.py`, `test_skills.py`,
`test_chat_slot_mutes_opened_provenance.py`, `test_mate_config_migration.py`,
`test_runtime_death_is_a_process_event.py`), and `test_kas_cli_floor.py`'s
off-loop-runner case, whose subject is Kiro Crew's KAS floor, stay in Kiro Crew with a
neutral fixture when the built-in leaves.

## What Kiro Crew keeps doing

The release that adds adoption still ships the built-in. A user's built-in record moves
onto this repository at the commit Kiro Crew pins, on the restart after the tree is
fetched and verified; a record that cannot move keeps running the built-in copy,
unchanged. The tree takes backend SDK names at App Kit level 71 (`hide_data_home` on
`run_sandboxed`; `ctx.sealed_record` is level 54) and declares `permissions.members`
(level 36), so its pin row carries `minAppSdkLevel` 71: a gateway below that level keeps
the built-in copy.

## Release handoff: one commit for both pins

The adoption pin and the catalog row must name the same commit, and that commit must be
the ported tree.

1. Call the full 40-hex SHA of this repository's `main` `C` (`git rev-parse HEAD`).
2. In the Kiro Crew pin PR, move the built-in's `app.json` `version` to this tree's (a
   first adoption needs them equal), run
   `python3 scripts/adoption_pin.py compute <this URL> C --min-sdk-level 71` and add the row it prints to
   `src/kiro_crew/apps/adoption-pins.json`; then `python3 scripts/adoption_pin.py verify`.
   Until that row exists the release adopts nothing, and the catalog row must not switch.
3. The KiroCrewApps row for `auto-improvement` switches to `"type": "git"`, this URL,
   `"ref": "C"`. Never a branch name or a placeholder.
4. Check that both files name the same `C`, and that GitHub serves it: in a fresh clone,
   `git fetch origin C` succeeds and `git cat-file -t C` prints `commit`.
5. The catalog PR stays a draft, labelled hold-for-release, until the Kiro Crew release
   that ships adoption and the App Kit level-1 seams is published.

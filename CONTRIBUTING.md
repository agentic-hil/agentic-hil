# Contributing to Agentic HIL

Thanks for helping improve Agentic Hardware-in-the-Loop (Agentic HIL). This project is a local MCP stdio server for safe, structured hardware-in-the-loop access, so changes should keep safety boundaries explicit and easy to audit.

## Development Setup

Use the Python toolchain from the repository root (Python 3.10+):

```bash
python -m pip install -e '.[dev,can,esptool,pyocd]'
ruff check src tests examples
pytest
```

`pyocd` is in that list because part of the suite asks the installed pyOCD what it says: the phrases the `target_type_invalid` classification is matched on are produced by pyOCD's own code rather than quoted, so those tests skip themselves without the library. CI installs the same three extras, and a checkout that installs fewer collects fewer tests.

Names: the Python distribution/install target, CLI command, repository URL, and MCP server name use `agentic-hil`. Python imports, pytest plugin names, fixtures, and Python examples use `agentic_hil`.

### Running the suite on all cores

A bare `pytest` is one process. The same suite across the cores the machine
already has is about five times faster: seven and a half minutes became a minute
and a half on a fourteen-core developer machine.

```bash
pytest -n auto
```

`addopts` deliberately does not carry `-n auto`: a bare `pytest` stays one
process, so a failure can be read without a worker id in front of it, and what
each runner spends on cores stays a command line rather than a property of the
checkout. What `addopts` does carry is `--dist loadgroup`, the scheduler the
grouped tests further down need; without `-n` it starts nothing, so the sentence
above holds.
The hosted jobs in `.github/workflows/ci.yml` pass it, because in one process
the Windows legs sat close enough to the job's time limit that a slow runner
cancelled two runs whose tests were green. `tools/ci_linux.py` and the review
loop container below stay one process by design; their durations and their
limits are their own.

The hosted suite puts pytest's temporary tree under `runner.temp`, outside the
checkout and on the same runner volume used for its other temporary files. A
paired GitHub-hosted diagnostic of seven session/process tests found Windows'
default temp root on C: while `runner.temp` and the checkout were on D:. Across
two samples, the tests took 13.71/13.20 seconds with pytest's default root and
12.43/9.27 seconds with a base under `runner.temp`; atomic writes took
6.191/5.420 versus 4.160/4.246 seconds, and `fsync` took 4.284/3.589 versus
2.578/2.620 seconds for the same 713 calls. These selected tests support a
temp placement improvement, but do not explain the full-suite Windows cost. CI also
uploads a per-test JUnit timing report for each OS/Python leg so future full
runs can compare every testcase, beyond the thirty slowest printed in the log.

The seven-test follow-up kept pytest's base under `runner.temp` on D: in both
conditions, then moved Windows' `TEMP`, `TMP` and `TMPDIR` there for the second
condition. The autouse fixture in `tests/conftest.py` resolves its sandbox
parent from `tempfile.gettempdir()` on Windows, so this moved per-test HOME,
config, state and sandbox I/O from C: to D:. The summed `test_total` durations
were 15.449/15.225 seconds with the default sandbox root and 11.322/11.343
with the D: root. Across 706 atomic writes, recorded `atomic_write_bytes`
time was 4.661/4.555 versus 1.074/1.002 seconds. Across 713 `fsync` calls,
time was 3.500/3.355 versus 0.247/0.200 seconds. Recorded MI stop waits were
4.384/4.367 versus 4.417/4.469 seconds. Overall pytest wall time varied
between 8.71/11.73 and 9.86/9.84 seconds, so the sample supports moving this
selected suite's durable sandbox writes onto the runner temp volume; it does
not claim a full-suite speedup. The paired [diagnostic run](https://github.com/agentic-hil/agentic-hil/actions/runs/36368993253)
records the Windows drive letters and phase timings. POSIX still anchors the
fixture sandbox at `/tmp` and is not redirected by this Windows-specific
measurement.

`AGENTIC_HIL_TEST_TIME_SCALE` multiplies every wall-clock bound the suite takes
through `scaled_time_bound` by one factor, accepted from 1.0 to 100 and left at
1.0 while the variable is unset, so a machine that is busy with something else
widens the allowance for its scheduler in one place instead of loosening one
bound per red run.

Nothing has to be marked to make this safe. Every test already gets its own
HOME, config, state and temporary storage, and its device-lock root, its CAN
broker endpoint and its run records all follow that HOME, so two workers cannot
meet in a configuration, a lock, a socket or a scratch file. On Windows the named
pipe beside each device lock follows it too: a lock root other than the
account's own profile adds a digest of the root to the pipe's name, so a test's
pipes are its own and never the ones a live session on the machine takes. Four
things a new test has to keep true for that to stay so:

- Assert about your own entries, never about a listing of a shared directory.
  The system temp root that holds the sandboxes is the one directory every
  process on the machine shares; the single test that has to look at the whole
  of it plants its fixtures under names carrying its pid and asserts about
  those.
- Take a port by holding it, never by binding and closing. A closed port is a
  number the kernel is free to hand to somebody else, which is what
  `ReservedTcpPort` in `backends/gdbdebug.py` exists to stop.
- Reap what you started by its own handle. A detached run is ended through the
  record its own test wrote, never by sweeping a directory of records.
- Leave the redirect where the fixture put it. `isolated_config_environment`
  installs it on a `MonkeyPatch` of its own, so `monkeypatch.undo()` in a test
  body cannot revert it any more, and a guard wrapped around every test body
  fails that test by name the moment `Path.home()`, a configuration root or a
  state root resolves back onto the operator's real profile. A test that wants a
  home of its own points HOME at `tmp_path`; nothing points it at the machine's.

One thing two tests do share, because it belongs to the machine and not to the
suite: the process table. Step 5 of `install.ps1` reads the whole of it, which
is what it is for, so the test that plants a process named like an agent CLI and
the test that asserts none is running may never run at the same time. A test in
that position gets `@pytest.mark.xdist_group("<why>")`, and the group name lives
in one constant beside the tests that carry it, never as a string repeated on
decorators: two spellings are two groups, and two groups are two workers again.

That marker only pins a group to one worker under `--dist loadgroup`. `-n auto`
is `pytest-xdist`'s own shortcut for `--dist load --tx auto*popen`, and under
plain `load` balancing a named group can still be split across workers, so
`pyproject.toml`'s `addopts` carries `--dist loadgroup` for every caller: a bare
`pytest -n auto`, the hosted legs, `tools/ci_linux.py` and the container
invocation all schedule the same way, and no command line has to remember it.
Do not pass a `--dist` of your own on top; the command line wins over `addopts`
and the marks go back to being inert. The marker is registered by pytest-xdist,
so it needs no entry in `pyproject.toml`. Keep the list of grouped tests short
and give every entry a reason in the group name.

A group keeps one run's tests apart, and a second run of the suite on the same
machine has a scheduler of its own, so every test in the group also asks for the
`process_table_lock` fixture on the test function itself, which holds
`~/.agentic-hil/pytest-process-table.lock` while the test runs. A second run
that reaches one of these tests waits for the first to let go, and one that
waits out the bound fails naming the PID and the test holding the lock; the file
lies in the running account's home, so two accounts on one machine do not share
it.

#### Pip-free checks on Windows

Activate a Windows test environment with the development dependencies installed
and `pip` absent. From the repository root, run the focused pip-free checks.

```powershell
python -m pytest -ra tests/test_bench_tier.py::test_the_question_a_clean_login_is_asked_is_answered_by_the_interpreter_that_runs_it tests/test_check_sbom_lock.py::test_compatible_wheel_with_wrong_hash_fails tests/test_check_sbom_lock.py::test_source_only_pin_requires_a_reasoned_exception tests/test_check_sbom_lock.py::test_split_passes_and_folded_pin_reports_requirement_python_and_remedy tests/test_install_scripts.py::test_an_exact_version_pin_refuses_a_mismatched_copy_in_the_managers_bin_under_powershell tests/test_install_scripts.py::test_step_five_names_the_npm_installed_agent_cli_and_not_the_node_beside_it tests/test_install_scripts.py::test_step_five_says_there_is_nothing_to_restart_when_only_an_unrelated_node_runs tests/test_install_scripts.py::test_the_powershell_anchor_replaces_a_copy_uv_did_not_write_in_its_own_bin tests/test_install_scripts.py::test_the_powershell_first_install_closes_on_the_calm_sentence_and_reports_the_path tests/test_install_scripts.py::test_the_powershell_install_asks_uv_for_the_pythons_the_package_declares tests/test_install_scripts.py::test_the_powershell_install_builds_pyyaml_without_a_compiler tests/test_install_scripts.py::test_the_powershell_install_retries_a_certificate_failure_against_the_system_store tests/test_install_scripts.py::test_the_powershell_installer_accepts_the_equals_spellings_the_shell_installer_accepts tests/test_install_scripts.py::test_the_powershell_installer_installs_refreshes_and_binds_every_flag_spelling_with_the_real_uv tests/test_install_scripts.py::test_the_powershell_pip_route_installs_user_local_and_asks_the_interpreter_where tests/test_install_scripts.py::test_the_powershell_pip_route_reinstalls_a_copy_already_here_by_force tests/test_install_scripts.py::test_the_powershell_refresh_keeps_the_interpreter_the_real_uv_recorded tests/test_install_scripts.py::test_the_powershell_refresh_keeps_the_recorded_extras_and_with_end_to_end tests/test_install_scripts.py::test_the_powershell_refresh_keeps_to_the_preserving_upgrade_over_a_receipt_it_cannot_replay tests/test_install_scripts.py::test_the_powershell_retry_is_refused_when_it_was_told_to_be tests/test_install_scripts.py::test_the_powershell_run_registers_the_agent_through_the_copy_it_installed tests/test_install_scripts.py::test_the_powershell_run_that_moved_nothing_closes_on_the_kept_sentence tests/test_install_scripts.py::test_the_powershell_step_3_says_already_on_your_path_from_the_startup_path tests/test_install_scripts.py::test_the_powershell_step_five_names_the_running_cli_of_the_agent_the_name_stands_for tests/test_install_scripts.py::test_the_powershell_step_four_hands_a_name_that_is_no_agents_to_agent_install_as_it_was_typed tests/test_install_scripts.py::test_the_powershell_step_four_shows_a_refused_agent_name_and_says_agentic_hil_refused_it tests/test_install_scripts.py::test_the_powershell_step_four_still_points_a_failed_agent_install_at_the_report_above tests/test_install_scripts.py::test_the_powershell_step_four_with_no_agent_cli_prints_the_agent_install_line_and_writes_nothing tests/test_process_table_grouping.py::test_two_workers_run_the_whole_group_on_one_of_them
```

The paired runs for [issue #834](https://github.com/agentic-hil/agentic-hil/issues/834)
recorded two passes and 30 skips for this selection without pip. The two
passing tests check the active interpreter's answer about pip and run the
nested two-worker process-table test. The skips report missing pip or its
vendored `distlib`.

### Type check

CI runs mypy over the modules the safety boundary is made of; the list and the
settings are `[tool.mypy]` in `pyproject.toml`. The same check locally, best in a
virtual environment of its own so its pins stay apart from the development ones:

```bash
python -m pip install --require-hashes -r requirements/typecheck.txt
mypy
```

The check is pinned to Linux (`platform = "linux"`), so it answers the same on
every host. A Windows-only call in one of those modules takes a
`# type: ignore[attr-defined]` on its own line.

### Working on Windows

Part of this suite only runs on POSIX, and that part is where the platform bugs
are. Three changes in two days were verified green on Windows and failed on all
four POSIX runners: a test that assumed a debugger was installed, two that wrote
`"nt"` into the shared `os` module and killed pytest itself, and one that
asserted a refusal its own branch had removed. None was visible locally.

If Docker is available, run the Linux job before opening a pull request:

```bash
python tools/ci_linux.py
```

It clones the committed tree into a container and runs the suite there: five to
seven minutes for the whole suite, which is 2700-odd tests in one process by
design, plus the image pull the first time. The count matches the Linux CI job
exactly. Uncommitted work is not covered, so commit first.

One containerised run at a time per machine, and the review loop below is the
other one. Three or four full-suite containers on one Docker daemon starve each
other until a run dies without a pytest summary line, and a loop container is
another container on that daemon, so both tools take the same lock and a second
invocation of either queues behind whoever has it. The notice repeats while it
waits, and it says what it is waiting for as well as who: a suite run is
minutes, a review loop is hours, and that is the difference between queueing and
coming back later. Pass `--no-wait` to refuse instead of queueing.

If you cannot run it, say in the pull request which tests you did not run.

The agent review loop belongs in a container for the same reason and two more:

```bash
python tools/loop_in_container.py --task "..." --max-rounds 3
```

`tools/agent_review_loop.py` drives Claude Code and Codex against this
repository. Run on Windows, the reviewer's test runs die with
`PermissionError: [WinError 5]` on temporary directories a previous round
hardened, and Codex under its own sandbox could not run the suite at all. In a
Linux container both go away, and the container is itself the isolation
boundary, so Codex runs inside it with its sandbox off. The wrapper mounts this
repository read-write (the commits are the product and they land here), hands
the two CLIs their stored logins as individual read-only files, keeps every
temporary directory on the container's own filesystem, and deletes the
container's home afterwards. Every option it does not consume goes to
`agent_review_loop.py` unchanged, except the four that decide what the container
isolates: `--repo`, `--codex-sandbox`, `--review-checkout` and
`--review-checkout-dir`. Those it sets itself and refuses to forward, because
forwarding one is how the isolation stops being the isolation that was measured.
`--codex-arg` still reaches a Codex flag the loop does not model, but not a
payload that decides the same things from inside it (`--cd`, `--sandbox`,
`-c sandbox_mode=…`, and every short or attached spelling of them), because
Codex reads the last one it is given and these arrive after the loop's own.
A stale login is refreshed here before the run, by starting that CLI once, and
the CLI is what settles the verdict: a probe that exits `0` and answers proves
the login works, so the run proceeds even when the stored file still carries the
old expiry, which is printed as one line rather than treated as a reason to
stop. Every refusal on that path carries the probe's exit code, the tail of its
output (redacted against the stored login) and the file's expiry before and
after the run, and it asks you to sign in again only when the CLI itself
reported a spent refresh token or an authentication failure.
Neither agent shares an environment with the other: each gets a virtualenv built
from the committed tree it works in and rebuilt when that tree's
`pyproject.toml` moves, so a round that changes the packaging is reviewed
against the commit that changed it rather than against the one the run started
from. It also refuses a repository that would carry your profile into the
read-write mount, and it exits non-zero when the container's home outlives the
run, since that home is the one place a copy of a login can be. It takes the
same machine-wide lock `tools/ci_linux.py` takes, for as long as its container
is up, and `--no-wait` refuses instead of queueing here too. Its own failures
(no Docker, a refused pre-flight, an interrupted run, a container or volume it
could not remove) all exit `20`, and anything below that is the loop's own code
passed through unchanged. Because a leaked home volume takes the exit status
whatever the review found, the review's own result is also written to stderr as
`review loop exit code: N` whenever the loop ran. Nothing is pushed and no pull
request is opened.

## Pull Requests

- Keep changes focused and describe the user-facing behavior they affect.
- Run `ruff check src tests examples` and `pytest` before opening a pull request, and `mypy` (see [Type check](#type-check)) when the change touches a module listed under `[tool.mypy]`.
- Run `python -m build` and inspect the sdist/wheel when package contents, bundled data files (schemas, templates, skills), or release files change.
- Add or update tests when changing behavior.
- Do not bypass Agentic HIL safety boundaries with raw debugger, flashing, reset, COM-port, or CAN access.
- Keep generated artifacts (`build/`, `dist/`, lockfiles) out of commits unless they are intentionally published source artifacts.
- If README onboarding or demo behavior changes, update the affected examples and docs in the same pull request.
- If a change affects Windows setup, confirm the docs still work for explicit OpenOCD paths and COM ports.
- If a change affects platform-specific behavior, describe which hosts were tested and which remain untested.

## Good First Issues

Good first contributions are usually docs, examples, setup diagnostics, error-message clarity, or tests that do not widen hardware permissions. Label beginner-friendly work with `good first issue` once the expected behavior and validation steps are clear.

## Bug Reports

Use the bug report issue template when possible. Include enough information for someone else to reproduce the setup without guessing:

- Agentic HIL version (`agentic-hil --version`) and installation method (uv, pipx, pip, source).
- Host OS, Python version, and OpenOCD or STM32CubeProgrammer version.
- Board, debug probe, debugger backend, and serial/CAN hardware if relevant.
- Minimal command sequence that triggered the failure.
- Expected behavior and actual behavior.
- Sanitized discovered authoritative config or `AGENTIC_HIL_CONFIG` override, with local paths, usernames, and secrets removed.
- Relevant `.agentic-hil/reports/last-report.json` content.
- Relevant debugger, COM, or CAN `log_path` output, sanitized if needed.
- Whether the failure is reproducible after reconnecting the board and rerunning `agentic-hil doctor`.

## Hardware Safety

Agentic HIL is designed to let agents perform hardware actions through configured, narrow tools. Contributions should preserve these principles:

- Agentic HIL discovers one operator-controlled config outside the repository; `AGENTIC_HIL_CONFIG` may provide an absolute-path override, and mandatory `workspace_root` binds either file to the exact project.
- A generated configuration grants every permission except `allow_raw_debugger_commands` and `allow_mass_erase`; the open default is the owner's decision and the reason the tool is usable without hand-edited YAML, and those two are excepted because the flash interlock refuses `flash_firmware` while either is true and no tool here reads either as permission to do anything, so granting them cost flashing and bought nothing. A generation path that decides that default for itself rather than reading `generated_permissions` is how they came to disagree; there is one source of truth and new paths use it. What must be preserved is the direction, not the closed start: **`project_config_set` may write `false` into a permission and no other value.** A change that carries anything else is refused as `permission_widening_denied`, enforced twice: on the value the request carried, and on the permissions present in the document before against after, which catches a permission that came on whatever the key was called. Both layers are scoped to the agent actor on purpose: the owner's clarification limits the ratchet to the MCP surface, so regeneration (creation, not a permissions write) and CLI paths may write open permissions and must not grow checks against it. A contribution that adds a path by which `project_config_set` can make a permission `true` (a new key model, an actor exemption, an entry created pre-granted) breaks the only invariant left and needs a reviewed design. So does a document or a result that promises the ratchet covers more than that one call.
- Hardware reports and structured errors should stay machine-readable so agents can reason about failures safely.

## Releases

See [docs/release-strategy.md](docs/release-strategy.md). In short: bump the version in every position `python tools/check_version_consistency.py --list` prints (do not work from a list you remember, that is what drifted), let CI pass, then create a GitHub Release with a `vX.Y.Z` tag that exactly matches the package version. The same check runs on every pull request, so a position left behind is red before the release exists; the publish workflow re-runs it with the tag, builds, and publishes to PyPI through trusted publishing.

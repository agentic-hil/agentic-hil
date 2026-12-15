"""Test plan, artifact and tool execution errors."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentic_hil._remedy_constants import (
    DISCOVERY_SCOPE,
    READ_VALIDATION_NEXT_STEP,
    REDACTION_UNAVAILABLE_ERROR,
    TARGET_SUPPORT_URI,
    UNBOUND_DEBUGGER_SCOPE,
    UNNAMED_PROBE_SCOPE,
    WHOLE_PLAN_FIELD,
)

if TYPE_CHECKING:
    from agentic_hil.knowledge import ErrorRemedy as _ErrorRemedy


def operations_remedies(ErrorRemedy: type[_ErrorRemedy]) -> dict[str, _ErrorRemedy]:
    return {
        # Plan validation and execution
        "test_config_invalid": ErrorRemedy(
            meaning=(
                "A test plan was refused before its first step ran, so nothing was locked, opened or driven. The plan is "
                "one document and the authoritative configuration is another, and this refusal is the two disagreeing: "
                "either the plan is not valid against the plan schema, or it is valid and names a device this bench does "
                "not have. `validation_error` says which. `field` there is the dotted path into the plan "
                "(`steps[2].port_id`), `step` the step number the report repeats as `failed_step`, and `next_step` the "
                "one move that fixes this case. A refusal about a name also carries what the configuration does declare, "
                "under `configured_com_ports`, `configured_can_buses` or `configured_debuggers`.\n\n"
                "It is never about a permission. A step the configuration's permissions deny is a valid plan and a bench "
                "that says no, and it is refused as `permission_denied` with the key it is about, on this surface exactly "
                "as over MCP. Nothing here applies to one, and the regeneration named below least of all."
            ),
            remediation=(
                READ_VALIDATION_NEXT_STEP,
                "A step naming a device the configuration does not declare is corrected in the plan: `device:` has to be "
                "one of the names the refusal lists under the `configured_*` key for that kind.",
                "A declared entry with no hardware behind it is filled in rather than argued with. With the board "
                "attached, `project_config_adopt_hardware` fills a declared debugger or COM-port entry's hardware in; "
                "adoption has no CAN half, so a `can_buses` entry's adapter and channel are written by hand.",
                "Only where the section is empty because `agentic-hil init` ran with no bench attached does the file need "
                "writing again: `agentic-hil init --force` from the project root writes it from the project profile and "
                "the hardware it finds. That is the missing-entry case and no other. `--force` replaces the whole file, "
                "every narrowed permission included, so it is a reset rather than a repair, and it is never the way past "
                "a permission: a refusal that names one is `permission_denied` and `{grant_command} <key>` moves that one "
                "key and leaves the rest of the file standing.",
                "A `field` naming a plan key rather than a device is a plan the schema rejects. "
                "`{test_plan_reference}` is what it was validated against; it reads the shipped schema rather than "
                "describing it, so the version that admits a step is in the same table as the step.",
                "Nothing needs recovering. The whole plan is refused at preflight, before the first hardware action, so "
                "no session was opened and no board was driven.",
            ),
            do_not=(
                "Do not add a `com_ports`, `can_buses` or `debuggers` entry just to make a plan load. A plan naming a "
                "device this bench does not have is a plan for another bench, and an entry written to satisfy it is a "
                "stimulus pointed at whatever hardware took that name.",
                "Do not raise the plan's `version:` to reach a step it refuses. The version is what the plan was written "
                "against, and a step that is too new for it is refused by name here rather than failing on an older "
                "install for no stated reason.",
                "Do not reach for `{reopen_command}` because a step was refused. It is the answer to an empty section and "
                "to nothing else: it rewrites the file from hardware discovery, so every narrowed permission, the "
                "baudrate, the `resource_id`, the `state_root` and the artifact roots go with it. A bench somebody "
                "narrowed on purpose is exactly the bench where that costs the most.",
            ),
        ),
        f"test_config_invalid:{WHOLE_PLAN_FIELD}": ErrorRemedy(
            meaning=(
                "The test plan could not be read as a document, so nothing in it was checked and nothing on the bench "
                "was reached: it is not UTF-8 text, it is not valid YAML or JSON, or its root is not a mapping. `summary` "
                "says which. Where the parser could name the place, `line` and `column` locate the fault, counted from 1, "
                "and `backend_error` is the parser's own words for it. A duplicate key is refused here on purpose: a plan "
                "that names the same key twice would be run under whichever value the parser kept, which is not what "
                "anybody wrote."
            ),
            remediation=(
                "Open the plan at the `line` and `column` the refusal names and correct the document there; "
                "`backend_error` says what the parser found. Then run the plan again: nothing needs recovering, because "
                "no session was opened and no board was driven.",
                "A plan that is not UTF-8 was saved in another encoding; save it as UTF-8. A root that is not a mapping "
                "is a file whose top level is a list or a bare value, and a plan is a mapping with `version:` and "
                "`steps:` at the top.",
                "`{test_plan_reference}` shows the shape a plan takes once it parses; the schema is checked only after "
                "this refusal is cleared, so a step or key fault is reported on the next run by its own path.",
            ),
            do_not=(
                "Do not touch the bench configuration for this. Nothing here is about a device, a permission or an "
                "entry: the fault is in the plan's own text, and nothing written to the configuration changes what the "
                "parser reads there.",
            ),
        ),
        "test_config_invalid:workspace_root": ErrorRemedy(
            meaning=(
                "The plan path resolves outside the workspace this configuration binds. `path` is where it resolved to, "
                "symlinks followed, and `workspace_root` is the boundary it has to be inside. The file was never opened: "
                "nothing was parsed, nothing was locked and no hardware was reached, so this says nothing about whether "
                "the plan itself is valid.\n\n"
                "A relative path is resolved against `workspace_root` rather than against the process's working "
                "directory, which is what makes one plan path mean the same thing to the tool, to the command line and to "
                "a detached worker. A path that leaves the root, `..` and a symlink out of it included, is refused here."
            ),
            remediation=(
                "Move the plan inside the workspace root this refusal names under `workspace_root` and run it again by a "
                "path that resolves there; `next_step` names that root. Nothing else about the bench is involved and "
                "nothing needs recovering: the file was not opened.",
            ),
            do_not=(
                "Do not repoint `workspace_root` at the plan. That key is what this configuration authorizes, and widening "
                "it to admit one file admits everything else under the new root to every plan this bench runs.",
            ),
        ),
        "run_already_active": ErrorRemedy(
            meaning=(
                "This owner already holds an open run, and a run declares its devices once, up front. A test plan run through "
                "`test_reactor_run` is a run of its own and takes the devices it names for itself, so it is refused the same way "
                "while this session's `bench_run_start` is open, rather than as `device_busy` against this session's own hold."
            ),
            remediation=(
                "End the open run before declaring another; the devices it declared are released then.",
                "One run per owner is what makes the declared set the complete answer to what this owner may touch.",
                "For a plan, that is `bench_run_stop` and then `test_reactor_run` again; the plan needs no run around it.",
            ),
        ),
        "run_state_unwritable": ErrorRemedy(
            meaning=(
                "The runs directory under `state_root` refused a write, so the run was refused before it took any device. A "
                "run's record is what its handle names: without it nobody can watch the run or ask it to stop by name, and a "
                "detached worker would have run the whole plan behind a start command that reported it never came up. "
                "`runs_directory` names the directory and `errno` says what the operating system answered; nothing was "
                "locked or driven."
            ),
            remediation=(
                "Make the directory named in `runs_directory` writable for the user this command or server runs as, then "
                "start the run again; the retry is safe.",
                "A state root that is unwritable as a whole is refused when the configuration loads, as "
                "`unsafe_configured_path` on `state_root`. This refusal is the runs directory alone, which is usually a "
                "permission or ownership change made after the state root was created, or a disk that is full.",
            ),
            do_not=(
                "Do not delete the coordination state to get past this: the records beside the one that could not be "
                "written belong to runs that may still be going, and the leases and the audit trail under the same root "
                "are what `agentic-hil lease-status` and `agentic-hil recover` read.",
            ),
        ),
        "run_not_found": ErrorRemedy(
            meaning=(
                "This bench has no record under the handle in `run`, so nothing was asked of any run. The handle may be "
                "mistyped, may belong to another bench or another `state_root`, may be older than the 100 newest ended "
                "runs a bench keeps records of, or may be from a start that never published a record."
            ),
            remediation=(
                "Call `test_reactor_status` with no `run`: it lists every handle this bench still has a record of, "
                "newest first.",
                "For a run that ended long ago, its report is still where its result said; `get_last_report` reads the "
                "newest one.",
            ),
            do_not=(
                "Do not take a missing record as proof the run is gone and start the plan again on that basis. Check "
                "`hardware_lease_status` first: a run another bench or root started can still hold these devices.",
            ),
        ),
        "run_state_invalid": ErrorRemedy(
            meaning=(
                "A run record, or the directory that holds them, could not be read, so this bench cannot say what the "
                "run is doing. The run itself is not judged by this: it may be going exactly as asked. "
                "`backend_error` (and `record_error` with `record_path` on a detached start) says why; a record written "
                "by another version of Agentic HIL is refused the same way, with the summary saying so and no "
                "`backend_error`. A stop by name is refused for the same record, because it reads the record first."
            ),
            remediation=(
                "Fix what `backend_error` or `record_error` names (a permission, a full disk, a file held open "
                "elsewhere) and ask again; the retry is safe.",
                "A record from another version is read by the version that started the run; or wait for the run's own "
                "report.",
                "`hardware_lease_status` says whether the run still holds devices while its record cannot be read.",
            ),
            do_not=(
                "Do not delete or rewrite the record. It is the only thing naming that run, and a run whose record is "
                "gone can no longer be watched or stopped by name.",
                "Do not start the plan again on the assumption that the run ended.",
            ),
        ),
        "run_worker_failed": ErrorRemedy(
            meaning=(
                "The detached run's worker process ended before it published a record, so no run exists under the "
                "handle and nothing was locked or driven. `exit_code` is how it ended and `worker_output` is what it "
                "printed."
            ),
            remediation=(
                "Read `worker_output` and `exit_code`: they usually hold the refusal the worker met.",
                "Run the same plan without detaching to get that refusal as a result of its own, fix what it names, then "
                "start again; the retry is safe.",
            ),
            do_not=(
                "Do not restart the detached run unchanged in a loop. The worker will end the same way until the cause "
                "in `worker_output` is fixed.",
                "Do not delete the runs directory to clear this. Other runs' records live there.",
            ),
        ),
        "run_worker_unresponsive": ErrorRemedy(
            meaning=(
                "The detached run's worker did not publish a record within the startup window, and it may still be "
                "alive. A cooperative stop was planted under the handle in `run` before this answer, so a worker that "
                "does come up ends at its first step boundary instead of running the plan. `retry_safe` is false: the "
                "worker's state is unknown, and it may still be taking the devices."
            ),
            remediation=(
                "Ask `test_reactor_status` for this `run` a little later. A worker that came up late shows as stopped; "
                "`run_not_found` means it never registered.",
                "Call `hardware_lease_status` to see whether anything still holds the plan's devices, and start the "
                "plan again only once they are free.",
                "`worker_output` shows how far the worker got.",
            ),
            do_not=(
                "Do not start the plan again at once or in a loop. A late worker and a new one would queue for the same "
                "devices.",
                "Do not delete the planted stop: it is what keeps a late worker from driving the board behind a start "
                "that reported failure.",
            ),
        ),
        "run_worker_gone": ErrorRemedy(
            meaning=(
                "The process that was running this plan is gone and left no orderly end, so there is nobody to stop and "
                "the run has no report and no verdict of its own. The bench is the dead-owner case the coordinator "
                "handles."
            ),
            remediation=(
                "Call `hardware_lease_status`: it reads the dead owner's holds without changing them. "
                "`dead_owner_no_contact` means the run never reached the board and the next hardware call releases the "
                "holds; otherwise the next hardware call inherits them as an incident and names its `quarantine_id`.",
                "With an incident standing, recover it the way `resource_quarantined` describes; then start the plan "
                "again for a verdict.",
            ),
            do_not=(
                "Do not read the missing report as a pass or a failure. The run has no verdict.",
                "Do not delete the run record or the lock files, and do not send another stop; nothing is there to "
                "honour it.",
            ),
        ),
        "run_stopped": ErrorRemedy(
            meaning=(
                "The run ended on a stop request, which may be one somebody asked for by its handle or the stop a "
                "detached start planted after a worker that did not answer in time. It is neither a pass nor a failure "
                "of the firmware. `stopped_after_step` is the last top-level step that ran (0 when the stop came while "
                "the run was still waiting for a device, and then `resource` and `waited_s` say which device and how "
                "long). The steps that ran keep their records. The devices the run opened were closed the way a "
                "passing run closes them, and no recovery ran, because nothing was left unconfirmed."
            ),
            remediation=(
                "Read `stopped_after_step` and `steps` for what did run and what it showed.",
                "Start the plan again for a verdict on the whole plan; the retry is safe.",
                "A stop nobody here asked for came from another caller holding the handle, or from a stop a detached "
                "start planted.",
            ),
            do_not=(
                "Do not count the steps that never ran as passed.",
                "Do not report the plan as failed either: a stopped run has no verdict on the steps it did not reach.",
            ),
        ),
        "job_input_invalid": ErrorRemedy(
            meaning=(
                "A value handed to the bench job queue is not one it can accept, so nothing was queued and nothing ran: "
                "a `submitter_label` that is empty, too long or not printable, a `max_queue_s` that is not a positive "
                "finite number, a plan or artifact file outside the workspace or unreadable, an artifact named by a path "
                "its plan does not name, a job id that is not one submission returned, artifacts provided to a job that "
                "is not awaiting them, a scheduler setting out of range, or a queue snapshot this version cannot read. "
                "`field` names the value when there is one."
            ),
            remediation=(
                "Read `summary` and `field`: they name the value that was refused.",
                "Correct that value and submit again. Nothing was queued, so the retry is safe and takes a new place in "
                "the queue.",
                "For a scheduler setting, correct it where the scheduler is configured and start the scheduler again.",
                "A queue snapshot that does not read is `queue.json` under the job root: move it aside to keep it for "
                "inspection, and the scheduler starts again with an empty queue.",
            ),
            do_not=(
                "Do not move a plan or an artifact outside the workspace to get round a refusal. Both are read from "
                "inside the workspace, and nothing relaxes that.",
                "Do not edit the queue snapshot by hand to repair it.",
            ),
        ),
        "max_queued_jobs_per_user": ErrorRemedy(
            meaning=(
                "This user already has as many jobs waiting or running as `max_queued_jobs_per_user` allows, so the job was "
                "rejected and took no place in the queue. The quota counts the jobs this verified user owns, under whatever "
                "label each was submitted, so a changed `From` does not raise it. A job counts from the moment it is queued "
                "until its attempt has ended, a start that is still coming up included; a job awaiting artifacts does not count."
            ),
            remediation=(
                "Wait for one of your jobs to end, or withdraw one that is no longer wanted, then submit again.",
                "Read the status of your jobs for their places and estimates before choosing which to withdraw.",
            ),
            do_not=(
                "Do not submit under another label to get round the quota. It counts the verified user whose token submitted "
                "the job, so a job under another label counts against the same quota.",
                "Do not resubmit in a loop. A rejected submission keeps no place.",
            ),
        ),
        "plan_runtime_exceeded": ErrorRemedy(
            meaning=(
                "The plan cannot finish within the scheduler's `max_job_runtime_s`. At admission it means the plan's "
                "lower bound, `estimate.lower_bound_s`, is above the cap: its delays, and each repeat at the fewest "
                "iterations its `count` and `duration_s` allow. The job was rejected and took no place in the queue. On "
                "a job that was running it means the attempt ran past the cap and was stopped cooperatively, so its "
                "state is `runtime_exceeded`, its devices were closed the way a passing run closes them, and its run "
                "report says which steps ran."
            ),
            remediation=(
                "Compare `estimate.lower_bound_s` with the cap, then shorten the delays, lower a repeat's `count` or "
                "`duration_s`, or split the plan into jobs that each fit.",
                "For a job stopped at the cap, read its run report for the step it stopped after before submitting a plan "
                "that fits.",
                "If the plan really needs longer, ask the operator to raise `max_job_runtime_s`.",
            ),
            do_not=(
                "Do not resubmit the same plan unchanged. Its lower bound is the same every time.",
                "Do not read a job stopped at the cap as a failure of the firmware. The steps it did not reach have no "
                "verdict.",
            ),
        ),
        "worker_start_failed": ErrorRemedy(
            meaning=(
                "The scheduler could not start a worker for this job's attempt, or the worker ended before it published "
                "a record, so no run exists under `attempt_handle` and the job is in state `start_failed`. That attempt "
                "locked and drove nothing. `summary` carries the reason when the start itself failed: a runs directory "
                "that cannot be written, for example, or an artifact the job was given whose workspace file no longer "
                "holds the bytes that were provided."
            ),
            remediation=(
                "Read `summary`. When a worker did start, its output is kept in the job's `logs` directory.",
                "Fix what it names and submit the plan again. The job's place is not kept, and the retry is safe because "
                "nothing ran.",
                "For an artifact that changed, restore the workspace file to the bytes that were provided, or submit a new "
                "job with the artifact as it now is.",
            ),
            do_not=(
                "Do not delete the runs directory or the job directory to clear this. Other runs and this job's evidence "
                "live there.",
                "Do not resubmit unchanged in a loop. The start fails the same way until its cause is fixed.",
            ),
        ),
        "reactor_exception": ErrorRemedy(
            meaning=(
                "The test reactor raised outside any step, which is a defect in Agentic HIL rather than a verdict on the "
                "firmware. Every containment step was attempted, the report was written with no steps and with "
                "`cleanup` and `cleanup_ok` from the containment, and `exception_type` names what was raised. The run's "
                "own call answers with this failed report, and its handle carries the same error type."
            ),
            remediation=(
                "Read the report (`get_last_report`) for `cleanup` and `cleanup_ok`: they say whether the devices were "
                "closed.",
                "Call `hardware_lease_status` to see whether anything was left held or quarantined, and resolve that "
                "first.",
                "Report the defect with `exception_type` and the report.",
            ),
            do_not=(
                "Do not rerun the plan in a loop. The same defect raises the same way.",
                "Do not trust an older report as this run's. The report path is shared, and the run's own report is "
                "the one written now.",
            ),
        ),
        "interrupted": ErrorRemedy(
            meaning=(
                "The run was interrupted (Ctrl+C or a process exit) before it finished. Every containment step was "
                "attempted and the report was written with no steps and with `cleanup` and `cleanup_ok` from the "
                "containment. The run record behind its handle names this run `interrupted`."
            ),
            remediation=(
                "Read the report (`get_last_report`) for `cleanup` and `cleanup_ok`, then call `hardware_lease_status` "
                "to see whether anything was left held or quarantined.",
                "Start the plan again for a verdict.",
            ),
            do_not=(
                "Do not read the steps that did not run as passed.",
                "Do not delete lock files to free the bench. What the containment could not close is shown by "
                "`hardware_lease_status` and resolves through recovery.",
            ),
        ),
        "junit_xml_requires_synchronous_run": ErrorRemedy(
            meaning=(
                "A JUnit file was asked for beside a detached start. The file is written by the command that waits for "
                "the run's verdict, and a detached start returns before there is one, so the start was refused and no "
                "run began."
            ),
            remediation=(
                "Run the plan without `--detach` when a CI job needs the JUnit file; or detach without `--junit-xml` "
                "and follow the run with `test_reactor_status` and its JSON report.",
            ),
            do_not=(
                "Do not expect the detached worker to write the file later. Nothing writes it for a detached run.",
            ),
        ),
        "junit_xml_write_failed": ErrorRemedy(
            meaning=(
                "The run happened and its JSON report stands; only the JUnit file could not be written to `junit_xml`. "
                "A run that failed on its own keeps its own `error_type`, and the write failure is in `junit_xml_error` "
                "beside it, whose `backend_error` says what the write answered."
            ),
            remediation=(
                "Fix the path or the permission the `backend_error` in `junit_xml_error` names, then run the plan again "
                "with `--junit-xml` if the CI job needs the file.",
            ),
            do_not=(
                "Do not read the missing file as a test failure, or as a pass. The run's verdict is in its JSON report.",
            ),
        ),
        "cleanup_exception": ErrorRemedy(
            meaning=(
                "A cleanup action raised instead of answering: a device's close during a run's cleanup, or the reactor's "
                "or the service's own close after it. `exception_type` and `backend_error` say what was raised; `device` "
                "and `action` on the cleanup entry say which close. What that close left behind is unconfirmed."
            ),
            remediation=(
                "Call `hardware_lease_status`: `owner_active`, `device_holds` and `incident_stands` say whether anything "
                "was left held or quarantined, and an incident resolves the way `resource_quarantined` describes.",
                "Report the defect with `exception_type`, `backend_error`, `device` and `action`.",
            ),
            do_not=(
                "Do not delete lock files or coordination records to free what the close left.",
                "Do not rerun the plan at once. The next run meets the same unconfirmed state.",
            ),
        ),
        "cleanup_failed:test_reactor": ErrorRemedy(
            meaning=(
                "The plan run could not close everything it opened. `cleanup_errors` lists each close that failed, by "
                "`device`, `action` and its `result`. A step that had already failed keeps its own type in "
                "`step_error_type` beside `failed_step`, and a run asked to stop keeps `stopped`; the run's `error_type` "
                "says cleanup because a bench left in an unknown state outranks the verdict. When a device's close "
                "failed, a recovery of the probes the run drove was attempted and `recovery` says how it came out; a "
                "failed close of the reactor or the service after the run brings no `recovery` of its own."
            ),
            remediation=(
                "Read `cleanup_errors` for which device and which close failed, and what it answered.",
                "Read `recovery` where the run has one, then `hardware_lease_status`: with `incident_stands` true, "
                "resolve the incident the way `resource_quarantined` describes before the next run.",
                "Where `failed_step` is set, `step_error_type` is that step's own outcome; judge the firmware by it once "
                "the bench is settled.",
            ),
            do_not=(
                "Do not call `debug_stop_session`, `com_session_stop` or `can_session_stop` from another server to "
                "settle this. The run's sessions belonged to its own service, which has closed, and a retry with no new "
                "evidence leaves an unconfirmed state unconfirmed.",
                "Do not delete coordination records or lock files to free the bench.",
            ),
        ),
        "device_busy:test_reactor": ErrorRemedy(
            meaning=(
                "A device this plan declares is held by another owner for the duration of their run, so the plan ran no "
                "step. The refusal names the holder in `holder` (pid, host, frontend, and the run label when there is "
                "one) and when it took the device in `held_since`. Nothing was touched."
            ),
            remediation=(
                "Read `holder` and wait for that run, or ask its owner to finish. This is not a fault: it is the exclusivity "
                "that replaced the read permission.",
                "A refusal that carries no `holder` is the same hold by an owner whose record does not name it yet: wait for "
                "it the same way, and do not take the missing heartbeat for a hang.",
                "A plan run over MCP does not wait for a held device: `test_reactor_run` refuses at once, so call it again "
                "once the holder's run has ended. An operator who wants the run to wait asks for it bounded, with "
                "`agentic-hil test-reactor --wait-s <seconds>`.",
                "A holder whose `heartbeat_age_s` is large and `holder_heartbeat_stale` is true is hung rather than busy; "
                "the hold is still real, so stop that process rather than deleting anything.",
            ),
            do_not=(
                "Do not delete the lock file, and do not retry in a loop. The hold belongs to a live process; removing it "
                "would let two runs drive one board, which is the failure the mutex exists to prevent.",
            ),
        ),
        "comparator_unmet": ErrorRemedy(
            meaning=(
                "A step read what it was told to read and the value did not satisfy the comparator. This is a verdict "
                "on the firmware or the plan, not a bench fault. The failing step's record (`steps` at `failed_step`, "
                "and inside a repeat block its `iterations`) holds `comparator` and what was seen: `received_tail` and "
                "`bytes_received` for a serial read, `frames_tail` and `frames_read` for a CAN read, `reading` and "
                "`captured_value` (and `masked_value` under a mask) for a symbol."
            ),
            remediation=(
                "Compare what was seen with `comparator`. Zero bytes or zero frames points at the line before the "
                "firmware: wiring, baud rate or bitrate, or a board that did not boot.",
                "Fix the firmware or the plan, whichever is wrong, and run the plan again.",
            ),
            do_not=(
                "Do not loosen the comparator or widen `timeout_s` until it passes without knowing why it failed.",
                "Do not call it a bench fault. The read worked; the value is the finding.",
            ),
        ),
        "symbol_size_mismatch": ErrorRemedy(
            meaning=(
                "A symbol read returned a different size than the plan declared, so the value was not compared. "
                "`expected_size_bytes` is what the plan said and `size_bytes` is what the read returned."
            ),
            remediation=(
                "Compare `expected_size_bytes` with `size_bytes`, then correct the plan or the firmware, whichever "
                "changed.",
            ),
            do_not=(
                "Do not drop `size_bytes` from the plan to get past this. It is the check that the plan and the image "
                "agree on what the symbol is.",
            ),
        ),
        "symbol_width_not_numeric": ErrorRemedy(
            meaning=(
                "A numeric comparator was applied to a symbol that is not a 1, 2, 4 or 8 byte integer "
                "(`integer_widths`), so there was no number to compare and nothing was judged."
            ),
            remediation=(
                "Point the comparator at a scalar the firmware keeps in one of `integer_widths`, or compare the bytes "
                "another way. Declaring `size_bytes` on the step makes the plan check refuse a width like this before "
                "the run starts.",
            ),
            do_not=(
                "Do not treat this as a failed assertion about the firmware. The comparison never happened.",
            ),
        ),
        "defmt_expect_timeout": ErrorRemedy(
            meaning=(
                "A defmt_expect step did not receive a matching decoded frame within `timeout_s`. "
                "`reads` says how many COM reads the step made."
            ),
            remediation=(
                "Examine the step's selectors and received output, and check the ELF source before changing the plan.",
            ),
            do_not=(
                "Do not raise `timeout_s` until the selectors and received output have been examined.",
            ),
        ),
        "uart_expect_timeout": ErrorRemedy(
            meaning=(
                "A serial expect step did not see `expected_text` or `expected_pattern` within `timeout_s`. "
                "`received_tail` is the end of what did arrive (`received_tail_truncated` when more came before it), "
                "and `bytes_received` and `reads` say how much and how often."
            ),
            remediation=(
                "Read `received_tail`: output that is there but different is a firmware or plan finding; fix whichever "
                "is wrong.",
                "Zero `bytes_received` points at the port, the wiring, the baud rate or a board that did not boot.",
            ),
            do_not=(
                "Do not raise `timeout_s` or loosen the pattern until it passes without reading what arrived.",
            ),
        ),
        "unexpected_stop": ErrorRemedy(
            meaning=(
                "The target stopped, but not at the breakpoint the step was waiting for. `stop` is where and why it "
                "stopped and `expected_breakpoint_id` is the one the step named."
            ),
            remediation=(
                "Read `stop`: a fault, a different breakpoint or a halt from outside each say something different about "
                "the firmware or the plan. Fix that and run the plan again.",
            ),
            do_not=(
                "Do not add breakpoints or widen timeouts to get past the stop. Where the target stopped is the "
                "finding.",
            ),
        ),
        "breakpoint_cleanup_failed": ErrorRemedy(
            meaning=(
                "The target stopped, but the breakpoint the step set could not be cleared afterwards, so the step is "
                "not a pass, wherever the target stopped. `breakpoint_cleanup` holds what the clear answered; the run's "
                "`cleanup` shows how the debug session was closed."
            ),
            remediation=(
                "Read `breakpoint_cleanup` for why the clear failed, then `cleanup` and `hardware_lease_status` for the "
                "state the session was closed in.",
                "Run the plan again once the bench is settled.",
            ),
            do_not=(
                "Do not read the step as passed because the target stopped. A breakpoint left in the target changes "
                "what the next run sees.",
            ),
        ),
        "uart_session_not_owned": ErrorRemedy(
            meaning=(
                "The plan closed a serial session it had already closed, or never opened. Nothing was sent to the port "
                "and the session was not touched."
            ),
            remediation=(
                "Fix the order of the plan's open and close steps. A close inside a repeat block runs on every "
                "iteration, so a session opened once outside it is closed by the first and refused by the second.",
                "The run's own cleanup closes whatever it still holds, so nothing is left to close by hand.",
            ),
            do_not=(
                "Do not read this as a fault of the port or the board. It is the plan's order.",
            ),
        ),
        "can_session_not_owned": ErrorRemedy(
            meaning=(
                "The plan closed a CAN session it had already closed, or never opened. Nothing was sent on the bus and "
                "the session was not touched."
            ),
            remediation=(
                "Fix the order of the plan's open and close steps. A close inside a repeat block runs on every "
                "iteration, so a session opened once outside it is closed by the first and refused by the second.",
                "The run's own cleanup closes whatever it still holds, so nothing is left to close by hand.",
            ),
            do_not=(
                "Do not read this as a fault of the adapter, the bus or the board. It is the plan's order.",
            ),
        ),
        "step_exception": ErrorRemedy(
            meaning=(
                "A step raised instead of answering, which is a defect in Agentic HIL rather than a verdict on the "
                "firmware. Whether the step reached the board is unknown, so the run failed at that step and a "
                "recovery of the probes it drove was attempted (`recovery` says how it came out). `exception_type` and "
                "`backend_error` say what was raised."
            ),
            remediation=(
                "Call `hardware_lease_status` and resolve anything left standing.",
                "Report the defect with `exception_type` and `backend_error`, then run the plan again once.",
            ),
            do_not=(
                "Do not count it as a firmware verdict.",
                "Do not rerun the plan in a loop. The same defect raises the same way.",
            ),
        ),
        "preflight_exception": ErrorRemedy(
            meaning=(
                "The check that runs before the first step raised instead of answering, which is a defect in Agentic "
                "HIL. No step ran and nothing was driven. `validation_error` holds `exception_type` and "
                "`backend_error`, with `field` `$` because the check was about the whole plan."
            ),
            remediation=(
                "Report the defect with `exception_type`, `backend_error` and the plan that triggered it.",
            ),
            do_not=(
                "Do not rewrite the plan to dodge it. The plan was not judged, and a plan edited around a defect hides "
                "it from the next run.",
            ),
        ),
        "test_config_not_found": ErrorRemedy(
            meaning=(
                "There is no plan file at `path`, so nothing was parsed, locked or driven. With no path given, the run "
                "looks for `.agentic-hil/testconfig.yaml`, and a relative path is resolved against `workspace_root`, "
                "not against the shell's working directory."
            ),
            remediation=(
                "Pass the plan's path relative to the workspace root, or create the plan at "
                "`.agentic-hil/testconfig.yaml`.",
            ),
            do_not=(
                "Do not repoint `workspace_root` at the plan's directory. That key is what the configuration authorizes.",
            ),
        ),
        "test_config_unreadable": ErrorRemedy(
            meaning=(
                "The plan file at `path` exists but could not be read, so nothing was parsed, locked or driven. "
                "`backend_error` says what the read answered."
            ),
            remediation=(
                "Fix what `backend_error` names (usually a permission or a file another program holds open), then run "
                "the plan again.",
            ),
            do_not=(
                "Do not widen the permissions of the whole workspace to read one file.",
            ),
        ),
        "test_config_schema_invalid": ErrorRemedy(
            meaning=(
                "The plan schema bundled with this installation could not be used (`schema` names it, `schema_error` "
                "says why), so the plan was never checked and nothing ran. The plan is not the problem; the "
                "installation is."
            ),
            remediation=(
                "Repair the installation: `agentic-hil upgrade`, or reinstall Agentic HIL, then check it with "
                "`agentic-hil --version` and run the plan again.",
            ),
            do_not=(
                "Do not edit or loosen the plan to get past this. It was never read against the schema.",
                "Do not edit the schema inside the installation. The next upgrade replaces it, and until then every "
                "plan is checked against a schema nobody shipped.",
            ),
        ),
        "run_report_not_found": ErrorRemedy(
            meaning=(
                "`agentic-hil run-evidence --report` named a file that is not there (`path`), so no evidence was written. "
                "The report it reads is the JSON a test run produced: what `agentic-hil test-reactor --json` printed, "
                "saved to a file, or the run's own report file, which the run's result names in `canonical_report_path`."
            ),
            remediation=(
                "Check `path` against where the run's report actually went. A relative path is read from the directory "
                "`run-evidence` runs in, which in a CI job is not always the one the run step wrote from.",
                "If the run step wrote no file at all, read that step first: a run that never started, or output "
                "redirected to another name, leaves nothing here.",
                "Run `agentic-hil run-evidence` again with the path of the report the run wrote.",
            ),
            do_not=(
                "Do not write a report by hand, or copy one from another run, to give the command something to read. The "
                "evidence would describe a run that did not happen.",
            ),
        ),
        "run_report_unreadable": ErrorRemedy(
            meaning=(
                "The file `agentic-hil run-evidence --report` named (`path`) is there and could not be read as UTF-8 "
                "text, and `backend_error` says why: a permission, or bytes that are not UTF-8. No evidence was written."
            ),
            remediation=(
                "Read `backend_error`. A permission error means the account running `run-evidence` cannot read the file; "
                "give it read access and run the command again.",
                "A decode error means the file is not UTF-8. Windows PowerShell 5.1 writes UTF-16 with `>`: read the "
                "run's own report file (`canonical_report_path` on the run's result) instead, or save the output with "
                "PowerShell 7 or later, whose `>` writes UTF-8.",
                "Run `agentic-hil run-evidence` again.",
            ),
            do_not=(
                "Do not write or edit the report by hand to get past this. The evidence is worth what the run wrote and "
                "nothing more.",
            ),
        ),
        "run_report_invalid": ErrorRemedy(
            meaning=(
                "The file `agentic-hil run-evidence --report` named (`path`) is text and is not a JSON object: it does "
                "not parse as JSON (`backend_error` says where it stopped), or it parses as something other than an "
                "object. No evidence was written. A saved run report is the whole of what `agentic-hil test-reactor "
                "--json` printed to standard output, and nothing else."
            ),
            remediation=(
                "Look at the start of the file. A human-readable result means the run was saved without `--json`; text "
                "before the opening brace means standard error was mixed in, usually by `2>&1`; an empty file means the "
                "run printed nothing, and its own step log says why; a byte order mark at the very start fails the parse "
                "as well.",
                "Save the run's output again with `--json` and standard output alone, or read the run's own report file "
                "(`canonical_report_path` on the run's result) instead.",
                "Run `agentic-hil run-evidence` again.",
            ),
            do_not=(
                "Do not repair the report by hand until it parses. A document assembled to satisfy the parser describes "
                "a run that did not happen, and the evidence is worth what the run wrote and nothing more.",
            ),
        ),
        "audit_failed": ErrorRemedy(
            meaning=(
                "The action ran, but its evidence could not be written: `audit_ok` is false and `audit_error` says "
                "which write failed. A step that drove the board did so; what is missing is the record of it, and the "
                "bench may have been quarantined for it. `classify_last_error` answers the same type for the same case."
            ),
            remediation=(
                "Read `audit_error` and fix the write it names (a permission, a full disk, the audit ledger).",
                "Call `hardware_lease_status`: an incident the missing evidence raised stands until it is resolved the "
                "way `resource_quarantined` describes.",
            ),
            do_not=(
                "Do not run the step again just to get a clean record. The action already happened once, and repeating "
                "it changes the board again.",
            ),
        ),
        "step_failed": ErrorRemedy(
            meaning=(
                "A step's result failed one of the run's success checks without naming an error type of its own. Most "
                "often the call worked but giving its lease back did not (`lease_state`, `cleanup_required`, "
                "`quarantined`), or its `side_effect_status` or `hardware_state` is unknown. The run failed at that "
                "step and a recovery of the probes it drove was attempted (`recovery` says how it came out)."
            ),
            remediation=(
                "Read the step's record at `failed_step`: which success check it failed is in its own fields.",
                "Call `hardware_lease_status` and read the run's `recovery`; resolve anything left standing, then run "
                "the plan again.",
            ),
            do_not=(
                "Do not read a step's `ok: true` as a pass when the run names it `step_failed`. A call that left the "
                "bench in an unknown state is not a pass.",
            ),
        ),
        "invalid_argument": ErrorRemedy(
            meaning=(
                "The call was refused on its arguments alone, before anything was locked, opened, or driven. Nothing was "
                "reached and there is nothing to clean up. What was wrong is in the result rather than here: `field` names "
                "the argument (dotted for a nested one, `$` for the object itself), and `validator` names the rule it "
                "broke where a schema decided it (`type`, `minimum`, `maximum`, `required`, `enum`, "
                "`additionalProperties`, `finite`). `allowed_values` appears when the rule was an enumeration, and `value` "
                "when the refusal came from a configuration or profile document rather than from a tool argument. This "
                "says the request as written is not answerable; it says nothing about whether the device, the probe or the "
                "bus is available."
            ),
            remediation=(
                "Read `field` and `validator` together and repeat the call with that one argument corrected. Validation "
                "stops at the first fault, so a second wrong field is named on the next attempt rather than now.",
                "Take the accepted shape from the tool's own `inputSchema` in `tools/list`, not from a remembered example. "
                "That schema is what the refusal was decided against.",
                "Types are checked as written and never coerced, so a value that means something other than what it would "
                "convert to cannot pass as the converted one: `wait_s: true` and `wait_s: \"5\"` are both refused where "
                "`wait_s: 5` is taken.",
                "When `field` names a configuration or profile key (`com_ports.<name>.baudrate` and the like), the fix is "
                "in the document the refusal names and not in the call. `agentic-hil://reference/config-shape` gives the "
                "expected shape of each key; correct it there, then repeat the call.",
            ),
            do_not=(
                "Do not retry the identical payload. Nothing here is timing or contention, and the same arguments are "
                "refused the same way every time.",
                "Do not drop a refused optional argument and let its default stand unless the default is what was meant. A "
                "wait that is refused and then omitted becomes no wait at all, and the call fails on `device_busy` "
                "instead: the same request failing one layer later for a reason that is not the real one.",
                "Do not read this as a hardware or a permission problem. Nothing was contacted, so there is no state to "
                "recover and no permission to ask the operator for.",
            ),
        ),
        "invalid_argument:keys": ErrorRemedy(
            meaning=(
                "A name given to `agentic-hil grant` or `agentic-hil revoke` is not a permission key of this "
                "configuration. `rejected_keys` lists each one with why, and `permission_keys_here` lists every key the "
                "command accepts, read out of the file as it stands. Nothing was written: the command writes all of its "
                "names or none of them."
            ),
            remediation=(
                "Name one of `permission_keys_here`. A permission is named one at a time and several may be given in one "
                "command; there is no wildcard and no whole-entry form, so what is opened is exactly what was typed.",
                "A key is spelled as the section, the entry and the permission (`debuggers.dut.permissions.allow_flash`); "
                "the shorter `debuggers.dut.allow_flash` is accepted too. The entry names are this bench's own, which is "
                "why the list comes out of this file rather than out of a reference.",
                "`agentic-hil doctor` shows each configured entry with the permissions it grants today, if the question "
                "is what the bench allows rather than how a key is spelled.",
            ),
            do_not=(
                "Do not reach for `{reopen_command}` to make a name valid. It rewrites the whole file from the project "
                "profile, every narrowed permission included, and adds no permission key the schema does not already have.",
            ),
        ),
        "invalid_argument:run": ErrorRemedy(
            meaning=(
                "The value given as a run handle is not one. A handle is the `run` value `test_reactor_run` answered when "
                "the run started: `run-` followed by sixteen hexadecimal digits. `value` carries what was given. Nothing "
                "was reached: no record was read and no run was touched."
            ),
            remediation=(
                "Use the `run` value the start of the run printed, exactly as it was printed.",
                "Called without a handle, `test_reactor_status` lists every run this bench still has a record of, newest "
                "first, with the handle of each; that is where a handle nobody wrote down is found.",
            ),
            do_not=(
                "Do not guess a handle from a report file name or shorten one. The record is looked up by the exact "
                "handle, and a value that does not match the shape is refused before the lookup.",
            ),
        ),
        REDACTION_UNAVAILABLE_ERROR: ErrorRemedy(
            meaning=(
                "Nothing on the bench failed and nothing was refused. The command produced its result, and the step that "
                "replaces secret-named values before a result leaves this process did not hand back a document. Both "
                "sinks depend on that step -- the prose a person reads and the `--json` document alike -- so neither can "
                "publish this result, and this was emitted in place of it by whichever one you asked for. The command "
                "exits nonzero because a result nothing could vouch for is a result that was not delivered."
            ),
            remediation=(
                "Report it, with the command that produced it and `agentic-hil --version`. Redaction answers a document "
                "with a document for every document it is given, so no result's own contents can reach this: what it "
                "names is an installation whose `agentic_hil.redact` is not the one this server ships. `--json` is not a "
                "way around it, because that sink redacts through the same function and fails closed the same way.",
                "Check for a second copy of the package while collecting that: `python -c \"import agentic_hil; "
                "print(agentic_hil.__file__)\"` names the one actually imported, and a user-site install shadowing the "
                "intended one is the way two versions end up in a single process.",
            ),
            do_not=(
                "Do not read this as a hardware, permission or configuration failure. It says nothing about what the "
                "command did or left behind; it says only that the result was not rendered.",
                "Do not reach for another way to print the result, `--json` included. The one thing known about it here "
                "is that nothing has vouched for its secret-named values, which is what both sinks declined to publish.",
            ),
        ),

        # Probe discovery and flashing
        "config_file_not_found:stlink": ErrorRemedy(
            meaning=(
                "STM32CubeProgrammer reported a file it could not open. It is a path this call passed, not a missing "
                "configuration: this workspace has an authoritative configuration, or the call would not have reached the "
                "programmer at all."
            ),
            remediation=(
                "Read `programmer_output` for the name the CLI printed. That is the file it could not open, and it is the "
                "only path this refusal is about.",
                "If it is the firmware, check the `image_path` this call passed. It is resolved under `workspace_root` "
                "before the programmer is started, so a file that was there when the call was accepted and gone when the "
                "programmer opened it (a build that reran, a clean, an artifact written to another directory) reads "
                "exactly like this.",
                "If it is not the firmware, it is a file the programmer went looking for itself: STM32CubeProgrammer reads "
                "device descriptions and external loaders out of its own installation, so a `debuggers.<name>.executable` "
                "copied out of that installation and run on its own reports them missing. Point the key at the installed "
                "programmer rather than at a copy of the binary.",
                "Report the printed path to the operator and ask which file was meant. Nothing about this workspace's "
                "configuration has to change to answer that.",
            ),
            do_not=(
                "Do not write or rewrite the authoritative configuration. `project_config_create` and `agentic-hil init` "
                "answer the other refusal that carries this name, the one about a workspace that has no configuration at "
                "all, and here they would overwrite a working one over a path in an argument.",
                "Do not retry the same path expecting another answer. The programmer looked for that file and did not "
                "find it, and a second attempt reaches the same absent file.",
            ),
        ),
        "target_not_detected:openocd": ErrorRemedy(
            meaning="OpenOCD reached the debug adapter but no target answered on the selected transport.",
            remediation=(
                "Confirm the probe enumerates at all: call debugger_probes_list. On OpenOCD it reads this host's USB "
                "serial inventory, which sees an ST-Link only through the virtual COM port it publishes; a result carrying "
                "`complete: false` found no such ST-Link, but a standalone ST-LINK/V2 with no VCP would not appear there, "
                "so read the id off the probe before concluding it is missing.",
                "Check `debuggers.<name>.target_cfg` names the MCU family on the board. The default `target/stm32f4x.cfg` "
                "covers STM32F4 only.",
                "Check `debuggers.<name>.interface_cfg` matches the probe: `interface/stlink.cfg` for an on-board ST-Link.",
                "Confirm the board is powered from a source the probe can see, and that SB/solder-bridge jumpers for SWD "
                "are populated.",
                "Release the probe from any other session: a second OpenOCD, STM32CubeIDE, or STM32CubeProgrammer holds it "
                "exclusively.",
                "If the running firmware disables SWD or enters a low-power mode, connect while the board is held in reset.",
            ),
        ),
        "target_not_detected:stlink": ErrorRemedy(
            meaning="STM32CubeProgrammer reached the ST-Link but no target answered.",
            remediation=(
                "Confirm the probe enumerates at all: call debugger_probes_list. An empty list means the probe is missing, "
                "not the target.",
                "Check `debuggers.<name>.interface` is the transport that is actually wired: SWD or JTAG. It is passed as "
                "`port=`.",
                "Confirm the board is powered and the ST-Link firmware is current; STM32CubeProgrammer refuses old ST-Link "
                "firmware against newer parts.",
                "Release the probe from any other session (STM32CubeIDE, a second STM32_Programmer_CLI, OpenOCD).",
                "If the running firmware disables SWD or enters a low-power mode, connect while the board is held in reset.",
            ),
        ),
        "target_not_detected:pyocd": ErrorRemedy(
            meaning="pyOCD reached the probe but could not attach to the target.",
            remediation=(
                "Confirm the probe enumerates at all: call debugger_probes_list. An empty list means the probe is missing, "
                "not the target.",
                "Set `debuggers.<name>.target_type` to the MCU part. Without it pyOCD guesses from the probe's board ID and "
                "the guess is wrong for a custom board.",
                "Confirm the value is one this pyOCD resolves; most STM32 parts exist only after a CMSIS pack is installed. "
                "See MCP resource " + TARGET_SUPPORT_URI + ".",
                "Confirm the board is powered and the SWD/JTAG wiring is intact.",
                "Release the probe from any other session (OpenOCD, STM32CubeProgrammer, a second pyOCD).",
            ),
        ),
        "target_state_unconfirmed:openocd": ErrorRemedy(
            meaning=(
                "OpenOCD exited successfully without the tool's own success marker, so its account of this run is "
                "incomplete rather than negative. Which part is missing is in this result and not in this entry: "
                "`operation_result.expected_success_text` lists both markers the backend `echo`es (the stage marker after "
                "`init` and the success marker at the end of the command), and `matched_success_text` names the ones "
                "OpenOCD printed, which may be neither of them or the stage marker alone. Either way the outcome went "
                "unreported, and that is the absence of a verdict rather than a verdict that no target answered: `init` "
                "may have completed, examined the core and halted it. The board's run state is unknown, which is why this "
                "quarantines the bench instead of refusing.\n\n"
                "The success marker is what this branch turns on, and it settles the opposite case too: a run that exits 0 "
                "*with* the marker is a success even when OpenOCD printed a failure-worded line on the way to it, because "
                "OpenOCD stops evaluating its command string at the first command that fails and could not have reached the "
                "`echo` otherwise. Those lines arrive verbatim on the successful result as `backend_warnings`, with the "
                "summary saying how many came along, rather than deciding an outcome the marker already reported."
            ),
            remediation=(
                "Read `quarantine_guidance` in this result first: it names what is confirmed, what is not, and the physical "
                "check to make on the board before anyone signs `agentic-hil recover --confirm-safe-state`.",
                "Read `operation_result` in this result: the markers that did print bound how far the run provably got, and "
                "the stage marker among them means `init` completed and the core was examined.",
                "Read the debugger log at `log_path`. Both markers are `echo`ed by the command string this backend sends, "
                "so whatever OpenOCD printed instead of the missing one is the evidence for how far it actually got.",
                "Confirm `debuggers.<name>.executable` is OpenOCD itself and not a wrapper or launcher script: anything "
                "that discards the child's stdout and stderr produces this result out of a run that worked.",
                "If the log does contain the success marker `matched_success_text` reports as missing, this is a defect in "
                "this backend rather than a fault on the bench. Report it with that log.",
            ),
            do_not=(
                "Do not read this as `target_not_detected`. That is OpenOCD's own report that it reached the adapter and "
                "nothing answered, which places the abort point before the target and is why it is retry-safe; this result "
                "places it nowhere.",
                "Do not try to clear the quarantine with another read. A probe that answers attests the board is "
                "reachable, never that a core this run may have halted is running again.",
            ),
        ),
        "target_state_unconfirmed:stlink": ErrorRemedy(
            meaning=(
                "STM32CubeProgrammer exited successfully without every line that confirms the operation (for a read, the "
                "ST-Link serial number and the device name), so its account of this run is incomplete rather than "
                "negative. Which lines are missing is in this result and not in this entry: "
                "`operation_result.expected_success_text` lists the ones that were looked for and `matched_success_text` "
                "the ones the CLI printed, which may be none of them or only some. A confirmation that stops short is not "
                "a report that no target answered: it leaves the outcome unstated, so this is the absence of a verdict and "
                "the board's run state is unknown. That is why this quarantines the bench instead of refusing."
            ),
            remediation=(
                "Read `quarantine_guidance` in this result first: it names what is confirmed, what is not, and the physical "
                "check to make on the board before anyone signs `agentic-hil recover --confirm-safe-state`.",
                "Read `operation_result` in this result and then the debugger log at `log_path`: `expected_success_text` "
                "lists the lines that were looked for, `matched_success_text` the ones that arrived, and what the CLI "
                "printed in place of the rest is the evidence for how far it got.",
                "Confirm `debuggers.<name>.executable` is STM32_Programmer_CLI itself and not a wrapper that discards its "
                "output. A CLI version that words its confirmation differently produces the same result, and the log is "
                "what tells the two apart.",
            ),
            do_not=(
                "Do not read this as `target_not_detected`. `No STM32 target found` is the CLI's own report that the probe "
                "was opened and nothing answered behind it, which is why that one refuses retry-safe; silence is not that "
                "report.",
                "Do not try to clear the quarantine with another read. A probe that answers attests the board is "
                "reachable, never that a core this run may have halted is running again.",
            ),
        ),
        "adapter_not_found:openocd": ErrorRemedy(
            meaning="OpenOCD could not open a debug adapter.",
            remediation=(
                "Call debugger_probes_list to see what the host enumerates.",
                "Connect the probe. On Linux, install its udev rule and add this user to the group the rule names, then "
                "log in again; on Windows, bind the correct USB driver to it (ST-Link needs the ST driver, not WinUSB, "
                "unless the config selects a WinUSB interface).",
                "Set `debuggers.<name>.probe_id` to the serial number of the intended probe when more than one is attached; "
                "OpenOCD 0.12.0 and newer are passed it as `adapter serial`, older releases as the adapter driver's own "
                "serial command (`hla_serial` for `interface/stlink.cfg`).",
                "Close whatever else holds the probe.",
                "With `backend_error_type` `adapter_access_denied` the probe is attached and this user may not open it: "
                "OpenOCD printed `LIBUSB_ERROR_ACCESS`. Have the operator install the probe's udev rule (OpenOCD ships one "
                "as `60-openocd.rules`) and add this user to the group it gives the device to, plugdev on Debian and "
                "Ubuntu, then log in again so the new group applies.",
            ),
            do_not=(
                "Do not run the server or OpenOCD as root, or through sudo, to get past a refused opening. The debugger "
                "would then run with every right on the host, and the next call as this user fails the same way.",
            ),
        ),
        "adapter_not_found:stlink": ErrorRemedy(
            meaning="STM32CubeProgrammer could not open an ST-Link.",
            remediation=(
                "Call debugger_probes_list to see what the host enumerates.",
                "Set `debuggers.<name>.probe_id` to the ST-Link serial number reported there; it is passed as `sn=`.",
                "Connect the probe, or install the ST-Link USB driver shipped with STM32CubeProgrammer.",
                "Close whatever else holds the probe.",
            ),
        ),
        "adapter_not_found:pyocd": ErrorRemedy(
            meaning="pyOCD could not open a probe, or the configured selector matched none.",
            remediation=(
                "Call debugger_probes_list to see the unique IDs this host enumerates.",
                "Set `debuggers.<name>.probe_id` to a full unique ID. pyOCD matches --uid as a case-insensitive substring, "
                "so a shortened value can select a board you did not name.",
                "Connect the probe, or install the udev rule (Linux) or USB driver (Windows) for it.",
                "Close whatever else holds the probe.",
            ),
        ),
        "adapter_usb_error:stlink": ErrorRemedy(
            meaning=(
                "The in-circuit debugger or programmer enumerates, but its USB link refused STM32CubeProgrammer's tools: "
                "ST-LINK_gdbserver printed `Target USB comms error`, STM32_Programmer_CLI `ST-LINK error (DEV_USB_COMM_ERR)`. "
                "It was recorded after an ST-LINK_gdbserver had been killed while it held the probe's USB itself."
            ),
            remediation=(
                "Call reset_target through an OpenOCD debugger entry for the same probe. In the recorded cycles that gave "
                "the probe back every time (8 of 8), although the reset itself answered `target_not_detected`; it resets "
                "the target, which then runs its firmware.",
                "An OpenOCD probe_target alone does not give it back: after one, ST-LINK_gdbserver answered "
                "`Target unknown error 19` and STM32_Programmer_CLI `ST-LINK error (DEV_TARGET_CMD_ERR)` until the reset.",
                "ST-LINK_gdbserver's own advice is to reconnect the probe's USB cable; that was not measured.",
                "To keep it from coming back, put stlink-server (STM32CubeCLT ships it) on PATH: debug sessions then reach "
                "the probe through it, and in the recorded shared round no session stop left the probe refusing.",
            ),
            do_not=(
                "Retry the same call unchanged: in every recorded cycle (8 of 8) the next server start and the next "
                "STM32_Programmer_CLI call were refused again until the reset.",
            ),
        ),
        "target_command_error:stlink": ErrorRemedy(
            meaning=(
                "STM32CubeProgrammer reported `ST-LINK error (DEV_TARGET_CMD_ERR)`, recorded together with "
                "`Unable to get core ID` after OpenOCD use. This diagnostic does not establish where the call stopped, "
                "so target contact is unproven and an unchanged retry is not declared safe."
            ),
            remediation=(
                "Read `quarantine_guidance` and the current lease state first, and follow the existing recovery constraints.",
                "If this matches the recorded failure after OpenOCD use, call reset_target with mode=run through an "
                "OpenOCD debugger entry for the same probe only when the lease and recovery state permit it.",
                "OpenOCD probe_target alone did not recover the recorded condition: the subsequent "
                "STM32_Programmer_CLI attempts still reported DEV_TARGET_CMD_ERR.",
                "In the eight recorded cycles, the OpenOCD reset returned `target_not_detected`; subsequent ST-Link "
                "CLI detection, session start and session stop succeeded, and the final stop confirmed a safe state.",
                "Confirm recovery from the subsequent operation results and safe-state confirmation, rather than "
                "treating the reset's reported failure as success or assuming the same recovery will work elsewhere.",
                "USB reconnection was not measured as recovery in these cycles.",
            ),
            do_not=(
                "Do not retry the same call unchanged as the demonstrated remedy; the recorded probe-only sequence "
                "did not recover the condition.",
            ),
        ),
        "probe_server_open_failed:stlink": ErrorRemedy(
            meaning=(
                "stlink-server could not open the in-circuit debugger or programmer for the session's GDB server: its log "
                "says `TCPCMD OPEN_DEV FAIL`. ST-LINK_gdbserver words the same start as `Failed to connect to device`, "
                "the line a target that is off gives too, so the session reads stlink-server's log to tell them apart."
            ),
            remediation=(
                "Stop the session, which the refused start keeps for cleanup, and start it again. In the recorded rounds the "
                "next start came up after every such refusal (44 of 44), "
                "with nothing changed on the board.",
                "If it keeps coming back, look for a program that ends or restarts stlink-server while sessions use it. "
                "Ended at once after a session's GDB server was killed, stlink-server left the next start refused in "
                "6 of 40 recorded cycles; ended half a second later, or once it had released the probe's USB, in "
                "0 of 79. Sessions end it the second way.",
            ),
            do_not=(
                "Check the target's power and wiring first: the GDB server's line is the one a target that is off gives, "
                "and in the recorded refusals the next start came up with no change to either.",
            ),
        ),
        "device_access_denied:probe": ErrorRemedy(
            meaning=(
                "This account may not open the probe's USB device for reading and writing. `doctor` asked the kernel, "
                "which applies the node's mode, group and ACL to this process, and opened nothing. The first flash, reset "
                "or probe of the target would be refused as `adapter_not_found` with `backend_error_type: "
                "adapter_access_denied`. The check names the node, its owner, group and mode, whether this account is in "
                "that group in the account database, and whether this login holds it."
            ),
            remediation=(
                "Where `account_in_group` is true and `login_in_group` false, the account joined the group after this "
                "login began: log in again (a new SSH session or desktop login) and nothing else has to change.",
                "Otherwise an administrator adds this account to the group the check names, once (`sudo usermod -aG "
                "<group> <account>`; the probe's udev rule gives it to plugdev on Debian and Ubuntu), and the account "
                "logs in again.",
                "A node owned by root:root means no udev rule applies to the probe: install its rule (OpenOCD's "
                "60-openocd.rules, or the one ST ships with its tools), replug the probe, join the group the rule names "
                "and log in again.",
                "`ls -l` on the node shows its owner, group and mode; run `agentic-hil doctor` again after the change. "
                "TROUBLESHOOTING.md section 6 is the rest of it.",
            ),
            do_not=(
                "Do not run Agentic HIL, OpenOCD or the agent as root to get past this: the refusal is about this "
                "account, and a root process leaves root-owned files in the state root that the account cannot clean up.",
                "Do not chmod the node. udev creates it again at the next replug or boot, and a mode that admits this "
                "account admits every account on the machine.",
            ),
        ),
        "device_access_denied:com_port": ErrorRemedy(
            meaning=(
                "This account may not open the configured serial port's device node for reading and writing. `doctor` "
                "asked the kernel at the node the configured path resolves to, a /dev/serial/by-id link followed to its "
                "tty, and opened nothing. The first serial session on the port would be refused as "
                "`com_port_open_failed`. The check names the node, its owner, group and mode, whether this account is in "
                "that group in the account database, and whether this login holds it."
            ),
            remediation=(
                "Where `account_in_group` is true and `login_in_group` false, the account joined the group after this "
                "login began: log in again (a new SSH session or desktop login) and nothing else has to change.",
                "Otherwise an administrator adds this account to the group the check names, once (`sudo usermod -aG "
                "<group> <account>`; dialout on Debian and Ubuntu, uucp on Arch), and the account logs in again.",
                "A node owned by root:root means no udev rule applies to the adapter: install a udev rule for it, replug "
                "it, join the group the rule names and log in again.",
                "`ls -l` on the node shows its owner, group and mode; run `agentic-hil doctor` again after the change. "
                "TROUBLESHOOTING.md section 11 is the rest of it.",
            ),
            do_not=(
                "Do not run Agentic HIL or the agent as root to get past this: the refusal is about this account, and a "
                "root process leaves root-owned files in the state root that the account cannot clean up.",
                "Do not chmod the node. udev creates it again at the next replug or boot, and a mode that admits this "
                "account admits every account on the machine.",
            ),
        ),
        "probe_inventory_incomplete": ErrorRemedy(
            meaning=(
                "Bootstrap discovery found no probe to bind and cannot say the bench is empty. STM32CubeProgrammer is not "
                "installed, so probes are enumerated from this host's USB serial inventory, which reaches an ST-Link only "
                "through the virtual COM port a V2-1 or a V3 publishes, and that inventory showed no ST-Link at all. A "
                "standalone ST-LINK/V2, or any probe that exposes no VCP, can be attached and never appear there, so this "
                "reading is a blind spot rather than proof that nothing is connected: `adapter_not_found` would be a claim "
                "about hardware this enumeration cannot see. `project_config_create` writes nothing and `agentic-hil init` "
                "writes an unbound placeholder. It is only ever the empty reading: one visible ST-Link is bound and carries "
                "`probe_inventory: incomplete` into the result and the generated file, and two or more are "
                "`ambiguous_hardware`."
            ),
            remediation=(
                "Attach a probe that publishes a virtual COM port and run the discovery again: the one ST-Link this "
                "inventory then shows is bound on its own, with the incomplete count recorded on the entry it writes. "
                "`agentic-hil debugger-probes` and `agentic-hil com-ports` show what this host can currently see.",
                "Where the bench has a probe this inventory cannot reach, name the intended board's serial instead: "
                "`project_config_adopt_hardware` given it as `probe_id` (`--probe-id <serial>` at a shell) binds it, on a "
                "workspace that already has a configuration for adoption to fill.",
                "Or install STM32CubeProgrammer for an authoritative count: its own listing reads the serial off the probe "
                "directly rather than through a virtual COM port, so it sees a VCP-less ST-LINK/V2 the inventory cannot, "
                "then run the generation again.",
            ),
            do_not=(
                "Do not read this as `adapter_not_found` or an absent bench. An empty inventory here is a blind spot, not a "
                "proof that no probe is attached: a VCP-less ST-LINK/V2 could be plugged in right now, so reseating or "
                "re-attaching hardware that is already there is the wrong move.",
                "Do not read it as a rule against binding a single probe. One visible ST-Link is bound off this same "
                "inventory and the incomplete count travels with it; this refusal is about a reading with nothing in it to "
                "bind, and a second probe with no virtual COM port is what `--probe-id` is for.",
            ),
        ),
        "debugger_command_rejected:openocd": ErrorRemedy(
            meaning=(
                "OpenOCD refused a command in its own interpreter and stopped before it opened the debug probe. The named "
                "command either does not exist in this OpenOCD build, or it belongs to the run stage and was reached before "
                "`init`. Nothing was sent to the bench, so the target is exactly as the last call that did reach it left it."
            ),
            remediation=(
                "Read `rejected_commands` in the result: those are the commands OpenOCD would not run.",
                "Check `debuggers.<name>.interface_cfg` and `target_cfg` for a script that uses a run-stage command such as "
                "`reset`, `halt` or `mww` before `init`. OpenOCD registers those only while `init` runs.",
                "Confirm the installed OpenOCD is a release that knows the command: `debugger_info` reports the version.",
                "Retry the call once the cause is fixed. The bench was not driven, so nothing has to be inspected or "
                "recovered first.",
            ),
            do_not=(
                "Do not inspect the hardware or run `agentic-hil recover` for this result. It is a rejected call, not an "
                "unconfirmed target state, and the two must not be treated the same.",
            ),
        ),
        "target_type_invalid:pyocd": ErrorRemedy(
            meaning=(
                "pyOCD does not resolve `debuggers.<name>.target_type`. Most vendor parts are not built into pyOCD; they "
                "come from an installed CMSIS device-family pack."
            ),
            remediation=(
                "Check the spelling against `pyocd list --targets`; the Source column says `builtin` or `pack`.",
                "If the part is not listed, install its pack as a deliberate host setup step: `pyocd pack find <part>` then "
                "`pyocd pack install <target_type>`. The exact commands, with the configured value already substituted, "
                "are in `install_commands` on the result.",
                "Run them yourself. `pyocd pack install` downloads a device-family pack from the vendor index over the "
                "network; Agentic HIL names that command and never runs it.",
                "`agentic-hil doctor` answers the same question before anything is flashed, in "
                "`debuggers.<name>.target_support`.",
                "Re-run the failing tool afterwards. Provenance and where installed packs live: MCP resource "
                + TARGET_SUPPORT_URI
                + ".",
            ),
            do_not=(
                "Do not reconstruct the pack by downloading .pdsc or .pack files by hand. That is a network fetch nobody "
                "reviewed, of content that then sits outside the cache pyOCD reads, and it is what happened the last time "
                "this was undocumented.",
            ),
        ),
        "flash_erase_failed:stlink": ErrorRemedy(
            meaning=(
                "The device refused to erase the flash STM32CubeProgrammer was about to write, and the programmer said so "
                "in its own words: `Error: failed to erase memory`. The whole transcript travels with the result under "
                "`programmer_output`, because the line that names the failed operation is the diagnosis. Nothing was "
                "verified.\n\n"
                "How far the failure can be placed is answered by `erase_abort_point`, read off that same transcript, and "
                "it is a diagnostic reading rather than a safety verdict: a refused erase leaves the flash contents "
                "unconfirmed, so the `debugger_result_unconfirmed` quarantine stands whichever reading fits. "
                "`erase_refused_effect_unconfirmed` means the refusal is there and no line reports a write completing, but "
                "the transcript does not establish that no sector was erased before the refusal, its progress and download "
                "lines are not guaranteed across versions, quiet or piped output and abort paths, and `failed to erase "
                "memory` also covers a protection refusal that can strike after unprotected sectors have already gone. "
                "`flash_change_underway` means a line says a phase had started, so flash is neither the old image nor the "
                "new one. `abort_point_unreadable` means the transcript does not place the failure at all. `evidence_line` "
                "is the line each reading was taken from.\n\n"
                "The measured case on a NUCLEO-F446RE is the first flash after power-up, refused after about 310 ms with "
                "the device correctly identified, while every immediate retry programmed and verified. That pattern is a "
                "core still executing from flash while the programmer connects in hot-plug mode, not a wiring fault: this "
                "used to be reported as `reset_failed` with `reset line wiring issue` among its causes, and the reset line "
                "was never the thing that was wrong."
            ),
            remediation=(
                "Retry the flash once. On the bench this was measured on, a core still executing from flash under hot "
                "plug defeated the erase and every immediate retry programmed and verified, so the retry is the "
                "substantive fix. Nothing has to be recovered first: this is an ordinary `debugger_result_unconfirmed` "
                "incident that owes no gate. When the failed call is a bare `flash_firmware`, its own implicit "
                "single-action run, that incident ends the moment the call ends, in one of two ways the result names. "
                "Where the run's reset into halt and re-probe confirm, its recovery settles the incident and the result "
                "carries `recovery.incident_resolved: true`; where the bench's policy or the probe's grants withhold that "
                "reset, or the reset or the re-probe does not confirm, the incident is stood down and the result carries "
                "`incident_stood_down`. Both endings return `quarantined: false`, the bench is handed back automatically, "
                "and the next flash is simply accepted. When the call ran inside a declared run (`bench_run_start` … "
                "`bench_run_stop`), the run owns the hold, so the failed result stays `quarantined: true` with no "
                "`incident_stood_down`, and the declared run keeps the probe until `bench_run_stop`, whose run teardown "
                "ends the incident in one of the same two ways and names which in its own result. Either way the incident "
                "owes nobody a signature, because it does not stand: `hardware_lease_status` reports "
                "`incident_stands: false`, including inside a declared run whose results still say `quarantined: true`, "
                "and that is what both recovery routes ask first, so `hardware_recover` and "
                "`recover --confirm-safe-state` both answer `nothing_to_recover: true`, and a retry is accepted without a "
                "recovery step rather than being refused with `resource_quarantined`. The signature is owed only for an "
                "incident that stands: a broken audit. It is not a free retry, "
                "though: a refused erase does not prove the flash is untouched, which the result still says, "
                "`cleanup_required` stays true and `cleanup_reasons` still names `debugger_result_unconfirmed`, so the "
                "board holds an indeterminate image until a retry programs and verifies.",
                "Read `programmer_output.stdout` before anything else. It is the programmer's own account of what it "
                "erased, wrote and verified, and it is what says which operation stopped.",
                "Treat the board as holding an indeterminate image whichever reading `erase_abort_point` gave, "
                "`erase_refused_effect_unconfirmed` no less than `flash_change_underway` or `abort_point_unreadable`, "
                "because none of them proves the flash is unchanged. Reflashing is the way through it, not a retry taken "
                "as proof the erase never happened; the reflash needs no recovery step ahead of it, a bare call's "
                "incident has already ended with its call, and a declared run's is one the reflash is allowed to run "
                "under, but read it as writing over an unknown image rather than a clean one.",
                "If the refusal repeats on the retry, ask the device about protection rather than about wiring: read the "
                "option bytes with STM32CubeProgrammer yourself (`-ob displ`) and look for read-out protection, write "
                "protection or PCROP over the sectors the image covers.",
                "The durable fix for a core that defeats the erase is connecting under reset for the flash, so the core is "
                "held in reset while the probe attaches and never runs during the erase. Set "
                "`debuggers.<name>.connect_mode` to `under_reset` (STM32CubeProgrammer's `mode=UR`); `project_config_set` "
                "writes it, because it sits under `allow_config_description_write` and grants nothing the flash did not "
                "already allow. Only `type: stlink` carries it and only `flash_firmware` reads it, so `probe_target`, "
                "`reset_target` and the memory reads keep the connect their own operation decides. It needs the probe's "
                "reset line wired to the target's NRST, which an on-board ST-Link already has and a board wired with "
                "SWDIO, SWCLK and ground alone does not, there the connect fails rather than falls back. A running MCP "
                "server puts the change in force with `project_config_reload_description` or a restart, because "
                "`connect_mode` is a description key it re-reads and not a permission. Until then the retry above is the "
                "workaround, and the plan is the place for that rather than somebody's memory.",
            ),
            do_not=(
                "Do not read this as a reset problem. No reset failed, and re-seating the reset line, changing "
                "`debuggers.<name>.interface` or power-cycling on that theory changes nothing about a refused erase.",
                "Do not grant `allow_mass_erase` to force the erase through. That permission makes this service refuse "
                "flashing outright, it erases the whole device rather than the sectors the image covers, and it answers a "
                "protection refusal by destroying more than the failed operation ever asked for.",
            ),
        ),
        "flash_erase_failed:openocd": ErrorRemedy(
            meaning=(
                "OpenOCD could not erase the flash sectors the image covers, and said so in its own words: `failed erasing "
                "sectors <first> to <last>`. Nothing was written and nothing was verified, and the flash contents are "
                "unconfirmed rather than known-unchanged: the sectors named before the failing one may already be erased.\n\n"
                "This used to be reported as a plain `flash_failed`, whose causes are about a wrong image or a wrong "
                "address and say nothing about an erase. Worse, whenever the transcript carried an unrelated reset line, "
                "and OpenOCD warns on nearly every `reset halt` that it is only resetting the core, the classification "
                "became `reset_failed` and sent the operator to the reset line instead. The rule now reads the line "
                "OpenOCD wrote about the operation that stopped."
            ),
            remediation=(
                "Read `programmer_output.stdout` and `programmer_output.stderr` on the result before anything else. They "
                "are OpenOCD's own account of what it opened, examined and tried to erase, and `failed erasing sectors "
                "<first> to <last>` in them names the sector range, which is what says whether the refusal covers the "
                "whole image or starts partway into it. The log the result names by `log_path` holds the same capture.",
                "Ask the device about protection rather than about wiring. Read the option bytes for read-out protection, "
                "write protection or PCROP over the sectors the range names, with a vendor tool or with OpenOCD's own "
                "`flash info <bank>`, and clear the protection deliberately if that is what it shows.",
                "Check that the flash bank OpenOCD erases by is this device's. It comes from "
                "`debuggers.<name>.target_cfg`, and a configuration written for a near neighbour of this part declares "
                "sector sizes the device refuses at the erase while the connect and the identification both succeeded.",
                "Treat the board as holding an indeterminate image until a flash programs and verifies. A refused erase "
                "does not prove the flash is unchanged, which is why the result says the contents are unconfirmed, and "
                "reflashing is the way through it rather than a retry taken as proof the erase never happened.",
            ),
            do_not=(
                "Do not read this as a reset problem. No reset failed, and re-seating the reset line or changing "
                "`debuggers.<name>.interface_cfg` on that theory changes nothing about a refused erase.",
                "Do not reach for a device unlock command such as `stm32f2x unlock` to force the erase through. Those "
                "answer a protection refusal with a mass erase of the whole part, which destroys more than the failed "
                "operation ever asked for; the same reasoning is why this service refuses to flash at all once "
                "`allow_mass_erase` is granted.",
            ),
        ),
        "flash_erase_failed:pyocd": ErrorRemedy(
            meaning=(
                "pyOCD could not erase a flash sector the image covers, and said so in its own words: `flash erase "
                "sector failure (address <address>; result code <code>)` or another of its `flash erase` lines. Nothing was written and nothing was verified, and the flash contents are unconfirmed "
                "rather than known-unchanged: the sectors before the failing address may already be erased.\n\n"
                "This used to be reported as a plain `flash_failed`, and pyOCD logs `Resetting target` as a matter of "
                "course beside what it is doing, so the same failure with that line in the transcript came back as "
                "`reset_failed`: the failure of an operation that had in fact succeeded. The rule now reads the line "
                "pyOCD wrote about the operation that stopped."
            ),
            remediation=(
                "Read `programmer_output.stdout` and `programmer_output.stderr` on the result before anything else. They "
                "are pyOCD's own account of what it loaded and tried to erase, and the `flash erase` line "
                "in them names the address the device refused, which is what places the failure inside the image. The log "
                "the result names by `log_path` holds the same capture.",
                "Ask the device about protection rather than about wiring. Read the option bytes for read-out protection, "
                "write protection or PCROP over the sector that address falls in, with the vendor's own tool, and clear the "
                "protection deliberately if that is what it shows.",
                "Check that the sector map pyOCD erases by is this device's. It comes from the CMSIS pack behind "
                "`debuggers.<name>.target_type`, so a target type that resolves to a near neighbour of this part erases at "
                "addresses the device refuses while the connect and the identification both succeeded. "
                "`agentic-hil doctor` reports what the configured value resolves to, in "
                "`debuggers.<name>.target_support`.",
                "Treat the board as holding an indeterminate image until a later operation confirms its contents. "
                "This service does not perform or claim a separate flash readback. A refused erase does not prove the flash "
                "is unchanged, which is why the result says the contents are unconfirmed, and reflashing is the way through "
                "it rather than a retry taken as proof the erase never happened.",
            ),
            do_not=(
                "Do not read this as a reset problem. No reset failed, and re-seating the reset line or power-cycling on "
                "that theory changes nothing about a refused erase.",
                "Do not answer it with a chip erase (`pyocd erase --chip` or a `--erase chip` flash). That erases the whole "
                "device rather than the sectors the image covers, and it answers a protection refusal by destroying more "
                "than the failed operation ever asked for; the same reasoning is why this service refuses to flash at all "
                "once `allow_mass_erase` is granted.",
            ),
        ),

        # The three buckets a flash or a read lands in when the tool named no more
        "verify_failed:stlink": ErrorRemedy(
            meaning=(
                "STM32CubeProgrammer wrote the image and then refused to confirm it. The verify is its own step, the `-v` "
                "this backend passes after `-w`, and it read the target's memory back and found it different from the "
                "file. On the legacy verify path the CLI takes for files under 32KB, which it announces as "
                "`File size < 32KB legacy verify will be used`, STM32CubeProgrammer 2.23.0 says so in two lines: "
                "`Error: Data mismatch found at address  <address> (byte = <read> instead of <expected>)`, then "
                "`Error: Download verification failed`. A larger image may take another verify path, whose words have "
                "not been recorded. The whole transcript travels with the result under `programmer_output`.\n\n"
                "The write happened. This is not one of the refusals that promise the target was never touched: the board "
                "holds an image nothing has vouched for, and how much of it is the file that was flashed is exactly what "
                "the failed verify declined to say."
            ),
            remediation=(
                "Read `programmer_output.stdout` before anything else. It is the programmer's own account of what it "
                "erased, wrote and verified. The Data mismatch line carries the address, the byte read back from the "
                "target and the byte the file holds there, in that order. The address places the mismatch inside the "
                "image, which is what separates a write that never landed from one sector that would not take it. Check "
                "the address against the part's memory map too, because an image can place data outside flash, in RAM a "
                "write does change as well as at locations that are read-only. Only a read-only location, such as the "
                "Cortex-M CPUID register at 0xE000ED00 where this failure was recorded, means the write could not take "
                "effect there at all.",
                "If the mismatch is at or near the start of the image, ask whether the core was running while the "
                "programmer wrote. STM32CubeProgrammer connects hot plug here unless it is told otherwise, and a core "
                "executing out of the flash being written corrupts the write rather than refusing it. Setting "
                "`debuggers.<name>.connect_mode` to `under_reset` (the CLI's `mode=UR`) holds the core in reset for the "
                "flash; `project_config_set` writes it, it needs the probe's reset line wired to the target's NRST, and a "
                "running server takes it up with `project_config_reload_description` or a restart.",
                "If the same addresses fail on every attempt, ask the device about protection rather than about the image. "
                "Read the option bytes with STM32CubeProgrammer yourself (`-ob displ`) and look for write protection, PCROP "
                "or a read-out protection level over the sectors the image covers: a protected sector that takes the write "
                "and keeps its old contents reads back as precisely this mismatch.",
                "If neither fits, check that the artifact is the one meant for this part, and that a `.bin` is being "
                "written at the address it was linked for. `debuggers.<name>.flash_address` is where a raw binary goes, and "
                "one written at the wrong base differs from the file from its first sector on.",
                "Treat the board as holding an indeterminate image until a flash programs and verifies. A refused verify "
                "does not say how much of the write landed, so reflashing is the way through it rather than a retry taken "
                "as proof that nothing changed.",
            ),
            do_not=(
                "Do not report the firmware as flashed because the download step printed its own success. The verify is the "
                "step that says the board holds this image, and it is the one that failed.",
                "Do not grant `allow_mass_erase` to force the image through. That permission makes this service refuse "
                "flashing outright, and it answers a question about one address by erasing the whole device.",
            ),
        ),
        "flash_failed:stlink": ErrorRemedy(
            meaning=(
                "The backend read a failed download or another failure line in STM32CubeProgrammer's transcript. "
                "This entry also covers a CLI exit 0 without `Download verified successfully` "
                "(`backend_error_type: flash_unconfirmed`, with `operation_result`). The whole transcript travels with "
                "the result under `programmer_output`.\n\n"
                "Two failed downloads were recorded, and both ended in the same two lines, `Error: failed to download  "
                "Sector[0]` and then `Error: failed to download the File`. One was an image, or a `.bin` written at its "
                "configured address, that lay outside the part's flash: a raw binary based past the end of a "
                "NUCLEO-F446RE's flash, recorded under reset. The other was a core executing out of the flash being "
                "written while the programmer connected hot plug: on a NUCLEO-H533RE whose previous firmware was running "
                "from flash, the first flash of a valid image failed this way and the immediate retry of the same call "
                "programmed and verified. Those words alone do not tell the two causes apart.\n\n"
                "Nothing is confirmed about the flash. Both recordings printed `Download in Progress` before their errors, "
                "a line this programmer prints once the erase for the segment is behind it, and on the NUCLEO-H533RE that "
                "erase covered sectors [0 1]. Where the transcript carries that line, the board may hold a partially erased "
                "or partially written image rather than either the old one or the new one; where it does not, the "
                "transcript does not place the failure, and the image is no more confirmed for that."
            ),
            remediation=(
                "Read `programmer_output.stdout` before anything else; it says which lines STM32CubeProgrammer printed. If "
                "it ends in the two recorded `Error: failed to download` lines, those are the same for both recorded "
                "causes, so what separates them is the banner and the header above them: `Connect mode:` says how the "
                "programmer attached, `NVM size` how much flash the part reports, and `Address` and `Size` under `Memory "
                "Programming` where the image was to go and how large it is. The log the result names by `log_path` holds "
                "the command line the backend ran, the address after the file for a `.bin` included.",
                "Check that the image fits the part's flash before anything else is tried. The flash begins at the part's "
                "flash base, 0x08000000 on both recorded parts, and is `NVM size` long, so `Address` plus `Size` has to end "
                "inside it. An ELF carries its own load address, and a wrong one is a linker script written for another "
                "part. A raw `.bin` is written at `debuggers.<name>.flash_address`, the value the `Address` line and the "
                "logged command line show; `project_config_set` does not write that key, so report the wrong value and the "
                "right one to the operator, whose edit of the configuration it is. If the image does not fit, a retry "
                "cannot fix it and neither can another connect mode: the out-of-range recording was already made under "
                "reset.",
                "For `flash_unconfirmed`, read `operation_result` for the expected and matched confirmation lines. "
                "Check that `debuggers.<name>.executable` launches the STM32CubeProgrammer CLI directly without a wrapper.",
                "Read `quarantined` on the flash result and `incident_stands` from `hardware_lease_status`. "
                "If `incident_stands` is true, follow `quarantine_guidance` and stop. If `incident_stands` is false, "
                "the image fits and the banner reads `Connect mode: Hot Plug`, retry the flash once with nothing changed. "
                "This is not a free retry (`retry_safe` is false). If the retry is refused with `resource_quarantined`, "
                "follow `quarantine_guidance` and stop there.",
                "If the image fits and the download failed under hot plug, you can set `debuggers.<name>.connect_mode` "
                "to `under_reset` (STM32CubeProgrammer's `mode=UR`) through `project_config_set` under "
                "`allow_config_description_write`. This requires the probe's reset line wired to the target's NRST. "
                "Apply the setting with `project_config_reload_description` or a server restart. "
                "`under_reset` was measured for the erase refusal. `under_reset` was not measured for this H533 download failure. "
                "On a NUCLEO-H533RE running the watchdog reproducer, the first flash failed under hot plug in 6 of 6 jobs. "
                "With the same plan and images, the first flash programmed and verified under `under_reset` in 5 of 5 jobs. "
                "Only `flash_firmware` reads `connect_mode`. The recorded reset steps connected in `NORMAL` mode, "
                "and the memory reads used `HOTPLUG` without issuing a reset. "
                "`RCC_RSR` read immediately after those flashes showed `PINRSTF` alone (`0x04000000`), confirming that "
                "the on-board ST-LINK drove NRST on that board. These results cover one board, one ST-LINK firmware "
                "and one STM32CubeProgrammer version. The firmware running before the original H533 download failure "
                "is unknown and the cause of that failure is not established.",
                "If the image fits and the flash fails the same way once more, look past the two recorded causes as well "
                "as at them: a hot-plug failure may simply have happened twice, and one recorded success on the next "
                "attempt does not rule that out. Ask the device what it refuses rather than guessing: read the option "
                "bytes with STM32CubeProgrammer yourself (`-ob displ`) and look for write protection or a read-out "
                "protection level over the sectors the image covers. That is a further question, not a recorded cause of "
                "these words.",
                "Treat the board as holding an indeterminate image until a flash programs and verifies, whatever the "
                "transcript shows. If `Download in Progress` appears in it, the segment's sectors may already be erased or "
                "partly written; if it does not, nothing in the transcript says they were left alone. A reflash writes over "
                "an unknown image rather than a clean one.",
            ),
            do_not=(
                "Do not take the `Error:` lines, or one retry that succeeded, as having identified the cause. Both recorded "
                "causes printed the same words, and a retry that programs says the image fits, not which of the two "
                "stopped the first attempt.",
                "Do not read this as a reset problem. The banner's `Reset mode` line describes the connect rather than a "
                "failure, and re-seating the reset line or power-cycling on that theory changes nothing about a stopped "
                "download.",
                "Do not grant `allow_mass_erase` to force the image through. That permission makes this service refuse "
                "flashing outright, and it answers a question about an address or a running core by erasing the whole "
                "device.",
            ),
        ),
        "verify_failed:pyocd": ErrorRemedy(
            meaning=(
                "The captured pyOCD output reports a failed verify. pyOCD does not verify here: the flash this backend "
                "runs reports `verify: false`, and pyOCD 0.45.1's flash prints no verify line of its own, so the words "
                "come from whatever ran it. No recorded pyOCD run reaches this entry; it is kept as a guard for a "
                "transcript that carries such a line anyway. This service does not independently read "
                "flash back, so the transcript alone does not establish what pyOCD compared or how much of the image "
                "reached the device. Treat the image as indeterminate and keep the full transcript under `programmer_output`."
            ),
            remediation=(
                "Read `programmer_output.stdout` and `programmer_output.stderr` before anything else, and the log the "
                "result names by `log_path`. Find the line that reports the verify and read the lines "
                "before it to see what pyOCD reported about the erase, program and target connection.",
                "Check that `debuggers.<name>.target_type` names this device. The CMSIS pack supplies pyOCD's target "
                "memory map and flash algorithm; a near neighbour can select the wrong address or page size. "
                "`agentic-hil doctor` reports the resolved target support, and MCP resource " + TARGET_SUPPORT_URI + " "
                "describes how to check it.",
                "Check the probe and link if the transcript points to a communication problem. `debugger_probes_list` "
                "reports which probe this host can enumerate, while the transcript shows whether the target connection "
                "failed before the reported verify line.",
                "Treat the board as holding an indeterminate image until a later operation confirms its contents. "
                "This service does not perform or claim a separate flash readback.",
            ),
            do_not=(
                "Do not read this as a refused erase. pyOCD names an erase it could not perform in its own words and this "
                "service classifies that as `flash_erase_failed`; inspect the captured output to see which operation it "
                "describes.",
                "Do not answer it with a chip erase (`pyocd erase --chip` or a `--erase chip` flash). That erases the whole "
                "device rather than the sectors the image covers, and the same reasoning is why this service refuses to "
                "flash at all once `allow_mass_erase` is granted.",
            ),
        ),
        "flash_failed:pyocd": ErrorRemedy(
            meaning=(
                "pyOCD's flash reported a failure other than an erase it named. The run is "
                "`pyocd flash --no-reset` over the artifact this call passed, with the configured target and probe on the "
                "command line. The whole transcript "
                "travels with the result under `programmer_output`.\n\n"
                "Nothing is confirmed about how much of the image reached the flash, so the board holds an indeterminate "
                "image rather than either the old one or the new one."
            ),
            remediation=(
                "Read `programmer_output.stdout` and `programmer_output.stderr` before anything else, and the log the "
                "result names by `log_path`. They are pyOCD's own account of the run, and the line before the failure is "
                "what places it: the probe opening, the connect, the image being loaded, or the programming itself.",
                "Check the image is one for this part and this address. `pyocd flash` takes the load address out of an ELF "
                "or a hex file, and out of `debuggers.<name>.flash_address` for a raw `.bin`, so a binary written at the "
                "wrong base fails the moment the address falls outside a region the target describes.",
                "Check `debuggers.<name>.target_type` names this device. pyOCD gets the memory map and the flash algorithm "
                "from the CMSIS pack behind that value, so a value that resolves to a near neighbour of this part programs "
                "at addresses and page sizes the device does not have. `agentic-hil doctor` reports what the configured "
                "value resolves to, in `debuggers.<name>.target_support`; provenance is in MCP resource "
                + TARGET_SUPPORT_URI
                + ".",
                "If the run fails part-way rather than at the first sector, put pyOCD's own clock option to it yourself. "
                "This server passes the target and the probe and no clock of its own, so the link runs at pyOCD's default "
                "of 1 MHz: `pyocd flash --target <target_type> --frequency 100k` against the same board says whether a "
                "slower SWD clock carries the image. Report what that run answered rather than changing the bench on the "
                "strength of it.",
                "Treat the board as holding an indeterminate image until a later operation confirms its contents. "
                "This service does not perform or claim a separate flash readback, so read a reflash as writing over an "
                "unknown image rather than a clean one.",
            ),
            do_not=(
                "Do not reach for `--erase chip` or `pyocd erase --chip` to get the image through. That erases the whole "
                "device rather than the sectors the image covers, and it answers a question about an address or a pack by "
                "destroying everything else on the part; the same reasoning is why this service refuses to flash at all "
                "once `allow_mass_erase` is granted.",
                "Do not read this as a failed reset. `--no-reset` is on the command this backend runs, so no reset was "
                "attempted in it, and a post-flash reset that fails is reported as `reset_failed` with the flash already "
                "committed.",
            ),
        ),
        "flash_failed:openocd": ErrorRemedy(
            meaning=(
                "OpenOCD's `program` command did not finish the flash, and the failure is neither an erase it named nor a "
                "verify mismatch. This backend runs `init`, then `program` over the image with `verify`, and `reset` too "
                "when the call asked for one; a run that reported a failure stopped somewhere inside that command, with "
                "`** Programming Failed **` as OpenOCD's own line for it. The whole transcript travels with the result "
                "under `programmer_output`.\n\n"
                "How far it got is not claimed. `program` stops at the first step that fails, so the board holds an "
                "indeterminate image rather than either the old one or the new one."
            ),
            remediation=(
                "Read `programmer_output.stdout` and `programmer_output.stderr` before anything else, and the log the "
                "result names by `log_path`. They are OpenOCD's own account of what it opened, examined and wrote, and the "
                "line before `** Programming Failed **` is what places the failure.",
                "Read the line as the write failing. `program` prints `** Programming Failed **` only when its "
                "`flash write_image erase` step fails, after `init` and `reset init` succeeded and before any read-back "
                "(a failed read-back is `** Verify Failed **`, which is `verify_failed`), so the error lines just before "
                "it are that step's own account of what stopped it.",
                "Read the flash bank OpenOCD was working from. `flash info <bank>` names the driver, the base address and "
                "the sector map it chose, and a bank whose base or size is not this device's fails at the first write "
                "outside it while the connect and the examine both succeeded.",
                "Check `debuggers.<name>.target_cfg` is this part's script and not a near neighbour's. The bank comes from "
                "that script, so `target/stm32f4x.cfg` against a part from another family declares a flash the device does "
                "not have. `project_config_describe` reports the value this bench is running with.",
                "Treat the board as holding an indeterminate image until a flash programs and verifies, and read the "
                "reflash as writing over an unknown image rather than a clean one.",
            ),
            do_not=(
                "Do not reach for a device unlock command such as `stm32f2x unlock`, or for a chip erase, to force the "
                "image through. Those answer a question about a bank or an address with a mass erase of the whole part, "
                "which destroys more than the failed operation asked for; the same reasoning is why this service refuses "
                "to flash at all once `allow_mass_erase` is granted.",
                "Do not read this as a reset problem. OpenOCD warns about the reset on nearly every `reset halt`, and this "
                "failure is about a command that had already reached the flash.",
            ),
        ),
        "memory_read_failed:pyocd": ErrorRemedy(
            meaning=(
                "A read of the target's memory through pyOCD did not produce the bytes that were asked for. "
                "`debug_symbol_value` and `debug_dump_symbol_ihex` run `pyocd commander` with a `savemem` over an address "
                "and a size resolved out of the ELF `flash_firmware` put on the board, and the read is settled on that "
                "window rather than on the exit code: the commander reporting a failure and a run that exits 0 leaving no "
                "file holding exactly `size_bytes` are both this failure, because half a status word is a different number "
                "rather than a smaller one.\n\n"
                "A read writes nothing, but it attached a probe to a live core, so a run that stopped part-way through "
                "leaves the board's state unproven and the result says so. Two shapes are the exception and name themselves "
                "in their own summary: a temporary file this host would not create, and a temporary path pyOCD's command "
                "tokenizer could not carry. Neither reached the target."
            ),
            remediation=(
                "Read the summary on the result first. `The private file this read needs could not be created.` and `The "
                "private file this read needs cannot be named on pyOCD's command line.` are about this host's temporary "
                "directory rather than about the board, nothing on the bench answers them, and everything below is for a "
                "read that was actually sent.",
                "Confirm the probe is still there and still this bench's. `debugger_probes_list` says what this host "
                "enumerates, and a read taken after a flash on a probe a second session has since claimed fails at the "
                "connect rather than at the address.",
                "Ask what the core was doing. This read attaches to a running core on purpose and passes nothing that "
                "resets or halts it, because a read that halted the target would not measure what the firmware did, so a "
                "core that faulted, entered a low-power mode gating the debug clock, or lost debug access after the flash "
                "refuses the read while the probe itself is healthy. `reset_target` and a fresh read say whether the memory "
                "is readable when the core starts clean, and that is the operator's call to make: it destroys the very RAM "
                "the read was asked for.",
                "Check the range the read asked for. The result carries the `address` and the `size_bytes` resolved out of "
                "the ELF, and a symbol whose window crosses the end of a region this target describes, or sits in memory "
                "that is not powered or not mapped yet, is one pyOCD cannot take however healthy the link is. "
                "`debug_symbol_info` answers where the symbol lives without touching the board.",
                "If the run completed and left no bytes at all, read `debuggers.<name>.target_type` as the next suspect. "
                "The memory map pyOCD reads by comes from the CMSIS pack behind it, and a value that resolves to a near "
                "neighbour of this part answers a read outside this device's map with silence rather than with an error. "
                "`agentic-hil doctor` reports what the configured value resolves to, in "
                "`debuggers.<name>.target_support`.",
            ),
            do_not=(
                "Do not report the value as zero, or as whatever bytes did arrive. Nothing was read, and a partial window "
                "is a different number rather than a smaller one.",
                "Do not reach for `pyocd commander` or another debugger by hand to get the value anyway. That takes the "
                "probe out from under this bench's coordination while an incident over it may still be open, and it leaves "
                "the operator with no record of what ran.",
            ),
        ),

        # The paths around a hardware action
        "artifact_not_found": ErrorRemedy(
            meaning=(
                "The firmware image this call named does not exist, so nothing was validated, staged or flashed. Three "
                "shapes answer with it: an `image_path` that names no file, resolved against the workspace root and not "
                "against the directory the server was started from; an `artifact_id` that names no upload in this "
                "project's upload directory; and an upload whose private staged copy could not be read back, which "
                "carries a `backend_error`."
            ),
            remediation=(
                "Check the path against the workspace root: a relative `image_path` is resolved there, so `build/app.elf` "
                "is the file under the project, wherever the server was started from.",
                "If the image has not been built yet, build it first, then call again with the path the build wrote.",
                "For an `artifact_id`, upload the image again and use the id that upload returns. Uploads are kept per "
                "project, so an id from another project names nothing here.",
                "If the result carries a `backend_error`, the upload's staged copy could not be read back: that is a fault "
                "of this host's temporary directory, not of the image, and an upload made once it is repaired works.",
            ),
            do_not=(
                "Do not create a placeholder file at the path to get past this. The format checks refuse it, and with "
                "them switched off it would be flashed.",
                "Do not substitute an image from another build or another project because it exists. The board would run "
                "firmware nobody asked for.",
            ),
        ),

        # Artifact and service state
        "artifact_changed": ErrorRemedy(
            meaning=(
                "The image changed between the moment it was validated and the moment it was staged for the backend, so "
                "nothing was sent to the board. Its content no longer matched the hash taken at validation, it was no "
                "longer a single-link regular file, it could not be opened (the result carries a `backend_error`), or a "
                "file appeared where validation found none, which only `validation.require_existing_file: false` "
                "permits. The result is `retry_safe: true`: calling again validates and stages the file afresh."
            ),
            remediation=(
                "Let the build that is writing the image finish.",
                "Call again once the file is stable; the new call validates what is there now.",
                "If the summary says the image did not exist when it was validated, build it first, then call again.",
                "If it repeats while nothing writes the file, read `backend_error`: the open itself is failing, which is "
                "a fault of the file or its directory that calling again does not change.",
            ),
            do_not=(
                "Do not flash the image with a raw programmer run to get around this. What would reach the board is an "
                "image nothing validated.",
                "Do not call again in a tight loop while a build is still writing the image.",
            ),
        ),
        "artifact_staging_failed": ErrorRemedy(
            meaning=(
                "The image passed validation and could not be copied into the private staging directory the backend "
                "reads it from. That directory lives in this host's temporary directory, is created when the server "
                "starts, and is neither in the workspace nor under `state_root`. `backend_error` names the failure; "
                "nothing was sent to the board (`side_effect_status: not_started`), so calling again is safe."
            ),
            remediation=(
                "Read `backend_error`: no space left, a write refused, or a read of the image itself failing part-way.",
                "Free space in, or restore write access to, this host's temporary directory, then call again.",
                "If the staging directory itself is gone (a temporary-directory cleaner removed it under a running "
                "server), restart the MCP server, which creates a new one.",
            ),
            do_not=(
                "Do not treat this as an incident to recover or sign for. Nothing reached the board and no lease was "
                "quarantined over it.",
                "Do not hand the image to the toolchain yourself because staging failed. Staging is what makes the bytes "
                "flashed the bytes validated.",
            ),
        ),
        "artifact_too_large": ErrorRemedy(
            meaning=(
                "The image is larger than this project accepts: `bytes` is its size, `max_bytes` the limit, set by "
                "`artifacts.max_upload_size_mb` in MiB. The limit applies to an image named by path, to an upload and to "
                "the staged copy alike, and it is checked before anything is sent to the board."
            ),
            remediation=(
                "Compare `bytes` with `max_bytes` and check this is the file meant: an ELF carries its debug information "
                "and can be many times the size of the image it programs.",
                "For a flash, use the `.hex` or `.bin` of the same build, which holds only what is programmed; a debug "
                "session needs the `.elf` and its symbols.",
                "If the image really is this large, the limit is the operator's to raise. No tool writes "
                "`artifacts.max_upload_size_mb`: it is edited in the configuration by hand and applies when the server "
                "restarts.",
            ),
            do_not=(
                "Do not truncate or split the image to fit. The board would be programmed with part of a firmware.",
                "Do not program the image with a raw programmer run instead.",
            ),
        ),
        "artifact_validation_failed": ErrorRemedy(
            meaning=(
                "The image was refused by the checks every image passes before it is flashed, and nothing was sent to the "
                "board. `validation` holds one flag per check: `path_traversal_safe`, `within_workspace` (which nothing "
                "relaxes), `allowed_root` (enforced under `validation.require_allowed_root`), `allowed_extension` "
                "(enforced under `validation.require_allowed_extension`), `regular_file` and `single_link`, and the "
                "format checks `elf_header`, `hex_parseable` and `bin_size_plausible`. A debug session also refuses an "
                "image that is not an `.elf`, because it needs the symbols. An HTTP artifact upload also refuses a "
                "Content-Digest that does not match its bytes, before the job service receives them."
            ),
            remediation=(
                "Read `validation` and the summary; the summary says which check stopped it.",
                "For an HTTP Content-Digest failure, send the intended bytes and their matching SHA-256 digest.",
                "A format check that is false means the file is not the image its extension claims: rebuild it, or point "
                "at the build's real output. `regular_file` or `single_link` false means a link, a directory or a second "
                "hard link: use the plain file the build wrote.",
                "For a debug session, name the `.elf` of the build.",
                "For `within_workspace`, `allowed_root` or `allowed_extension`, move or build the image inside the "
                "workspace and under an allowed root, with an allowed extension.",
                "A refusal by policy that is wrong for this project is the operator's to change in the configuration.",
            ),
            do_not=(
                "Do not rename the file to an allowed extension. The format check reads the content, and an image that "
                "got past it under a false name would be programmed as something it is not.",
                "Do not edit `artifacts.allowed_roots`, `artifacts.allowed_extensions` or the `validation` switches "
                "yourself. They are operator policy, no tool writes them, and a change applies only when the server "
                "restarts.",
            ),
        ),
        "output_validation_failed": ErrorRemedy(
            meaning=(
                "The `output_path` of `debug_dump_symbol_ihex`, or of a dump step in a test plan, which is checked before "
                "the plan starts, was refused before anything was read from the board. It may not contain `..`, has to "
                "stay inside the workspace (nothing relaxes that), has to sit under an allowed artifact root when "
                "`validation.require_allowed_root` is on, and has to end in `.hex` or `.ihex`. `validation` holds the "
                "flag for each."
            ),
            remediation=(
                "Read `validation` to see which check refused the path.",
                "Name a path inside the workspace under an allowed root with a `.hex` or `.ihex` extension, such as "
                "`build/<symbol>.hex`.",
                "Call again with it; nothing was read, so nothing is lost.",
            ),
            do_not=(
                "Do not write the dump with another tool to put it where this refused it.",
                "Do not edit `artifacts.allowed_roots` yourself to admit the path. It is operator policy.",
            ),
        ),
        "audit_unavailable": ErrorRemedy(
            meaning=(
                "The call was refused before it started, because the bench could not record it. Every hardware action is "
                "written to an audit trail first (its report under `reports.directory`, its action log under "
                "`logs.directory`, the report state under `state_root`, a session's own log), and one of those could not "
                "be prepared. `audit_error`, where the result carries one, says what failed: a configuration refusal with "
                "its own `error_type`, or the exception class and its message. Nothing was flashed, reset or written to "
                "the target."
            ),
            remediation=(
                "Read `audit_error` for the path or the fault that stopped the record.",
                "Have the operator repair the destination: `agentic-hil doctor` checks that `state_root` accepts writes "
                "and that this project's report state reads. "
                "Free the disk or restore write access. A destination this profile refuses outright is a configuration "
                "refusal, and the `audit_error` that names it carries its own remediation for that path.",
                "Call again once it is repaired. Nothing was started, so there is nothing to recover first.",
            ),
            do_not=(
                "Do not run the toolchain or a terminal program by hand to get the action done unrecorded.",
                "Do not delete report state or coordination records to make room. They are the record of what this "
                "bench has already done.",
            ),
        ),
        "audit_failed_after_action": ErrorRemedy(
            meaning=(
                "A hardware action ran and the record of it could not be written. Two paths end here. A hardware tool "
                "ended in a filesystem or configuration fault, which is read as a broken audit: `audit_error` and "
                "`backend_error` name it, and what the tool did to the board is unknown. Or "
                "`project_config_adopt_hardware` or `project_config_create` read the probe and could not write the record "
                "of that read or of its release; neither wrote anything to the configuration. Either way the bench is "
                "quarantined under an audit-broken reason, no automatic recovery clears that, and an operator signs it "
                "off."
            ),
            remediation=(
                "Fix where the record goes first: `agentic-hil doctor` checks that `state_root` accepts writes, and "
                "`audit_error` names the path or fault.",
                "Read what is known: `get_last_report`, and `hardware_lease_status` for the reasons on the incident and "
                "its `quarantine_guidance`.",
                "Have the operator check the board and sign the incident off with `agentic-hil recover "
                "--confirm-safe-state --quarantine-id <quarantine_id>`.",
                "Call `hardware_lease_status` again to confirm the bench is free, then repeat the action.",
            ),
            do_not=(
                "Do not repeat the action before the incident is settled. It is refused while the quarantine stands, and "
                "an action with no record is what the quarantine is there to stop.",
                "Do not delete reports, logs or coordination records to clear it.",
            ),
        ),
        "hardware_action_exception": ErrorRemedy(
            meaning=(
                "The hardware action raised part-way through and the service caught it. What it did to the board is not "
                "known: `side_effect_status: unknown`, `retry_safe: false`, and `backend_error` holds the exception. "
                "`quarantined` says whether an incident stands over the bench. When it is false the service already "
                "stood the incident down and the bench is free again; that settles the lock and says nothing about the "
                "board."
            ),
            remediation=(
                "Read `backend_error` for what raised.",
                "If `quarantined` is true, read `hardware_lease_status`: its `quarantine_guidance` and `auto_recoverable` "
                "say who settles the incident.",
                "Establish the state of the board before repeating the action: `get_last_report` holds what was "
                "recorded, and `probe_target` says whether the probe and the target still answer.",
                "Report an exception that repeats identically as a defect, with `backend_error`.",
            ),
            do_not=(
                "Do not call the same tool again in a loop. An action that raised once part-way and is repeated blind can "
                "leave the board half-done twice.",
                "Do not finish the action by hand with the toolchain.",
            ),
        ),
        "service_closed": ErrorRemedy(
            meaning=(
                "This service has shut down and takes no more calls. Over MCP that happens only while the server process "
                "is stopping. Nothing was started."
            ),
            remediation=(
                "Restart or reconnect the MCP server.",
                "Call `hardware_lease_status` on the new one before continuing, to see what the bench holds.",
            ),
            do_not=("Do not retry the call in a loop against this service. It does not reopen.",),
        ),
        "service_cleanup_required": ErrorRemedy(
            meaning=(
                "This service tried to shut down and the shutdown failed part-way: the backend, the artifact staging, a "
                "COM port or CAN session, or a child process would not close. It takes no more calls. What it could not "
                "close stays recorded as held, and the next server finds it as an incident."
            ),
            remediation=(
                "Restart the MCP server.",
                "Call `hardware_lease_status` on the new one: it names anything the old one left held.",
                "If that incident needs an operator's signature, read its `quarantine_guidance`, then have the operator "
                "sign with `agentic-hil recover --confirm-safe-state --quarantine-id <quarantine_id>`.",
            ),
            do_not=(
                "Do not delete coordination records or lock files to make the new server start clean.",
                "Do not keep calling this service; it does not reopen.",
            ),
        ),
        "unknown_tool": ErrorRemedy(
            meaning=(
                "This server has no tool by that name in its version. The name is checked before anything else, so "
                "nothing was started. A server with no configuration answers its own real tool names with "
                "`config_file_not_found` instead."
            ),
            remediation=(
                "List the tools with the MCP `tools/list` request and call one by its exact name.",
                "A command of the `agentic-hil` command line, such as `agentic-hil doctor`, is not a tool; run it in a "
                "shell.",
                "If the name comes from documentation for another release, compare versions: this server's is in the MCP "
                "`initialize` answer under `serverInfo`.",
            ),
            do_not=(
                "Do not reach for raw debugger, serial or shell commands because a tool name was not found.",
                "Do not guess near-miss names until one answers.",
            ),
        ),
        "report_not_found": ErrorRemedy(
            meaning=(
                "There is nothing to read yet. `get_last_report` answers this when no hardware call has written a report "
                "in this project; `classify_last_error` answers it when no failure is recorded, which includes every "
                "recorded call having succeeded. Reports are kept per project, by configuration file and workspace, under "
                "`state_root`."
            ),
            remediation=(
                "Make the hardware call whose report you want first, then read it.",
                "If a call was made and its report is not found, check this is the same server, configuration and "
                "workspace that made it: another project's reports are not read here.",
            ),
            do_not=(
                "Do not read this as a pass or a failure of anything. It says only that nothing is recorded.",
                "Do not create or edit files under `state_root` to give the reader something to find.",
            ),
        ),
        "report_unreadable": ErrorRemedy(
            meaning=(
                "This project's report state exists and reading it failed. `error_class` and `errno` say how; the path is "
                "withheld on purpose. A report state that reads and is damaged answers `report_state_damaged` instead."
            ),
            remediation=(
                "Read `error_class` and `errno`: a refused permission and a failing disk are different repairs.",
                "Have the operator restore access to `state_root`; `agentic-hil doctor` checks it.",
                "Until it is repaired, hardware calls meet the same fault and are refused as `audit_unavailable`.",
            ),
            do_not=(
                "Do not delete or recreate the report state to get past it. It is this project's record of what ran.",
                "Do not read this as an empty record or as a pass.",
            ),
        ),
        "report_state_damaged": ErrorRemedy(
            meaning=(
                "This project's report state (`report-state.json` under `state_root`, the record `get_last_report` and "
                "`classify_last_error` read and every hardware call updates) exists and reads, and what it holds is "
                "damaged: it is not JSON, has an unsupported format, or holds an entry that is not an object. A crash or "
                "a full disk during a write can leave it truncated. The configuration is not involved. The absolute path "
                "is withheld from tool answers; `agentic-hil doctor` prints it. Until it is repaired every hardware call "
                "is refused before it starts as `audit_unavailable`, with this under `audit_error`."
            ),
            remediation=(
                "Have the operator run `agentic-hil report-state-repair` on this machine. It moves the damaged file aside "
                "beside itself, every byte kept under a name that says it is damaged, starts a fresh, empty report state, "
                "and prints both paths.",
                "Call again once it is repaired. Nothing was started, so there is nothing to recover first. The last "
                "report and failure recorded before the damage are not carried over; the per-run reports are untouched.",
            ),
            do_not=(
                "Do not delete or edit the report state to get past this. The repair keeps the damaged copy as this "
                "project's record of what ran; a deletion throws it away.",
                "Do not change the Agentic HIL configuration for this. It is not the file that is damaged.",
            ),
        ),
        "report_write_failed": ErrorRemedy(
            meaning=(
                "Writing a report or audit record failed. `error_class` and `errno`, when present, identify the "
                "filesystem fault without exposing the state-root path. `backend_error` is what the write itself "
                "answered, and it is what tells one failed write from another when a call had more than one to make."
            ),
            remediation=(
                "Read `error_class` and `errno` for the fault and `backend_error` for the write that failed, then have "
                "the operator restore write access or free space at the report destination.",
                "Retry only after the report destination is writable; a hardware action whose audit failed may need "
                "the incident resolved before another action can run.",
            ),
            do_not=(
                "Do not delete or recreate report state to get past the write failure. It is this project's record of "
                "what ran.",
                "Do not repeat an action whose audit failed before resolving any incident it left behind.",
            ),
        ),
        "config_unreadable": ErrorRemedy(
            meaning=(
                "The configuration file exists and cannot be read: it is a directory or another non-regular file, the "
                "operating system refused or failed the read, or its bytes are not UTF-8. `path` and `backend_error` say "
                "which. Nothing was decided from it and nothing was written to it."
            ),
            remediation=(
                "Read `path` and `backend_error`.",
                "Have the operator fix the file where it is: restore read access, replace a directory with the file, or "
                "save it again as UTF-8.",
                "Call again once it reads; `agentic-hil doctor` reads it the same way and says when it does.",
            ),
            do_not=(
                "Do not regenerate the file with `{reopen_command}` to get past this. That resets every permission in it "
                "to the generated set and throws away what the operator decided.",
                "Do not delete or move the file aside, and do not point `AGENTIC_HIL_CONFIG` at another file to get "
                "around it.",
            ),
        ),
        "config_changed_underneath": ErrorRemedy(
            meaning=(
                "Another process wrote the configuration between the moment this call planned its change and the moment "
                "it would have written it, so nothing was written. `stale_keys` names each key whose `expected_value` "
                "and `current_value` now differ, or `document_changed: true` says the file changed elsewhere. The result "
                "is `retry_safe: true`."
            ),
            remediation=(
                "Re-read the configuration with `project_config_describe` to see what it says now.",
                "Plan again from what it says now. For adoption, call `project_config_adopt_hardware` again: it reads the "
                "file afresh and fills in only what is still unset.",
                "If it keeps happening, something else is writing the file; find it and ask the operator.",
            ),
            do_not=(
                "Do not force the values the stale plan carried (listed under `carried` in an adoption) into the file "
                "with `project_config_set`. They were planned against a file that no longer exists.",
                "Do not send the same plan again unchanged.",
            ),
        ),
        "unknown_device": ErrorRemedy(
            meaning=(
                "The call named a debugger, COM port or CAN bus id the configuration does not declare: an adoption "
                "`debugger_id`, a device of a `bench_run_start` run, or a device of a test plan step. It is looked up in "
                "the configuration, not on the bench. Nothing was held or started."
            ),
            remediation=(
                "Read `configured_debuggers` or `configured_devices` on the result: those are the ids this configuration "
                "declares.",
                "Call again with one of them, spelled exactly.",
                "If the device is attached and has no entry, read the configuration with `project_config_describe`. "
                "Adding an entry is the operator's decision: `project_config_set` writes one only under "
                "`permissions.allow_config_description_write`, and adoption never adds one.",
            ),
            do_not=(
                "Do not create an entry yourself to make the id exist.",
                "Do not substitute another declared id because it is the only one. It may be wired to another board.",
            ),
        ),

        # Device bindings
        "hardware_mismatch": ErrorRemedy(
            meaning=(
                "The configured debugger entry names one probe and the attached probe is another: "
                "`configured_probe_id` against `discovered_probe_id`. Adopting would describe two boards at once, so the "
                "whole plan was refused and nothing was written."
            ),
            remediation=(
                "Ask the operator which board this project is about, because each of the steps below answers a "
                "different one.",
                "If it is the configured board, attach it and call again.",
                "If another configured entry is meant for the attached board, call again with that entry's `debugger_id`.",
                "If the project moved to the attached board, the operator repoints `debuggers.<name>.probe_id` with "
                "`project_config_set` or in the file.",
            ),
            do_not=(
                "Do not clear or overwrite `probe_id` yourself to make adoption go through.",
                "Do not adopt into another entry because it has no `probe_id` yet.",
            ),
        ),
        "ambiguous_hardware": ErrorRemedy(
            meaning=(
                "More than one in-circuit debugger or programmer is attached, and discovery will not choose between "
                "them: choosing is how the wrong board gets configured. `probes` lists every attached serial. Nothing "
                "was read from a board and nothing was written."
            ),
            remediation=(
                "Ask the operator which board this project is about.",
                "Before a configuration exists, call `debugger_probes_list`, then call `project_config_create` with the selected listed serial as `probe_id`.",
                "With an existing configuration, call `project_config_adopt_hardware` with its serial as `probe_id`.",
                "Or leave only that one connected and run the same discovery again.",
            ),
            do_not=(
                "Do not pick a serial from `probes` yourself.",
                "Do not read this as a fault to retry. The answer is the same until a board is named or unplugged.",
            ),
        ),
        f"not_supported:{UNBOUND_DEBUGGER_SCOPE}": ErrorRemedy(
            meaning=(
                "This tool drives one bound in-circuit debugger or programmer, and this configuration binds none: it "
                "declares no debugger at all, or it declares several and the server bound none of them. "
                "`configured_debuggers` lists what it declares. Calling again does not change that (`retry_safe: false`)."
            ),
            remediation=(
                "Read `configured_debuggers`.",
                "If it is empty, the configuration has no debugger. `project_config_set` writes an entry "
                "(`debuggers.<name>.type`, `.executable`, and for OpenOCD `.interface_cfg` and `.target_cfg`; it needs "
                "`permissions.allow_config_description_write`) and `project_config_reload_description` binds it, because a "
                "server with no debugger binds the only one; `project_config_create` generates a configuration with one "
                "from the attached hardware (it needs `permissions.allow_config_write`); without either grant the operator "
                "runs `{reopen_command}`. An entry written this way has every grant closed: the next call's "
                "`permission_denied` names the key the operator opens.",
                "If it names several, drive them through `test_reactor_run` with a test plan that names the device of "
                "each step (`{test_plan_reference}`). Keeping only one entry is the operator's decision.",
            ),
            do_not=(
                "Do not retry the tool with other arguments. No argument binds a debugger.",
                "Do not delete or hand-edit debugger entries to leave one.",
            ),
        ),
        f"not_supported:{UNNAMED_PROBE_SCOPE}": ErrorRemedy(
            meaning=(
                "The bound debugger entry names no `probe_id` while other entries exist, so which attached probe it "
                "means is not settled. This is checked only when a tool is about to drive a board; nothing was started."
            ),
            remediation=(
                "Find the serial of this entry's probe: `debugger_probes_list` lists attached probes on a `pyocd` or "
                "`stlink` entry. OpenOCD cannot enumerate, so on an `openocd` entry read the serial off the probe or its "
                "USB listing.",
                "Write it with `project_config_adopt_hardware`, naming this entry as `debugger_id` and the serial as "
                "`probe_id` (it needs `permissions.allow_config_description_write`).",
                "Give every other entry its own `probe_id` the same way, so no two can mean one probe.",
                "Call the tool again.",
            ),
            do_not=(
                "Do not remove the other entries to make this one the only debugger.",
                "Do not guess a serial. A wrong one fails at the connect, and a right one for another board flashes it.",
            ),
        ),
        f"adapter_not_found:{DISCOVERY_SCOPE}": ErrorRemedy(
            meaning=(
                "Discovery found no in-circuit debugger or programmer to bind. Either the listing was authoritative and "
                "empty, or the host's USB serial inventory shows a probe's serial port and read no serial off it, or a "
                "`requested_probe_id` named a serial that is not among the attached ones in `probes`. Nothing was read "
                "from a board and nothing was written."
            ),
            remediation=(
                "If `requested_probe_id` is set, name one of the serials under `probes`, or attach the board with that "
                "serial: selection chooses among attached probes and never adds one.",
                "If the summary names a serial port with no serial behind it, check the probe is a genuine unit with its "
                "driver installed, or install STM32CubeProgrammer, which reads the serial off the probe itself.",
                "Otherwise nothing is attached: attach the probe with a data cable (not a charge-only one) and check its "
                "driver.",
                "Then bind it with `project_config_adopt_hardware`, or with `project_config_create` when there is no "
                "configuration yet.",
            ),
            do_not=("Do not write a `probe_id` that discovery did not list into the configuration.",),
        ),
        f"target_not_detected:{DISCOVERY_SCOPE}": ErrorRemedy(
            meaning=(
                "The in-circuit debugger or programmer `probe_id` answered, and its read-only hot-plug connect found no "
                "target behind it. Nothing was reset or written."
            ),
            remediation=(
                "Check the target is powered.",
                "Check the debug wiring between probe and target, the SWD lines and any jumpers that connect them, and "
                "that no other program holds the probe.",
                "Firmware that disables the debug pins also looks like this; recovering such a part is the operator's "
                "call, because discovery never connects under reset.",
                "Run the same discovery again.",
            ),
            do_not=(
                "Do not switch to another `probe_id` to get an answer.",
                "Do not force a connect under reset or an erase by hand.",
            ),
        ),
        f"debugger_not_executable:{DISCOVERY_SCOPE}": ErrorRemedy(
            meaning=(
                "The toolchain discovery found is present on this host and will not run. Discovery uses the "
                "STM32CubeProgrammer CLI when it resolves, and a broken install of it is refused here rather than "
                "falling back to OpenOCD; OpenOCD on `PATH` is used when the CLI is absent. Discovery reads no configured "
                "`executable`, and nothing was said to the board."
            ),
            remediation=(
                "Read `not_executable_reason`, and the path in `executable` or the summary.",
                "`permission_denied`: restore the execute bit with `chmod +x` on that path and check its filesystem is "
                "not mounted `noexec`.",
                "`not_an_executable_image`: `file <path>` says what it is instead; reinstall the toolchain for this "
                "machine.",
                "Run the same discovery again.",
            ),
            do_not=(
                "Do not set `debuggers.<name>.executable` to get past this. Discovery does not read it.",
                "Do not copy the toolchain into the workspace.",
            ),
        ),
        f"timeout:{DISCOVERY_SCOPE}": ErrorRemedy(
            meaning=(
                "Discovery started a read-only toolchain read and reaped it when it did not finish within discovery's own "
                "fixed deadline. The summary names which read: the STM32CubeProgrammer probe listing, or its hot-plug "
                "connect to the target, which change nothing on the board and report `hardware_state: unchanged`; or "
                "OpenOCD's init, targets and shutdown, whose `init` attaches to the target and can halt the core before "
                "the process was reaped, so it reports `hardware_state: unknown`. No configuration was generated or "
                "adopted from it."
            ),
            remediation=(
                "Read the summary and `hardware_state` on this result: they say which read was reaped and whether it can "
                "have left the core halted.",
                "If `hardware_state` is `unknown` and this result came under `hardware_discovery` in a "
                "`resource_quarantined` refusal, the board is held: follow that refusal's own `next_step` and remediation "
                "before anything else touches it. With no such refusal around it nothing holds the board, and the core "
                "may be sitting halted: have the operator reset or power-cycle the target before relying on it.",
                "Check that no other program holds the in-circuit debugger or programmer, that its cable is a data cable "
                "seated at both ends, and that the target is powered.",
                "Run the same discovery again: `project_config_adopt_hardware` on a workspace that has a configuration, "
                "otherwise the call or command that returned this.",
            ),
            do_not=(
                "Do not set `debuggers.<name>.timeout_s` to give discovery longer. Discovery runs with its own fixed "
                "deadline and reads no configured timeout.",
                "Do not switch to another `probe_id` to get an answer. Another probe answering says nothing about the one "
                "that timed out, and a configuration bound to it describes a different board.",
            ),
        ),
        "canonical_write_pending": ErrorRemedy(
            meaning=(
                "The report read back is a staged copy whose promotion to the canonical record failed (`audit_ok: false`, "
                "`canonical_write_pending: true`). Its `ok` is neither a confirmed success nor a confirmed failure: the "
                "run it describes is not recorded where the bench keeps its records."
            ),
            remediation=(
                "Treat the run as unconfirmed, whatever its `ok` says.",
                "Read `hardware_lease_status` for what the bench holds now.",
                "Have the operator repair the state root's filesystem; `agentic-hil doctor` checks it.",
                "Run the action again once records commit.",
            ),
            do_not=(
                "Do not report the run as passed on the strength of this copy.",
                "Do not edit or delete the staged report or the report state.",
            ),
        ),
        "cleanup_required": ErrorRemedy(
            meaning=(
                "`debug_stop_session` stopped the session's processes and the probe lease could not be handed back "
                "cleanly. `cleanup_reasons` says why, `lease_state` where the lease stands and `quarantined` whether an "
                "incident is open. The debug session is over; what is unsettled is the record of the lease, not the "
                "session."
            ),
            remediation=(
                "Read `cleanup_reasons`.",
                "If the only reason is `lease_release_unconfirmed`, the release record could not be written, which is a "
                "host-side fault the bench recovers by machine: call `debug_stop_session` again, which retries the "
                "release and answers that no session is active, without touching the board. Any later hardware call "
                "retries it too.",
                "If a reason ends in `audit_broken` (such as `debug_coordination_report_audit_broken`: the stop's report "
                "could not be written), calling again answers the same refusal. The operator repairs the audit "
                "destination (`agentic-hil doctor` checks it), checks the board and signs with `agentic-hil recover "
                "--confirm-safe-state --quarantine-id <quarantine_id>`.",
                "Read `hardware_lease_status` to confirm where the lease stands.",
            ),
            do_not=(
                "Do not delete coordination records to release the lease.",
                "Do not go after the session's processes by hand. They are already stopped.",
            ),
        ),
    }

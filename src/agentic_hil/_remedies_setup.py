"""Setup, configuration, recovery and local peripheral errors."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentic_hil._remedy_constants import (
    _PICOTOOL_RELEASES,
    _PICOTOOL_WINDOWS_FLASH,
    AUDIT_BROKEN_SCOPE,
    COM_PORT_BUSY_ERROR,
    CONFIG_RUNNING_SERVER_SCOPE,
    CONFIG_SHAPE_URI,
    CONFIG_STALE_ERROR,
    CONFIG_WIDENING_ERROR,
    EXCLUSIVE_PERMISSION_SCOPE,
    FLASH_CAPTURE_SCOPE,
    PERMISSION_CHANGE_IN_OPEN_RUN,
    PLATFORM_PATHS_URI,
    RECOVERY_PHYSICAL_CHECK_ERROR,
)

if TYPE_CHECKING:
    from agentic_hil.knowledge import ErrorRemedy as _ErrorRemedy


_CONFIG_MISSING_MCP_ROUTE = (
    "Over MCP, call `project_config_create` once. It takes no arguments when only one probe is attached. With several, "
    "call `debugger_probes_list` to see serials, then call `project_config_create` with the selected listed serial as "
    "`probe_id`. Creation writes this workspace's authoritative configuration."
)

_CONFIG_MISSING_SHELL_ROUTE = (
    "At a shell, run `agentic-hil init` from the project root; it writes that same file, and it is the operator's own "
    "route rather than the agent's. When the agent on this machine is yours to register as well, `agentic-hil setup "
    "--agent <claude-code|codex|opencode>` installs that agent's skill, registers the MCP server and runs this same "
    "project half in one command."
)

_CONFIG_MISSING_WHAT_IT_WRITES = (
    "Over MCP, `project_config_create` writes every permission true except `allow_raw_debugger_commands` and "
    "`allow_mass_erase`, which it writes false so that flashing works. That grants flashing, reset, COM and CAN "
    "writes, artifact upload, unrestricted symbol access and all three `permissions.allow_config_*` grants, so the "
    "bench is workable from the file it produces without anyone editing YAML; over that route the two flash "
    "interlocks are false by construction. "
    "`agentic-hil init` instead starts from the project's `agentic-hil.config.example.yaml` and honours whatever "
    "permission that file names, so it can hand back a deliberately narrower bench, or a wider one where that file "
    "opens a flash interlock: the interlocks come back false only when the example leaves them so. Read the "
    "`permissions` and `narrowed_permissions` it reports rather than assuming the open defaults, and if either "
    "`allow_raw_debugger_commands` or `allow_mass_erase` comes back true say so, `allow_mass_erase` above all."
)

_CONFIG_MISSING_REPORT_AND_ASK = (
    "The permissions in it are the operator's to narrow, so an agent reports what it granted (flashing and resetting "
    "among them) and asks the operator which of those this bench should not have. `project_config_set` writes `false` "
    "into any of them and never `true`. No tool here reads raw debugger commands or mass erase as permission to do "
    "anything, so wherever the generated file leaves them false they are a closed default rather than a grant gone "
    "missing."
)

_CONFIG_CHANGED_MCP_ROUTE = (
    "Over MCP, show the operator both digests, `recorded_config_sha256` and `current_config_sha256`; once they have "
    "reviewed the change between them and confirm it, call `hardware_recover` again with `accept_config_change: true`."
)

_CONFIG_CHANGED_SHELL_ROUTE = (
    "At a shell, the operator adds `--accept-config-change` to their own `agentic-hil recover` line, and only after "
    "reviewing both digests: the flag is their acceptance of the change, so no command handed to them carries it."
)


def setup_remedies(ErrorRemedy: type[_ErrorRemedy]) -> dict[str, _ErrorRemedy]:
    return {
        # Picotool
        "target_not_detected:picotool": ErrorRemedy(
            "Picotool could not find an accessible RP-series board with the configured USB serial.",
            (
                "Check probe_id against the USB serial reported by com_ports_list while the application runs with USB stdio.",
                "Build the application with the pico_stdio_usb reset interface, or enter BOOTSEL manually.",
                "On Windows, bind WinUSB to RP2 Boot (Interface 1) for RP2040 with Zadig. On Linux, install picotool's udev rules.",
                "Close any other picotool invocation or IDE extension that may be holding the USB interface.",
            ),
        ),
        "debugger_not_found:picotool": ErrorRemedy(
            "The host could not run a supported picotool 2.x executable.",
            ("Install native picotool on the host. " + _PICOTOOL_RELEASES, "Put it on PATH or set debuggers.<name>.executable to the installed binary."),
        ),
        "target_type_invalid:picotool": ErrorRemedy(
            "The target_type is invalid, differs from the observed chip family, or cannot be checked because picotool 2.0.0 leaves the running chip family unknown.",
            (
                "Check the board's USB serial and select its actual family, rp2040 or rp2350.",
                "If picotool 2.0.0 cannot identify the running chip, enter BOOTSEL with reset_target mode halt or use picotool 2.1.0 or newer.",
            ),
        ),
        "invalid_argument:picotool": ErrorRemedy(
            "The input does not describe an operation picotool can perform.",
            ("Use UF2, ELF or BIN for a flash. For BIN set flash_address to a 4 KiB-aligned address from 0x10000000 to 0x10fff000.",),
        ),
        "not_supported:picotool": ErrorRemedy(
            "Picotool does not provide typed CPU debug or the OpenOCD reset-init event.",
            ("Use a supported CPU debug backend for debug operations or reset-init. Use reset_target with run or halt for a USB reboot.",),
        ),
        "timeout:picotool": ErrorRemedy(
            "Picotool did not finish within the configured deadline.",
            ("Read the log and check USB access and the board's current state before retrying. Adjust timeout_s if the operation needs more time.",),
        ),
        "probe_failed:picotool": ErrorRemedy(
            "Picotool returned an unrecognized reply to a read-only board query.",
            ("Read the picotool diagnostic and check the USB connection, driver and BOOTSEL state.", _PICOTOOL_RELEASES),
        ),
        "flash_failed:picotool": ErrorRemedy(
            "Picotool did not confirm the write and the requested final state.",
            ("Read the log, check the image fits this board, and establish its current state before attempting another flash.", _PICOTOOL_WINDOWS_FLASH),
        ),
        "verify_failed:picotool": ErrorRemedy(
            "Picotool reported a verification failure.",
            ("Check the image and the USB connection. Confirm the board's state and flash a known image with verification.",),
        ),
        "reset_failed:picotool": ErrorRemedy(
            "Picotool did not confirm the requested reboot.",
            ("Check the board's current state and USB reset interface. If the application does not expose that interface, enter BOOTSEL manually.",),
        ),
        "device_busy:picotool": ErrorRemedy(
            "Another Agentic HIL call holds the board or the host's picotool lock.",
            ("Wait for the current call or board lease to finish before retrying.",),
        ),
        "permission_denied:picotool": ErrorRemedy(
            "The selected operation conflicts with the permissions of this picotool entry.",
            ("Review `{permission}` in the authoritative configuration. Flashing requires allow_flash with both flash interlocks disabled. Explicit reset and starting the application after flashing require allow_reset.",),
        ),
        "adapter_not_found:probe-rs": ErrorRemedy(
            "probe-rs could not resolve the configured serial to one accessible probe or could not open that probe.",
            (
                "Check the USB connection and compare the configured probe_id with debugger_probes_list. If more than one probe has that serial, disconnect the duplicate before retrying.",
                "On Linux, install the probe's udev rules and check the account's USB access. On Windows, check that the probe's interface has the appropriate WinUSB driver.",
            ),
        ),
        "debugger_not_found:probe-rs": ErrorRemedy(
            "The host could not start a supported native probe-rs 0.32.x executable.",
            (
                "Install the native probe-rs 0.32.x executable on the host.",
                "Put it on PATH or set debuggers.<name>.executable to the installed binary.",
            ),
        ),
        "device_busy:probe-rs": ErrorRemedy(
            "Another owner is using the configured probe.",
            (
                "Wait for the current lease to finish. If another program owns the probe, close that program's debug session before retrying.",
            ),
        ),
        "flash_failed:probe-rs": ErrorRemedy(
            "probe-rs did not confirm a completed firmware download.",
            (
                "Read the diagnostic, check the image and flash address for the configured chip, and establish the target state before retrying.",
            ),
        ),
        "invalid_argument:probe-rs": ErrorRemedy(
            "The probe-rs operation lacks a valid input.",
            (
                "For flashing, use ELF, Intel HEX or BIN. Set flash_address to the image's flash address for BIN.",
                "Check the configured probe_id and target_type.",
            ),
        ),
        "not_supported:probe-rs": ErrorRemedy(
            "The probe-rs backend supports run reset and has no typed debugging or symbol reads.",
            (
                "Use reset_target with mode run for a reset. Use a backend that supports the requested debug or reset operation when that operation is required.",
            ),
        ),
        "permission_denied:probe-rs": ErrorRemedy(
            "The authoritative configuration does not permit the requested probe-rs operation.",
            (
                "Have the operator review the permission named in the refusal. Flashing requires allow_flash with both flash interlocks disabled. Reset and post-flash reset require allow_reset.",
            ),
        ),
        "probe_discovery_failed:probe-rs": ErrorRemedy(
            "probe-rs did not return a confirmed probe inventory.",
            (
                "Read the listing diagnostic and check the installed probe-rs version, USB access and driver.",
            ),
        ),
        "reset_failed:probe-rs": ErrorRemedy(
            "probe-rs did not confirm the requested run reset.",
            (
                "Check the diagnostic, target power and reset wiring. Establish the target state before retrying.",
            ),
        ),
        "target_not_detected:probe-rs": ErrorRemedy(
            "probe-rs did not confirm a response from the target through the selected probe.",
            (
                "Check target power, debug wiring, the configured chip, and the protocol and speed named in the diagnostic.",
            ),
        ),
        "target_type_invalid:probe-rs": ErrorRemedy(
            "The configured chip name was refused by the probe-rs chip registry.",
            (
                "Confirm the exact chip on the board. Set target_type to its built-in probe-rs registry name.",
            ),
        ),
        "timeout:probe-rs": ErrorRemedy(
            "The probe-rs command did not finish within the configured deadline.",
            (
                "Read the diagnostic and check the reported contact and cleanup state before retrying. Review timeout_s if the operation needs more time.",
            ),
        ),
        "verify_failed:probe-rs": ErrorRemedy(
            "probe-rs reported that the flash contents do not match the firmware image.",
            (
                "Check that the image and address match the target. Establish the target state before flashing a known image with verification.",
            ),
        ),
        "server_not_configured": ErrorRemedy(
            meaning="The authoritative configuration has no server block, so this bench serves no jobs.",
            remediation=(
                "Add a server block naming `job_root` to the version 4 configuration of the machine the hardware is plugged into, then start `agentic-hil serve` again.",
            ),
            do_not=("Do not submit configuration or permissions over HTTP or go around configuration validation.",),
        ),
        "server_listen_refused": ErrorRemedy(
            meaning="The bench server listens on an IPv4 address, and the listen address it was given is a name or an IPv6 address.",
            remediation=(
                "Set `server.listen` to an IPv4 address and a port: 127.0.0.1 for this machine alone, the address of one interface, or 0.0.0.0 for every interface; name the bench's DNS names in `server.hostnames`.",
            ),
            do_not=("Do not reach a network the operator does not trust: `server.allowed_networks` bounds who is answered, and every answer still needs a bench user's token.",),
        ),
        "server_tls_required": ErrorRemedy(
            meaning="The bench server listens on an address other than loopback, and its `server.tls` block names no certificate and key, so it refuses to start rather than serve jobs in plain HTTP to the network.",
            remediation=(
                "Add `server.tls` with `cert_file` and `key_file`, naming a PEM certificate and its private key that the clients of this bench trust, then start `agentic-hil serve` again.",
                "Behind a reverse proxy that terminates TLS, keep `server.listen` on 127.0.0.1 and set `server.public_url` to the proxy's https:// address instead.",
            ),
            do_not=("Do not serve a network address in plain HTTP, and do not turn off certificate checks on a client to reach it.",),
        ),
        "server_tls_unusable": ErrorRemedy(
            meaning="The certificate or key that `server.tls` names cannot be read, is not PEM, or does not belong to the certificate, so the bench server refuses to start. The refusal names both files and the reason.",
            remediation=(
                "Point `server.tls.cert_file` and `server.tls.key_file` at the PEM certificate and its private key, both readable by the account that runs `agentic-hil serve`, then start it again.",
                "A key with a passphrase is refused, because the server never asks for one: give the bench a key without a passphrase that only the bench account can read.",
            ),
            do_not=("Do not point `server.tls` at a certificate and key that do not belong together, and do not leave the listener without TLS to get past the refusal.",),
        ),
        "origin_refused": ErrorRemedy(
            meaning="The request carries an Origin that the server does not allow.",
            remediation=("Use a permitted client origin, or a command-line client that sends no Origin header.",),
            do_not=("Do not assume loopback access makes a browser form a trusted request.",),
        ),
        "host_refused": ErrorRemedy(
            meaning="The request Host is neither the listener nor a configured hostname.",
            remediation=("Address the listener directly or use a hostname listed in server.hostnames.",),
            do_not=("Do not reuse an unrelated site's Host header for a bench request.",),
        ),
        "job_token_missing": ErrorRemedy(
            meaning="This job resource requires the token returned on submission.",
            remediation=("Send that job's token in the Agentic-HIL-Job-Token header for uploads, withdrawal and private results, beside the user's Authorization: Bearer.",),
            do_not=("Do not place the token in a URL or query string.",),
        ),
        "job_token_bench_mismatch": ErrorRemedy(
            meaning="The saved job token has no valid bench address or was saved for a different endpoint. The remote client did not send the token.",
            remediation=(
                "For fetch or withdrawal, set `--bench` or `AGENTIC_HIL_BENCH_URL` to the bench that accepted the job, using the same scheme, host, effective port and base path.",
            ),
            do_not=("Do not edit the saved bench address to send the token to another endpoint.",),
        ),

        # Shared bench access and jobs
        "unauthorized": ErrorRemedy(
            meaning="The request carries no Authorization: Bearer token of a bench user, or one the bench does not hold, so nothing on this resource is answered. Every request is answered this way while the bench's users file is one other accounts can read, or is not a users document.",
            remediation=(
                "Send the token the bench operator issued to you as Authorization: Bearer, from AGENTIC_HIL_BENCH_TOKEN where the client reads it.",
                "Ask the bench operator to issue a new token if you have none; the bench keeps only a digest, so a lost token cannot be recovered.",
                "On the bench machine, `agentic-hil server token add <user>` issues a token. If the users file, server/users.yaml under the state root, is readable by other accounts, run chmod 600 on it, then try again.",
            ),
            do_not=("Do not put the token in a URL, a query string or a command's arguments, and do not send a token that was issued to someone else.",),
        ),
        "forbidden_device": ErrorRemedy(
            meaning="The bench's users file does not give this user what the request needs: the submit role, each device the plan reaches, or a flash the user's deny list withholds. A drain or a recover needs the admin role instead, from any peer that reaches the bench. The bench refuses a device the user may not use and a device the bench does not have in the same way, so the refusal does not say which it is.",
            remediation=(
                "Ask the bench operator whether your user holds the submit role, the devices this plan reaches, and whether a deny entry withholds flash from you.",
                "Send the plan again once the operator has granted what it needs; a plan that names only configured devices you hold is not refused for rights.",
            ),
            do_not=("Do not try other device names to learn which devices the bench has, and do not send a plan under another user's credential.",),
        ),
        "job_token_invalid": ErrorRemedy(
            meaning="The job token in the Agentic-HIL-Job-Token header does not belong to this job.",
            remediation=("Use the job ID and token from the same submission response.",),
            do_not=("Do not use another submitter's job token or retry the same incorrect token.",),
        ),
        "job_not_found": ErrorRemedy(
            meaning="The requested job resource is not available.",
            remediation=("Use the resource Location from the submission response and check the job ID.",),
            do_not=("Do not invent a job ID or assume a missing resource has run successfully.",),
        ),
        "queue_full": ErrorRemedy(
            meaning="The job queue has no admission capacity at present.",
            remediation=("Wait for Retry-After before retrying the submission with the same Idempotency-Key.",),
            do_not=("Do not flood the queue with new keys for the same submission.",),
        ),
        "artifact_unreferenced": ErrorRemedy(
            meaning="The submitted plan does not reference this artifact path.",
            remediation=("Upload a missing relative artifact path named by the plan and submission response.",),
            do_not=("Do not send configuration files or arbitrary workspace contents as artifacts.",),
        ),
        "artifact_already_uploaded": ErrorRemedy(
            meaning="An artifact has already been accepted for this job path.",
            remediation=("Continue with the existing upload, or submit a new plan when different bytes are required.",),
            do_not=("Do not try to overwrite accepted job artifacts.",),
        ),
        "artifact_missing": ErrorRemedy(
            meaning="The job did not receive all required artifacts within its allowed upload time.",
            remediation=("Submit the plan again with all required artifacts available.",),
            do_not=("Do not assume a partly uploaded job held a queue position or ran.",),
        ),
        "principal_unverified": ErrorRemedy(
            meaning="The job carried no verified owner, so the bench expired it before any worker could run it.",
            remediation=("Submit the plan again while authenticated as a user this bench knows.",),
            do_not=("Do not assume an expired job without a verified owner ran or held a queue position.",),
        ),
        "job_finished": ErrorRemedy(
            meaning="The job has already ended and cannot be withdrawn.",
            remediation=("Fetch its report with the job token to inspect the outcome.",),
            do_not=("Do not retry withdrawal on an ended job.",),
        ),
        "job_withdrawn": ErrorRemedy(
            meaning="The job has already been withdrawn.",
            remediation=("Inspect its status and any report; submit a new job if another execution is needed.",),
            do_not=("Do not treat withdrawal as a successful hardware result.",),
        ),
        "job_expired": ErrorRemedy(
            meaning="The job has expired and cannot be withdrawn or resumed.",
            remediation=("Inspect the recorded reason and submit a new job if it is still needed.",),
            do_not=("Do not assume expiry means any hardware step passed.",),
        ),
        "job_not_ended": ErrorRemedy(
            meaning="The job is still waiting or running, so it has no report, JUnit file or evidence yet.",
            remediation=("Follow its status (GET /v1/jobs/<id> with Prefer: wait, or `agentic-hil remote submit --wait`) until its state is one that ends, then ask again.",),
            do_not=("Do not read the missing report as a pass or a failure; the job has no verdict yet.",),
        ),
        "bench_unreachable": ErrorRemedy(
            meaning="`agentic-hil remote` could not reach the shared bench, or what answered was not the bench server's API: `backend_error` says which.",
            remediation=(
                "Check the address in `--bench` or `AGENTIC_HIL_BENCH_URL`, and that `agentic-hil serve` runs on the bench and listens where this machine can reach it.",
                "A bench that listens on 127.0.0.1 alone is reachable from the bench machine only; its operator sets `server.listen`, and `server.allowed_networks` must include this machine's network.",
                "For an `https://` bench whose certificate check failed, check that the bench certificate names the host given in `--bench` or `AGENTIC_HIL_BENCH_URL`, and that it chains to the system trust store or to the readable file `AGENTIC_HIL_BENCH_CA_FILE` names.",
            ),
            do_not=(
                "Do not read an unreachable bench as a failed run; nothing was submitted, or the job runs on and its status says how.",
                "Do not switch off certificate or host name verification to reach an `https://` bench; fix the certificate, the address or the CA file.",
            ),
        ),
        "bench_credentials_require_https": ErrorRemedy(
            meaning="The remote client refused to send a bench user or job token over plain HTTP to a peer outside loopback.",
            remediation=(
                "Set `--bench` or `AGENTIC_HIL_BENCH_URL` to the bench's HTTPS address. If the bench uses a private CA, set `AGENTIC_HIL_BENCH_CA_FILE` to its CA certificate file.",
                "If the bench is on this machine and listens on loopback without TLS, use its loopback HTTP address.",
            ),
            do_not=("Do not send bench credentials over plain HTTP outside loopback or disable certificate verification.",),
        ),
        "remote_artifact_missing": ErrorRemedy(
            meaning="The plan names an artifact that is not a file inside the directory it is submitted from, so `agentic-hil remote submit` sent nothing.",
            remediation=("Build the artifact, or run the command from the directory the plan's `image_path` values are relative to, then submit again.",),
            do_not=("Do not point the plan at a file outside the project to get round this; the bench takes only the paths its plan names.",),
        ),
        "blocked_by_incident": ErrorRemedy(
            meaning="A bench incident prevents the job from using its devices.",
            remediation=("Read the incident's recovery guidance and resolve it through the existing bench recovery flow.",),
            do_not=("Do not clear lock or incident records to force execution.",),
        ),
        "request_too_large": ErrorRemedy(
            meaning="The HTTP request exceeds the configured upload size limit.",
            remediation=("Reduce the submission size or use an appropriate bench upload allowance.",),
            do_not=("Do not omit Content-Length to evade the upload bound.",),
        ),
        "unsupported_media_type": ErrorRemedy(
            meaning="The endpoint does not accept the request's content type.",
            remediation=("Submit application/yaml or multipart/form-data for plans, and application/octet-stream for artifact PUTs.",),
            do_not=("Do not send a submission manifest or bundle instead of the plan and artifact parts.",),
        ),
        "range_not_satisfiable": ErrorRemedy(
            meaning="The requested log byte range cannot be read.",
            remediation=("Read Content-Range for the current size and request an available byte range.",),
            do_not=("Do not assume the log contains bytes beyond its reported size.",),
        ),
        "bench_reads_unavailable": ErrorRemedy(
            meaning="This bench server runs without a provider for the open read endpoints, so the read tools at /mcp have nothing to answer from.",
            remediation=(
                "Ask the operator to start the server with the read provider of the open read endpoints (#889); the job tools at /mcp work without it.",
            ),
            do_not=("Do not read the bench through direct hardware tools or a local MCP server on the bench machine instead.",),
        ),
        "device_not_found": ErrorRemedy(
            meaning="The bench's authoritative configuration declares no device by this name.",
            remediation=("Read GET /v1/devices for the logical device names this bench declares and use one of them.",),
            do_not=("Do not address a device by its serial number, port path or CAN channel; the server names devices by their configured names.",),
        ),
        "bench_view_unavailable": ErrorRemedy(
            meaning="This server runs without a bench view, so it answers no inventory read.",
            remediation=("Use the queue, the job list and the job routes, which still answer, or start the server with `agentic-hil serve`, which provides the bench view.",),
            do_not=("Do not read the bench inventory by opening its devices directly while jobs may be running on them.",),
        ),
        CONFIG_STALE_ERROR: ErrorRemedy(
            meaning=(
                "The authoritative configuration on disk is not the one this MCP server is enforcing, so the backend it "
                "names, the devices it knows and the permissions it enforces are the ones from an older document. Which "
                "document is in `config_status.description_source`: `startup` means all of it came from the version parsed "
                "at startup, which is the normal case because the server does not reload while it runs; "
                "`description_reload` means the four device sections came from the last explicit "
                "`project_config_reload_description` (`description_reloaded_at`) while values outside those sections and "
                "permissions still came from startup (`loaded_at`). If any such values differ from the file, "
                "`restart_required_for` names them and `loaded_digest` fingerprints the effective description. Nothing "
                "failed; what an answer says and what "
                "the file says have come apart, and the file is the one an operator reads. This says the two digests differ "
                "and nothing more: not what the file now contains, and not what a restart onto it would produce."
            ),
            remediation=(
                "`config_status.state` says which of three this is, and each asks for something different: `changed` means "
                "the file on disk differs from the one this server loaded, and the steps below are for that; `missing` "
                "means the file is gone, so it has to be restored before there is anything to restart onto; `unreadable` "
                "means it is there and will not open, so it has to be made readable first.",
                "If what changed is the device description (`target`, a `debuggers`, `com_ports` or `can_buses` entry, a "
                "probe id, a COM device, a baudrate), call `project_config_reload_description`. It re-reads those four "
                "sections without a restart or touching a permission. Its result names anything outside those sections "
                "that still needs a restart.",
                "Otherwise, ask the operator to restart the MCP server, then repeat the call. Say which server: the one "
                "the agent host started for this workspace, not the `agentic-hil` command line, which reads the file fresh "
                "every time and is already current. A restart is what adopts a changed permission, a changed `version`, "
                "and every section outside those four.",
                "If the restart does not come up, the startup refusal names what is wrong with the file. That is the "
                "message to report, and repairing the file is what the restart was waiting for. `agentic-hil doctor` "
                "reads the file fresh and produces the same refusal without stopping anything.",
                "Until one of the two has happened, treat what this server says about the bench as the older file's "
                "answer. Do not reconcile the difference by guessing which of the two is right: `config_status.path` "
                "names the file and `loaded_digest` versus `current_digest` says they differ.",
                "If the change was made through `project_config_set` or `project_config_create` in this session, this is "
                "the same fact those results reported as `reload_required`, not a second problem.",
            ),
            do_not=(
                "Do not carry on flashing, resetting or driving devices on the assumption that the new file is in force. "
                "It is not, and the permissions in force are the older ones, which may be wider than what the operator "
                "has just written.",
                "Do not expect `project_config_reload_description` to take a permission. It re-reads the description and "
                "nothing else, in either direction, and there is no argument that changes that; a permission the file now "
                "states is adopted by a restart and by nothing on this surface.",
                "Do not try to make the server pick the file up by editing it again, by deleting it, or by calling a "
                "configuration write tool. Those two calls are the whole of what rebinds a running server.",
                "Do not ask for a restart on `missing` or `unreadable` before the file has been restored or made readable: "
                "a restart reads the file too, and until it can there is nothing to restart onto.",
            ),
        ),
        f"config_file_not_found:{CONFIG_RUNNING_SERVER_SCOPE}": ErrorRemedy(
            meaning=(
                "The authoritative configuration this server loaded is no longer at its path. This is not a project "
                "without a configuration: this server has one, in memory, and is still enforcing it. What is gone is the "
                "file an operator would read to find out what that policy says."
            ),
            remediation=(
                "Ask the operator to put the file back at the path in `config_status.path`, or to say that its removal was "
                "intended, and then restart the MCP server. A restart before the file is back cannot succeed: there is no "
                "document to load.",
                "Report what the current policy still allows from `project_config_describe`, which answers out of the "
                "loaded policy while the file is absent: `permissions_in_force` is what is being enforced, and "
                "`document_source: loaded_policy` says it came from memory rather than from a file. `writable_keys` is "
                "empty because no configuration key can be changed while there is nothing to change.",
            ),
            do_not=(
                "Do not call `project_config_create` to replace it. A server bound to a configuration is gated by the "
                "permissions it loaded even when the file is gone, so that call is refused, and if it were not, it would "
                "replace every narrowing an operator had asked for with the generated skeleton.",
            ),
        ),
        f"config_unreadable:{CONFIG_RUNNING_SERVER_SCOPE}": ErrorRemedy(
            meaning=(
                "The authoritative configuration this server loaded is still at its path and can no longer be read, so "
                "whether it still matches what is being enforced is unknown. Unknown is not unchanged. The server keeps "
                "enforcing the version it loaded."
            ),
            remediation=(
                "Report `config_status.backend_error`: it names what the read failed on (a permission on the file or a "
                "directory above it, a path component that is no longer a directory, bytes that are no longer UTF-8).",
                "Ask the operator to make the file readable again and only then restart the MCP server, so that what is "
                "enforced and what can be read are the same document. A restart before the file is readable again cannot "
                "succeed: startup has to read it too.",
            ),
            do_not=(
                "Do not treat an unreadable file as an unchanged one and carry on as if the answers were current.",
            ),
        ),
        "installation_broken": ErrorRemedy(
            meaning=(
                "An upgrade stopped part way and this installation did not survive it. The check that produced this ran "
                "the same import the `agentic-hil` console script runs, through the same interpreter, after the package "
                "manager had stopped, and it failed: the package is gone. The console script itself usually is not, "
                "because it lives in a scripts directory rather than in the package's own, so `agentic-hil` still starts "
                "and dies with `ModuleNotFoundError: No module named 'agentic_hil'`. Nothing about the bench, the "
                "configuration or any board changed; what is missing is the software that talks to them."
            ),
            remediation=(
                "Run the line in `reinstall_command` on this result. It is the whole repair, and it is written for this "
                "machine: the interpreter that owns the installation and the extras `installed_extras` found before the "
                "upgrade started, because those were read while the metadata naming them still existed.",
                "Run it with the agent host closed. It reinstalls the same installation an MCP server would be running "
                "out of, and on Windows a file mapped as a running image cannot be replaced.",
                "Then run `agentic-hil --version` to confirm the console script answers again, and start the agent host, "
                "which loads the server from the repaired installation.",
                "If the reinstall reports that it cannot write where the old installation was, run it with the same "
                "scope the installation was created with, which for a per-user installation is `--user`.",
            ),
            do_not=(
                "Do not report this as an upgrade that failed and leave it there. The distinction this result draws is "
                "the whole of its content: an upgrade that fails normally leaves the previous release working, and this "
                "one did not.",
                "Do not retry the upgrade to get out of this. There is no installation left for an upgrade to move, and "
                "the manager will resolve against an environment that no longer has the package in it.",
                "Do not delete the scripts directory, the environment or the leftover console script to clean up first. "
                "The reinstall replaces what it needs to, and a hand-cleared PATH entry is one more thing to put back.",
            ),
        ),
        "upgrade_failed": ErrorRemedy(
            meaning=(
                "The package manager that owns this installation ran and did not finish, and the installation it was "
                "going to replace is still the one that was there. The second half is measured rather than assumed: once "
                "the manager had stopped, the same import the `agentic-hil` console script performs was run through the "
                "same interpreter, and it answered the version this process was already running. So nothing was replaced, "
                "nothing is half replaced, and the bench, the configuration and every board are exactly as they were; "
                "`previous_version` and `version` on this result are the same number, and `installation_intact` says so. "
                "Why it stopped is the manager's own account: `install` carries it when the manager produced any output, "
                "and `exception_type` with `detail` when the manager could not be run at all. The usual reasons are an "
                "index or a network that could not be reached, a TLS-intercepting proxy re-signing the connection to the "
                "index, a package manager that is broken or no longer where it was, and a release that was withdrawn "
                "between the resolution and the download."
            ),
            remediation=(
                "Read `install.stderr` on this result. That is the manager saying why it stopped, in its own words, and "
                "for most of these it is the whole diagnosis. The human rendering prints it as a literal block, so it is "
                "on the screen without `--json`; if there is no `install` at all, `exception_type` and `detail` say that "
                "the manager could not be started or did not return in time, which is a different thing from a manager "
                "that ran and refused.",
                "If this result carries `certificates`, the cause was a TLS-intercepting proxy and this command has "
                "already answered it once by itself: that clause says which store was tried and what came of it, and "
                "`next_steps` carries the one step measured for this machine. Read that clause and do what its `next_steps` "
                "says before anything else here, which is not always to install a CA: a retry against this machine's own "
                "store can get past the proxy and then fail for a reason of its own, and there the store already worked and "
                "the step is to keep it rather than to change it. A failure that carries no `certificates` met no proxy, so "
                "no trust store is the answer to it.",
                "Otherwise deal with the reason `install.stderr` gives and run the upgrade again. Nothing was removed, so "
                "there is nothing to undo first and the second attempt starts exactly where the first one did.",
                "If the upgrade keeps failing, close the agent host and follow the "
                "[installation guide](https://github.com/agentic-hil/agentic-hil/blob/master/docs/installation.md) "
                "to repair the installation in place. The installer uses the package manager again, recognises the "
                "same certificate signatures, retries against this machine's own store, and re-registers the agents "
                "from the repaired installation.",
            ),
            do_not=(
                "Do not report this as a broken or a half-replaced installation. Those are two other answers, "
                "`installation_broken` and `installation_changed_after_failed_upgrade`, and this is the one where the "
                "probe found the previous release still loading. Telling an operator their bench is down when it is "
                "running sends them to a reinstall that nothing here needs.",
                "Do not reach for a switch that turns certificate verification off, on any manager. This project offers "
                "none, anywhere, and does not name one: a trust failure it could not answer is a CA to install, not a "
                "check to remove. TROUBLESHOOTING.md section 1 is the rest of it.",
                "Do not uninstall the package, delete the environment, or force a reinstall to give the next attempt a "
                "clean start. Nothing was removed by this failure, and the working installation this result names is the "
                "one such a cleanup destroys.",
                "Do not retry through `sudo pip` or `pip install --break-system-packages` because a system Python refused "
                "the install. That message is the distribution saying the interpreter is not yours to write into; `uv` "
                "and `pipx` install into environments of their own and need no exception.",
            ),
        ),
        "installation_changed_after_failed_upgrade": ErrorRemedy(
            meaning=(
                "An upgrade stopped part way, and it had already changed the files on disk before it stopped. The check "
                "that produced this ran the same import the `agentic-hil` console script runs, through the same "
                "interpreter, after the package manager had failed, and it loaded a version that is neither gone nor the "
                "one this process is running: the run replaced part of the installation and then exited non-zero. The "
                "server in memory is still the previous release named in `previous_version`; the disk is the other one in "
                "`version`. Because a failed run produced it, the on-disk version is not one to adopt by restarting onto "
                "it, even though it loads."
            ),
            remediation=(
                "Run the line in `reinstall_command` on this result. It restores a whole installation of a known version "
                "with the extras `installed_extras` recorded before the upgrade started, which is the way out of a "
                "half-changed tree rather than trusting whichever files the failed run happened to leave.",
                "Run it with the agent host closed. It replaces the installation an MCP server would be running out of, "
                "and on Windows a file mapped as a running image cannot be replaced.",
                "Then run `agentic-hil --version` to confirm which release answers, and start the agent host, which loads "
                "the server from the repaired installation.",
            ),
            do_not=(
                "Do not restart the agent host to pick up the version now on disk. It came from a run that reported "
                "failure, so the installation may be incomplete in ways a version number does not show, and a restart "
                "would put that half-changed tree into service.",
                "Do not report this as an upgrade that succeeded, or as one that failed and left the previous release "
                "working. Neither is true: the manager failed, and the previous release is no longer what is on disk.",
            ),
        ),

        # Installation and upgrades
        "upgrade_blocked_by_pin": ErrorRemedy(
            meaning=(
                "The package manager holds this installation at one exact version, so the upgrade command it was given "
                "cannot move it and did not. `uv tool upgrade` reports that as success (exit code 0 with the reason on "
                "stderr) because for it, nothing to do is not a failure. The version this installation runs is unchanged; "
                "`previous_version` and `version` on this result are the same number, and that is what makes this a "
                "refusal rather than an upgrade. The pin comes from the requirement the installation was created with: "
                "`uv tool install \"agentic-hil==X.Y.Z\"` records `==X.Y.Z` and every later `uv tool upgrade` honours it."
            ),
            remediation=(
                "{reinstall_first_step}",
                "Run the command in `reinstall_command` on this result. It is the one that clears the pin *and* rebuilds "
                "this installation as it stands: `installed_extras` says which extras were found, `with_packages` names "
                "every package `uv`'s own receipt records as installed alongside this one, and `recorded_python` names the "
                "interpreter the install recorded when it recorded one. Reinstalling without any of them removes it: on a "
                "bench with `can` that silently takes CAN support away, and on one created with `--with pytest` it "
                "uninstalls pytest. The hint `uv` prints names the bare distribution and would do exactly that, so use "
                "ours and not that one.",
                "Then run `agentic-hil --version` to confirm the number moved, and start the agent host, which loads the "
                "new server. Nothing was restarted or reloaded by this attempt; there is nothing new to load yet.",
                "Later upgrades work normally: the reinstall records an unpinned requirement, so `agentic-hil upgrade` "
                "moves the installation from then on.",
            ),
            do_not=(
                "Do not report this as an upgrade, and do not ask the operator to restart anything on the strength of it. "
                "The installation still runs the version it ran before, with that version's behaviour and its refusals.",
                "Do not run `uv tool install agentic-hil@latest` from `uv`'s own hint. It names the distribution alone, "
                "and `uv` records the requirement literally, so it uninstalls whatever `[pyocd]` or `[esptool]` brought in "
                "and every package the receipt records beside it: a bench installed with `--with pytest` loses pytest, "
                "and `Uninstalled 5 packages` is the only notice it gets.",
                "Do not have Agentic HIL rewrite the installation on the operator's behalf, and do not reach for "
                "`--force` to make the pinned upgrade take. Which version a machine runs is the operator's decision; a "
                "pin can be deliberate, and an upgrade that replaces an installation nobody asked it to replace is a "
                "bigger surprise than the one being reported here.",
            ),
        ),
        "upgrade_blocked_by_recorded_option": ErrorRemedy(
            meaning=(
                "The package manager resolved nothing to install and the index publishes a newer release than the one "
                "installed, so the two disagree, and this installation's own receipt says why: `held_back_by` names what "
                "was recorded for it. A `uv tool install --exclude-newer <date>` writes that date into the receipt, and "
                "every later `uv tool upgrade` resolves as of it and prints `Nothing to upgrade` however many releases "
                "have appeared since; `uv` records the option whether it was given as a flag or through the environment, "
                "and offers no command that clears it. A recorded exact `==` requirement does the same thing when the "
                "manager does not say so in words; a `>=` or `~=` floor never does, because a floor resolves to whatever "
                "the index offers above it, and an installation created with one is not reported here at all. Nothing was "
                "changed: no command capable of replacing this installation ran. What was refused is the release itself, "
                "which is why this exits non-zero: `version` is what is installed, `newest_release` is what the index "
                "publishes, and the difference between them is the whole of this result."
            ),
            remediation=(
                "{reinstall_first_step}",
                "Run the command in `reinstall_command` on this result. It records this installation again from what it "
                "is given, without the recorded option, and it carries what the installation already has: the extras in "
                "`installed_extras`, the packages in `with_packages` that the receipt records beside it, and the "
                "interpreter in `recorded_python` where one was recorded.",
                "Then run `agentic-hil --version` to confirm the number moved, and restart the agent hosts, which is what "
                "loads the new server. Nothing was restarted or reloaded by this attempt.",
                "If the option was deliberate, this result is the confirmation that it is still in force and what it now "
                "costs: `newest_release` is the release it is holding out. Leaving it is a decision, not a fault.",
            ),
            do_not=(
                "Do not report this as an installation that is already current. The manager said it had nothing to "
                "install; the index says there is a newer release, and reading the first as the second is exactly what "
                "left a bench a release behind believing it was on the newest one.",
                "Do not run `uv tool upgrade` again, with or without `--reinstall`, to make it take. It resolves through "
                "the recorded option every time, and it is the option rather than the resolution that has to change.",
                "Do not have Agentic HIL rewrite the installation on the operator's behalf. A recorded option can be "
                "deliberate policy about which releases this machine takes, and which release a bench runs is the "
                "operator's decision.",
            ),
        ),
        "permission_denied:allow_upgrade": ErrorRemedy(
            meaning=(
                "`permissions.allow_upgrade` is false in the authoritative configuration, so this server may not replace "
                "the installation it is running out of. Nothing was attempted and the installed version is unchanged. It "
                "is a decision about who performs the maintenance of this bench's software, not about which release it "
                "should be on."
            ),
            remediation=(
                "Report the refusal, name `permissions.allow_upgrade`, and say which file carries it. The operator opens "
                "it by editing that file; you cannot, and `project_config_set` writes only `false` into a permission.",
                "The command line does the same job for a person and needs no permission at all: `agentic-hil upgrade` "
                "from any directory. It preserves the extras the installation was created with, and it is not refused "
                "because this server is running: it names this server under `restart_required_by` and the host restart "
                "is what adopts the new release.",
                "`agentic-hil --version` beside this result's `running_version` is how an operator checks whether a newer "
                "release is even the difference they are chasing.",
            ),
            do_not=(
                "Do not run `uv tool upgrade`, `pipx upgrade` or `pip install --upgrade` through a shell instead. This is "
                "the same action the configuration just refused, taken where the operator cannot see or audit it, and "
                "the bare forms of those commands drop the extras this bench was installed with.",
                "Do not ask for `allow_upgrade` to be turned on as a precondition for the work in hand. Whatever was "
                "being done is not blocked by the version; if it genuinely is, say which behaviour you need and let the "
                "operator decide about the upgrade separately.",
            ),
        ),
        "upgrade_in_open_run": ErrorRemedy(
            meaning=(
                "`server_upgrade` was called while something holds this bench: a declared run, an open COM or CAN "
                "session, a debug session, or another process on this machine. Those holds were taken under the release "
                "this server is running, and replacing the code underneath them would move the rules during the run they "
                "govern: the same objection as changing a permission mid-run. Nothing was replaced and the holder was "
                "not disturbed."
            ),
            remediation=(
                "Finish the run and close it with `bench_run_stop`, stop any COM or CAN session with "
                "`com_session_stop` / `can_session_stop` and any debug session with `debug_stop_session`, then repeat the "
                "upgrade.",
                "`bench_run_status` says whether a run is open on this server; `held_devices` and `device_holds` in this "
                "refusal name what is held whoever holds it, including another process.",
                "Nothing was lost by the refusal. The installation is untouched and the upgrade is exactly as available "
                "after the run as it was before it.",
            ),
            do_not=(
                "Do not end a run early only to get the upgrade through. The run is holding a board for a reason, and no "
                "release is urgent enough to abandon hardware in an unconfirmed state.",
                "Do not run the package manager through a shell to get past this. That is the same replacement without "
                "the check, under measurements that were started on the code being replaced.",
            ),
        ),
        "upgrade_through_plugin_update": ErrorRemedy(
            meaning=(
                "This server is the copy of Agentic HIL that the Claude Code plugin bundles and runs from its own folder, so "
                "`server_upgrade` cannot change what it runs. A package install would land in the plugin's private "
                "environment, which that copy never imports from, and a restart would load the same bundled code again. "
                "Nothing was installed or downloaded, and the version this server runs is unchanged."
            ),
            remediation=(
                "Report `running_version` from this result as the version this server runs, and name the Claude Code plugin "
                "as the thing that changes it.",
                "Ask the operator to update the plugin itself. Its bundled copy changes only when the plugin is updated, "
                "so that update is the only upgrade this server can have.",
            ),
            do_not=(
                "Do not install agentic-hil with `pip`, `uv` or `pipx` into the plugin's environment, or anywhere else, to "
                "make this server newer. The bundled copy does not import from there, so the install changes nothing this "
                "server runs, and a restart would load nothing new.",
                "Do not retry the upgrade on this server. The answer is the same every time it is asked here.",
            ),
        ),
        "upgrade_cli_only_on_host": ErrorRemedy(
            meaning=(
                "This host is Windows, where the operating system refuses to delete a file that is mapped as a running "
                "image, and this server is running out of the very installation an upgrade would replace. A package "
                "manager that removes the environment before rebuilding it fails on that delete part way through and "
                "leaves neither the old installation nor the new one, so nothing was attempted. The alternative, a helper "
                "that swaps the files after this server exits, was rejected: it outlives the result that announced it, so "
                "a failure would have nobody to report to and would produce exactly the half-replaced environment this "
                "refusal exists to prevent."
            ),
            remediation=(
                "Ask the operator to run `agentic-hil upgrade` at a shell. It runs as a separate process, so the "
                "environment it replaces is not the one it is running out of; it upgrades through the manager that owns "
                "the installation and keeps the extras it was created with; and it moves the launcher on PATH aside first, "
                "so the copy that used to fail against a mapped image lands.",
                "That command is not refused because this server is running. It names this server under "
                "`restart_required_by`, which says what is left to do: restart the host, which is what loads the new "
                "release. Report `running_version` from this result as the version still in force until that has happened.",
            ),
            do_not=(
                "Do not retry this tool after closing a run or a session. The refusal is about the platform, not about "
                "what the bench is doing, and it will be the same answer every time on this host.",
                "Do not reach for `uv tool install --force` or delete the environment to work around the lock. Removing "
                "an environment around a live process is the outcome being refused here, not a way past it.",
            ),
        ),
        "upgrade_manager_not_established": ErrorRemedy(
            meaning=(
                "The upgrade could not tell which package manager holds the installation this process runs out of: the "
                "environment directory in `prefix` could not be listed, so whether uv's receipt is in it is unknown. Each "
                "manager's upgrade command replaces the installation, and the one a guess would have run crosses a "
                "recorded exact pin without reading it, so no manager was run. The installation, its version and its "
                "extras are as they were."
            ),
            remediation=(
                "Read `prefix` and `python` on this result: the environment directory that could not be listed, and the "
                "interpreter running out of it.",
                "Have the operator make that directory listable by the account that ran the upgrade; it is usually a "
                "permission or an ownership change on the directory itself.",
                "Run the same upgrade again. With the directory readable, the owning manager is established and it is the "
                "one that runs.",
            ),
            do_not=(
                "Do not upgrade with `pip install --upgrade` or `uv pip install --upgrade` instead. On a uv tool "
                "installation that crosses a recorded exact pin without reading it, reports success, and leaves uv's "
                "receipt naming the old requirement.",
                "Do not reinstall the package or delete the environment to get past this. Nothing was changed, and the "
                "installation works as it did.",
            ),
        ),
        "upgrade_manager_not_found": ErrorRemedy(
            meaning=(
                "The package manager that holds this installation is known, `manager` names it, and it is not on PATH "
                "for the process that ran the upgrade, so it could not be run. Nothing was run and nothing was changed: "
                "the installation, its version and its extras are as they were."
            ),
            remediation=(
                "Put the manager in `manager` on PATH for the process that runs the upgrade, and run the upgrade again. "
                "At a shell that is the shell's own PATH. Over MCP it is the environment the agent host started this "
                "server with, so the host has to be started again from an environment that has it.",
                "If the manager was removed from this machine, install it again first. The installation `python` runs "
                "out of still belongs to it, and only it upgrades that installation with what it recorded.",
            ),
            do_not=(
                "Do not upgrade with another manager, or with pip, in its place. A different manager replaces the "
                "installation without the pin, the extras or the packages the owning one recorded for it.",
                "Do not reinstall the package to get past this. Nothing was changed, and the installation works as it "
                "did.",
            ),
        ),

        # Project configuration and agent setup
        "config_file_not_found": ErrorRemedy(
            meaning=(
                "This workspace has no authoritative configuration, so there is no bench, no permission and no state "
                "directory for the call to use. It is the first wall a new project hits, not a fault."
            ),
            remediation=(
                _CONFIG_MISSING_MCP_ROUTE,
                _CONFIG_MISSING_SHELL_ROUTE,
                _CONFIG_MISSING_WHAT_IT_WRITES,
                _CONFIG_MISSING_REPORT_AND_ASK,
            ),
            cli_remediation=(
                _CONFIG_MISSING_SHELL_ROUTE,
                _CONFIG_MISSING_MCP_ROUTE,
                _CONFIG_MISSING_WHAT_IT_WRITES,
                _CONFIG_MISSING_REPORT_AND_ASK,
            ),
            do_not=(
                "Do not write the configuration by hand, and do not drive the hardware another way while the project has "
                "none. A missing configuration is the absence of policy, not permission to act without it.",
                "Do not delete or move an existing configuration to reach this state. What comes back is the generated "
                "skeleton, so it throws away every narrowing the operator had asked for and gives you nothing you did not "
                "already have.",
            ),
        ),
        "config_invalid": ErrorRemedy(
            meaning=(
                "The authoritative configuration was found and read and does not match the schema this Agentic HIL "
                "enforces, so nothing was loaded: no bench, no permission, no state directory. `field` is the dotted key "
                "the refusal is about and `path` the file it is in. There are two ways to get here and they have opposite "
                "fixes. One is a mistake in the file, and `rejected_fields` (the keys this schema does not define), "
                "`allowed_fields` (the keys it does), `allowed_values` and `expected_type` are what locate it. The other "
                "is that a newer Agentic HIL wrote this file: `written_by_release` says which release added the keys, "
                "`installed_version` says what is running here, and the summary says so in words. Nothing was changed on "
                "either route."
            ),
            remediation=(
                "Read `written_by_release` first. When the refusal carries it, the file is not wrong and there is nothing "
                "in it to correct: a newer Agentic HIL than the one reading it wrote those keys. Run `agentic-hil "
                "upgrade` on this machine and start Agentic HIL again.",
                "Otherwise fix the file at `field` in `path`. `rejected_fields` names the keys that were thrown out, "
                "`allowed_fields` the keys that section accepts, and a misspelling is usually visible between the two. "
                "`allowed_values` and `expected_type` do the same job where the key is right and what it holds is not.",
                "`agentic-hil schema` prints the whole schema this installation validates against, which is the "
                "authority on what a section may carry when the two field lists are not enough.",
                "Nothing is loaded, so nothing needs recovering and no hardware was touched. Run `agentic-hil doctor` "
                "once the file is corrected or the upgrade is done; it parses the file fresh and reports the next thing "
                "that is wrong with it.",
            ),
            do_not=(
                "Do not delete the offending keys to make a newer release's file load here. They are the policy that "
                "release wrote, and dropping them silently narrows or widens a bench nobody reviewed; upgrade the "
                "installation instead.",
                "Do not write the configuration again from scratch to get past this. `agentic-hil init --force` replaces "
                "the whole file, every narrowed permission included, so it throws away the operator's own decisions in "
                "order to fix one key.",
            ),
        ),
        "config_schema_invalid": ErrorRemedy(
            meaning=(
                "The configuration schema this installation ships is not itself a valid JSON Schema, so no configuration "
                "can be checked against it. The fault is in the installation: the configuration at `path` was never "
                "validated, and nothing in it caused this. `schema_error` is the schema check's own account."
            ),
            remediation=(
                "Reinstall Agentic HIL through the package manager that installed it, with the extras it was installed "
                "with. The [installation guide](https://github.com/agentic-hil/agentic-hil/blob/master/docs/installation.md) "
                "explains how to repair an existing installation in place.",
                "In a development checkout, restore `src/agentic_hil/schemas/config.schema.json` from version control; "
                "`schema_error` names what in it fails.",
                "Then run `agentic-hil doctor`, which validates the configuration against the repaired schema.",
            ),
            do_not=(
                "Do not edit the workspace configuration to get past this. It was never checked against anything.",
                "Do not copy in a schema from another release. The schema and the code that reads the configuration are "
                "one release's pair.",
            ),
        ),
        "workspace_is_home": ErrorRemedy(
            meaning=(
                "`agentic-hil init` or `agentic-hil setup` ran in the home directory, or in a directory that contains it. "
                "Both bind one authoritative configuration to the directory they run in, and home is not a project: "
                "rooted there, it would govern every project on this machine at once. Nothing was written; `setup` keeps "
                "the user-wide half it had already installed."
            ),
            remediation=(
                "Change into the project this bench belongs to and run the same command again. If the project does not "
                "exist yet, create its directory first (`mkdir my-project`, then `cd my-project`).",
                "The user-wide half needs no project: `agentic-hil agent-install --agent <agent>` installs the skill and "
                "the MCP registration for this user from any directory, home included.",
            ),
            do_not=(
                "Do not point `AGENTIC_HIL_CONFIG` at a configuration whose `workspace_root` is the home directory to get "
                "around this. It binds every project under home to one bench policy, which is what this refusal prevents.",
            ),
        ),
        "config_exists": ErrorRemedy(
            meaning=(
                "Another command wrote this project's authoritative configuration at `path` while `agentic-hil init` or "
                "`agentic-hil setup` was running: the file was not there when the command first looked, and it was there "
                "when the command came to write. Nothing was written over it."
            ),
            remediation=(
                "Run the same command again. It now finds the configuration, keeps it unchanged, and goes on to "
                "`agentic-hil doctor`.",
                "Find out what else was setting this project up at the same moment (a second terminal, a script, an "
                "agent) and let one of them finish.",
            ),
            do_not=(
                "Do not add `--force` to get past this. It regenerates the file from a fresh read and replaces the "
                "configuration the other command just wrote, every narrowed permission included, which is the "
                "operator's decision to take.",
            ),
        ),
        "schema_exists": ErrorRemedy(
            meaning=(
                "`agentic-hil schema --output` or `agentic-hil test-schema --output` named a path where a file already "
                "is, and without `--force` it is not replaced. Nothing was written."
            ),
            remediation=(
                "Read the file at `path`. If it is an earlier copy of the same schema, written by this command for an "
                "editor or a validator, run the command again with `--force` to replace it with this installation's copy.",
                "Otherwise give `--output` a path that is free, or leave `--output` off to print the schema to standard "
                "output.",
            ),
            do_not=(
                "Do not add `--force` over a file you did not write with this command. It replaces the file whole, and "
                "nothing that was in it is kept.",
            ),
        ),
        "mcp_config_exists": ErrorRemedy(
            meaning=(
                "`agentic-hil mcp-config --output` named a path where a file already is, and without `--force` it is not "
                "replaced. Nothing was written. With `--force` the file is written new, holding the agentic-hil server "
                "entry and nothing else."
            ),
            remediation=(
                "Read the file at `path`, usually the project's `.mcp.json`, before anything else: it can hold other "
                "servers the project relies on.",
                "Prefer the user-level registration, which writes no file into the project: `agentic-hil agent-install "
                "--agent <agent>`.",
                "If the file holds nothing but an earlier agentic-hil entry, run the command again with `--force`.",
            ),
            do_not=(
                "Do not add `--force` while the file holds other servers. The file is written new with the agentic-hil "
                "entry alone, and every other server in it is gone.",
            ),
        ),
        "mcp_config_conflict": ErrorRemedy(
            meaning=(
                "The agent's user-level MCP configuration at `path` already has an `agentic-hil` entry that this "
                "installation did not write and cannot attribute to itself; `existing_command`, where present, is what "
                "that entry runs. It was left untouched, no registration was written, and `--force` does not apply to it."
            ),
            remediation=(
                "Report the conflict to the operator, naming the file in `path` and what the entry runs in "
                "`existing_command`, and stop. Whether that entry stays, is replaced or is removed is the operator's "
                "decision.",
                "Once the operator has resolved it in their own file, run the same command again; it then registers the "
                "trusted launcher.",
            ),
            do_not=(
                "Do not edit the file or remove the entry yourself and run the command again. The entry decides which "
                "program an agent hands the hardware gate to, and it belongs to the operator.",
                "Do not add `--force`. It never replaces an entry this installation did not write.",
            ),
        ),
        "skill_conflict": ErrorRemedy(
            meaning=(
                "A skill file already stands at `target_path`, and it is not the Agentic HIL skill this installation "
                "writes. It was left untouched, nothing was installed, and `--force` does not apply to it."
            ),
            remediation=(
                "Report the conflict to the operator, naming the file in `target_path`, and stop. What happens to a skill "
                "this installation did not write is the operator's decision.",
                "Once the operator has moved that file away, run the same command again.",
            ),
            do_not=(
                "Do not overwrite, edit or delete that file yourself and run the command again. It is someone else's "
                "skill, and nobody has decided to replace it.",
                "Do not add `--force`. It never replaces a skill this installation did not write.",
            ),
        ),
        "skill_exists": ErrorRemedy(
            meaning=(
                "The Agentic HIL skill at `target_path` is one this installation wrote, it carries the same version as "
                "the packaged copy at `source_path`, and its text differs: it was edited after it was written, or a "
                "development build changed the packaged text without a new version. Nothing was written."
            ),
            remediation=(
                "Compare the file at `target_path` with the packaged copy at `source_path` to see what differs.",
                "If the difference is not wanted, run the same command again with `--force`, which replaces this managed "
                "file with the packaged copy.",
                "If it is a deliberate local edit, keeping it is the operator's decision, and leaving the file as it is "
                "keeps it.",
            ),
            do_not=(
                "Do not add `--force` over a local edit without the operator's word. It replaces the file whole, and the "
                "edit is gone.",
            ),
        ),
        "unsupported_agent": ErrorRemedy(
            meaning=(
                "The agent named in `agent` or `agents` is not one this installation knows, so it has no skill "
                "directory, MCP configuration format or setup paths for it. Nothing was written. `allowed_agents` lists "
                "the agents it does know, by the name each has here."
            ),
            remediation=(
                "Run the same command again naming one of `allowed_agents`. Each also answers to its common aliases, "
                "such as `claude` for `claude-code`.",
                "For an agent outside that list that reads skills from a directory, `agentic-hil skill-install --agent "
                "<name> --target <path of its skill file>` writes the skill there. Registering the MCP server with that "
                "agent is a step the operator takes in the agent's own configuration; `agentic-hil mcp-config` prints the "
                "command and arguments an entry needs.",
            ),
            do_not=(
                "Do not name a listed agent that the agent in use is not, to get past this. The skill and the "
                "registration would land where that other agent looks, and the agent in use would read neither.",
            ),
        ),
        "agent_permissions_unreadable": ErrorRemedy(
            meaning=(
                "The agent's settings file at `path` cannot be used as it stands: it is not a JSON object, or, for "
                "Claude Code, its `permissions` entry is not an object or its `permissions.deny` entry is not a list. The "
                "file belongs to the agent and the operator, so it was left exactly as it was: no write refusal was added "
                "to it by `init --agent` or `setup`, and none was taken back from it by `uninstall`."
            ),
            remediation=(
                "Open the file at `path` and find what is wrong with it: a syntax error, or one of those two entries "
                "holding another type.",
                "Have the operator repair it in place, keeping the rules and settings it already holds.",
                "Run the same command again.",
            ),
            do_not=(
                "Do not delete or replace the file to get past this. It holds the operator's own settings and rules for "
                "that agent, and a new file throws them away.",
            ),
        ),
        "agent_mcp_config_invalid": ErrorRemedy(
            meaning=(
                "The agent's own MCP configuration at `path` could not be used to register the Agentic HIL server: it "
                "does not parse (a TOML or JSON syntax error), its server table (`mcp` for opencode, `mcpServers` for "
                "Claude Code) is not an object, or the Agentic HIL managed markers in Codex's `config.toml` are "
                "malformed, duplicated or hold no `agentic-hil` table. `parse_error`, where present, is the parser's own "
                "account. The file belongs to the agent and the operator, so it was left exactly as it was and nothing "
                "was registered. The Agentic HIL configuration is not involved and nothing in it needs to change."
            ),
            remediation=(
                "Open the file at `path` and find what the summary names: the syntax error (`parse_error` gives its "
                "line where the parser reported one), the server table holding another type, or the managed marker "
                "lines that do not pair up.",
                "Have the operator repair it in place, keeping the servers and settings it already holds.",
                "Run the same command again.",
            ),
            do_not=(
                "Do not delete or replace the file to get past this. It holds the operator's own settings and servers "
                "for that agent, and a new file throws them away.",
            ),
        ),
        "agent_project_record_unreadable": ErrorRemedy(
            meaning=(
                "A project bound through `AGENTIC_HIL_CONFIG` outside the projects directory has to be named in "
                "`external-projects.json` before a write refusal is written for it, and that record did not read as the "
                "record it has to be: it could not be opened, is not JSON, or is not a JSON object whose `configurations` "
                "is a list of absolute paths. A record that may name projects and cannot be read is no ground to write "
                "rules from, so this project was not recorded, no deny rule was written, and the file was left untouched. "
                "`path` is the record that did not read, and `reason` says how: `unopenable`, `not_json` or "
                "`wrong_shape`. A copy can stand beside each configuration root, so `write_path`, the record this "
                "user's commands write to, is reported apart and may be a different, healthy file."
            ),
            remediation=(
                "Open `external-projects.json` at `path` and find what `reason` names: a file this account cannot open "
                "(`unopenable`), a syntax error (`not_json`), or an entry that is not an absolute path (`wrong_shape`).",
                "Have the operator repair that file in place, keeping every path it names: a JSON object whose "
                "`configurations` key holds a list of absolute configuration paths.",
                "Run the same command again.",
            ),
            do_not=(
                "Do not delete the record to get past this. The projects it names would read as gone, and a later setup "
                "would take back the write refusals that protect them.",
            ),
        ),
        "agent_project_record_unwritable": ErrorRemedy(
            meaning=(
                "A project bound through `AGENTIC_HIL_CONFIG` outside the projects directory has to be named in "
                "`external-projects.json` before a write refusal is written for it, and the record could not be written "
                "at `path`; the summary carries the error. No deny rule was written, because a rule for a project the "
                "record does not name is one a later run reads as nobody's and takes back."
            ),
            remediation=(
                "Read the error in the summary: it says why the write was refused, a permission, a read-only location, "
                "or no usable configuration root at all.",
                "Have the operator make the directory that holds `path` writable for this account, or clear the cause the "
                "error names.",
                "Run the same command again.",
            ),
            do_not=(
                "Do not write the deny rule into the agent's settings by hand. Without the record no run can tell whose "
                "it is, and a later setup takes it back.",
            ),
        ),
        "agent_project_record_unremovable": ErrorRemedy(
            meaning=(
                "`agentic-hil uninstall` took back the write refusals this installation wrote and then could not remove "
                "a record of projects it wrote, `external-projects.json`. `failed` names each file still standing, with "
                "the error that refused its removal. The record names projects and grants nothing, so what is left is a "
                "file, not a refusal in force."
            ),
            remediation=(
                "Read `failed`: each entry is a record that is still there and the error that kept it there, a "
                "permission, a read-only mount or an I/O error.",
                "Have the operator clear that cause and delete the file, or run `agentic-hil uninstall` again once it is "
                "cleared.",
            ),
            do_not=(
                "Do not read this as write refusals still in force. They were taken back before the record was reached.",
            ),
        ),
        "mcp_command_startup_failed": ErrorRemedy(
            meaning=(
                "The MCP launcher at `path` passed the filesystem checks. The `--version` probe failed to complete "
                "successfully with the version of the running installer. `reason` describes the failure. "
                "Installation stopped before writing the MCP registration."
            ),
            remediation=(
                "Run the launcher at `path` with `--version` in a shell with `PYTHONPATH` unset to inspect the failure.",
                "Repair the installation at that path or remove the stale launcher from PATH. Then rerun "
                "`agentic-hil agent-install` with the same agent.",
            ),
        ),
        "mcp_command_untrusted": ErrorRemedy(
            meaning=(
                "No Agentic HIL executable passed the check every MCP registration is written from, so nothing was "
                "registered. The launcher has to be an absolute path outside this project and outside temporary and "
                "cache directories, and stay the same file while it is checked. On Linux and macOS it also has to be a "
                "regular file or one launcher symlink to one, owned by this account or root, executable, writable by no "
                "other account, in a directory owned by this account or root. `rejected_candidates` names every launcher "
                "that was tried and why each failed. A refusal of one path carries `path`; an executable refused for its "
                "owner, its write access or a missing execute bit adds `untrusted_because`, `mode`, `uid` and `gid`; a "
                "launcher whose parent directory belongs to an account other than this one or root adds `directory`, "
                "naming that parent directory, with its `mode` and `uid`; a launcher symlink whose target resolves "
                "through another symlink adds `target`."
            ),
            remediation=(
                "Read `rejected_candidates`, or `path` and the fields beside it, for the reason each launcher failed.",
                "A launcher in the project, a temporary directory or a cache (a `uvx` or one-off run) cannot be "
                "registered: install Agentic HIL persistently with `uv tool install agentic-hil` or `pipx install "
                "agentic-hil`, and run the command again from that installation.",
                "For an owner or a mode, have the operator fix what the refusal names: give the file at `path`, or the "
                "directory at `directory`, to this account, `chmod go-w` the file where other accounts can write it, "
                "and `chmod +x` it where it is not executable. Then run the command again.",
                "A launcher that changed while it was checked was being replaced at that moment; run the command again "
                "once the installation has finished.",
            ),
            do_not=(
                "Do not register the bare command name or a relative path in the agent's configuration by hand. Which "
                "program it starts would then depend on the directory and PATH the agent happens to have.",
                "Do not point the registration at a copy inside the project. The project is the one tree the hardware "
                "gate cannot trust.",
            ),
        ),
        "permission_denied:allow_config_description_write": ErrorRemedy(
            meaning=(
                "A field-wise configuration change reached a description key (what the bench is), and "
                "`permissions.allow_config_description_write` is false in the authoritative configuration. `denied_keys` "
                "lists exactly which keys were refused. Nothing was written."
            ),
            remediation=(
                "Report the refusal, name `permissions.allow_config_description_write`, and say which file carries it "
                "(`path` in the refusal). Then stop; an operator decides this.",
                "Call `project_config_describe` to see which keys this configuration does leave open right now, so the "
                "part of the task that is possible is not abandoned with the part that is not.",
                "What this grant opens, and what the other one opens: MCP resource " + CONFIG_SHAPE_URI + ".",
            ),
            do_not=(
                "Do not edit the configuration with your own file tools. `agentic-hil setup` writes host deny rules "
                "against exactly that, and this refusal is the reason they exist.",
                "Do not set the grant through `project_config_set` either. It is a permission, and that call writes only "
                "`false` into a permission, never `true`, whatever `allow_config_permissions_write` says. A generated "
                "configuration grants that key, so it is very likely open here and still not a way back to this one.",
            ),
        ),
        "permission_denied:allow_config_permissions_write": ErrorRemedy(
            meaning=(
                "A field-wise configuration change reached a permission (what the bench may be told to do), and "
                "`permissions.allow_config_permissions_write` is false. That right gates every permission key in the file, "
                "not only the ones inside a `permissions:` block: the project block, each entry's own block under "
                "`debuggers`, `com_ports` and `can_buses`, and the two grants that sit directly on a section, "
                "`artifacts.allow_upload` and `debug.allow_all_symbols`. This is the deliberate half of the split: a "
                "configuration may be open for describing the bench and closed for granting, and this refusal is that "
                "state working as intended. `denied_keys` lists the refused keys. Nothing was written."
            ),
            remediation=(
                "Report the refusal, name `permissions.allow_config_permissions_write`, and stop. Granting is an "
                "operator's decision and this refusal is the answer to the request, not an obstacle in front of it.",
                "If the task was to describe the bench rather than to widen it, re-send only the description keys; "
                "`project_config_describe` says which ones are open.",
            ),
            do_not=(
                "Do not route the change through another key to reach a permission: a whole subtree, a differently "
                "spelled path. Values are scalars only and the permissions present in the document are compared before "
                "and after every write, so it fails, and it is the thing this grant exists to prevent.",
                "Do not carry out the action the permission would have allowed by another route. A debugger, serial "
                "device or CAN adapter driven outside Agentic HIL defeats the policy this refusal enforces.",
            ),
        ),
        "permission_denied:allow_recover": ErrorRemedy(
            meaning=(
                "`hardware_recover` was called and `permissions.allow_recover` is false, so this bench does not let an "
                "agent clear its incidents at all. The quarantine is unchanged and every hardware effect stays blocked "
                "until an operator recovers it from the command line. This is a bench that has decided its incidents are "
                "a person's business, and the refusal is that decision working."
            ),
            remediation=(
                "Relay `operator_command` to the operator (it is the whole line, with this incident's id already in it) "
                "together with the `quarantine_guidance` from `get_last_report` or the refusal that quarantined the bench: "
                "what was attempted, what is confirmed, what is unknown, and what to check on the board.",
                "Read the incident out with `get_last_report` and `classify_last_error` while you wait. Explaining what "
                "happened is the part of the task that is still possible.",
                "If this bench should let an agent clear the no-contact class, that is an operator's change to "
                "`permissions.allow_recover` and not one you can make: `project_config_set` writes only `false` into a "
                "permission.",
            ),
            do_not=(
                "Do not delete or edit the lease records, the quarantine markers or the recovery ledger under "
                "`state_root`. That is not recovery, it is erasing the record that a bench needs checking.",
                "Do not drive the probe, the serial port or the CAN adapter outside Agentic HIL to 'get on with it'. The "
                "quarantine exists because the physical state is unknown, and the tools are not what makes it so.",
            ),
        ),
        "permission_denied:allow_debug_execution": ErrorRemedy(
            meaning=(
                "`debug_continue`, or any other call that would resume a halted target, was refused because "
                "`permissions.allow_debug_execution` is false on this probe. A debug session may still open and the "
                "target may still be inspected while it sits halted: breakpoints, symbol reads, reads of symbol memory into an Intel HEX file and "
                "`debug_halt` all read or hold the target rather than resume it, and none of them need this grant. Only "
                "letting the core run again does. Nothing was sent to the target and the session, if one is open, is "
                "unchanged."
            ),
            remediation=(
                "Report the refusal, name `permissions.allow_debug_execution`, and say which probe it is on. Whether "
                "this bench should let an agent resume the target is the operator's decision; you cannot grant it "
                "yourself, and `project_config_set` writes only `false` into a permission.",
                "Everything a session can still do with the target halted remains available: set or clear breakpoints, "
                "read `debug_get_stop_reason`, `debug_symbol_info`, `debug_symbol_value` or `debug_dump_symbol_ihex`, and "
                "close the session with `debug_stop_session`. Finish the part of the task that only needs a halted "
                "target before asking about the rest.",
                "`project_config_describe` says whether this permission is open on the bound probe right now, so a "
                "second attempt at `debug_continue` is not how to find out.",
            ),
            do_not=(
                "Do not reach for `reset_target` or `flash_firmware` as a way around this. Both are gated by their own "
                "permissions and neither resumes the target under the debugger session this refusal is protecting.",
                "Do not drive GDB, OpenOCD or another debugger outside Agentic HIL to send the continue yourself. That "
                "reaches the exact target state this refusal withholds, outside the audit trail that would have recorded "
                "it.",
            ),
        ),
        "permission_denied": ErrorRemedy(
            meaning=(
                "The authoritative configuration does not grant this action on this entry, so nothing was locked, opened "
                "or driven and there is nothing to clean up. `permission` names the key, in the spelling the file uses "
                "and the operator's commands take: `{permission}`. This is a decision somebody made about this bench, not "
                "a fault in it and not a state that clears itself, so the same call refused now is refused on every "
                "retry until an operator moves that key."
            ),
            remediation=(
                "Report the refusal and name `{permission}`, the key it is about. That is the whole of what this surface "
                "can do about it, and it is what makes the refusal actionable for whoever owns the bench.",
                "The operator opens exactly that key from their own shell with `{grant_command} {permission}`. It leaves "
                "every other key in the file alone, and it is reachable from no tool on this server.",
                "`project_config_describe` says which permissions this entry does grant right now, so the part of the "
                "task that is possible is not abandoned along with the part that is not.",
            ),
            do_not=(
                "Do not edit the authoritative configuration to grant it. `project_config_set` writes only `false` into a "
                "permission, whatever else it may write, and a file edited with your own tools is the exact move the "
                "host deny rules `agentic-hil setup` installs exist to stop.",
                "Do not carry the action out another way. A debugger, serial device or CAN adapter driven outside "
                "Agentic HIL reaches the same hardware with the policy and the audit trail both stepped around, and that "
                "is what this refusal is for.",
                "Do not run `{reopen_command}` to get past it. That rewrites the whole file from hardware discovery, so "
                "it takes every other narrowing, the baudrate, the `resource_id`, the `state_root` and the artifact roots "
                "with it: a reset, not a repair.",
            ),
        ),
        f"permission_denied:{EXCLUSIVE_PERMISSION_SCOPE}": ErrorRemedy(
            meaning=(
                "The same `error_type` for the opposite state: `{permission}` is **true**, and this action is refused "
                "because it is. `allow_raw_debugger_commands` and `allow_mass_erase` act on flash outside the path this "
                "server validates, so while either is open a flash report's claim about what is on the device is not one "
                "this server can stand behind, and validated flashing and unrestricted debugger access are mutually "
                "exclusive policies rather than an arbitrary interlock. Nothing was sent to the target."
            ),
            remediation=(
                "Report the refusal and name `{permission}`, the key that is open and is what blocks this. Naming the "
                "wrong direction is the whole risk here: an operator told only that a permission refused this reaches "
                "for the grant, which is the one move that keeps it refused.",
                "The operator closes exactly that key from their own shell with `{revoke_command} {permission}`. No tool "
                "on this server is behind that flag, so nothing becomes unavailable by closing it, and a generated "
                "configuration leaves both of these false for this reason.",
                "`project_config_describe` reports the key's current value, so whether this bench is in that state is "
                "read rather than guessed at by trying the action again.",
            ),
            do_not=(
                "Do not ask for `{permission}` to be granted, or treat it as the missing grant. It is already granted; "
                "that is the refusal.",
                "Do not flash or erase through the raw debugger the open flag allows. That is precisely the unvalidated "
                "path whose existence made this refusal necessary.",
            ),
        ),
        RECOVERY_PHYSICAL_CHECK_ERROR: ErrorRemedy(
            meaning=(
                "`hardware_recover` was allowed to run and refused on the class of the incident, not on a permission. At "
                "least one reason this bench is quarantined for names a physical state (a flash whose outcome was never "
                "confirmed, a session that died mid-call, cleanup nobody could verify), and clearing it means saying that "
                "the board is still and holds the firmware somebody expects. That is a claim about the world, and only a "
                "person can make it. You cannot make it; you can ask for it and carry it. Pass what the operator answers "
                "as `operator_statement` and it goes into the recovery ledger as their words, relayed by you. "
                "`physical_check_reasons` names the reasons that need one, `agent_clearable_reasons` the ones that clear "
                "with no arguments at all. No grant on any bench moves that line, which is why the argument is a sentence "
                "and not a flag: a flag you could set for yourself, and a confirmation one gives oneself is not one. A "
                "reason this bench's `recovery.auto_recover` policy could settle needs neither: the automatic path runs "
                "its predicate against the board on the next hardware call. `auto_recoverable` says which case this is."
            ),
            remediation=(
                "Read `auto_recoverable` first. When it is true this bench's own recovery policy can settle the incident "
                "by running a predicate against the board (a re-read of the probe, or a verified reset into halt), and it "
                "does that on the next hardware call, not here: this tool runs no predicate, so it will not assert an "
                "unconfirmed board is fine. Retry the hardware call once and read the result.",
                "Otherwise ask the operator, in chat, and show them `quarantine_guidance` while you ask: what was "
                "attempted, what is still confirmed, what nobody on this host can know, and the `physical_check` to "
                "perform on the board. A statement about a claim the speaker was never shown is worth nothing.",
                "Call `hardware_recover` again with `operator_statement` set to what they answered, in their words. Do "
                "not compress it into a verdict: the ledger keeps the sentence, and a sentence can be audited in a way "
                "that 'the operator confirmed' cannot.",
                "When there is nobody to ask, relay `operator_command` verbatim instead. It is the exact command, with "
                "this incident's `quarantine_id` already in it, and it is what the operator runs at the bench. Say "
                "plainly that hardware effects stay blocked until then, and stop there.",
            ),
            do_not=(
                "Never invent an `operator_statement`. A line that reflects no actual operator utterance is a false "
                "ledger record with you named in it as the actor who cleared the bench, and the next person to read that "
                "ledger has no way to tell it from one somebody really said.",
                "Do not strengthen what you were told on the way through. 'It should be fine' is not 'the board is "
                "powered down and still', and the ledger has to carry the difference.",
                "Do not retry the hardware call to 'clear' the incident. The bench's own recovery policy already tried "
                "whatever it could verify without an operator, before this refusal existed.",
                "Do not clear the state files under `state_root` by hand, and do not ask the operator to. The routes "
                "above are the supported ones and they keep the ledger line saying who cleared what, and on what.",
            ),
        ),
        f"{RECOVERY_PHYSICAL_CHECK_ERROR}:{AUDIT_BROKEN_SCOPE}": ErrorRemedy(
            meaning=(
                "`hardware_recover` was allowed to run and refused because a reason this incident names is a broken audit "
                "trail (`audit_broken_reasons`). No `operator_statement` clears that, with or without one passed: the "
                "statement would be written into the very ledger whose failure raised the incident. Only the operator's "
                "own command clears it, and `operator_command` is that command with this incident's `quarantine_id` in it."
            ),
            remediation=(
                "Show the operator `quarantine_guidance` and relay `operator_command` verbatim. They check the board and "
                "run it at a shell on this host; that is the one route that clears this incident.",
                "Say plainly that hardware effects stay blocked until they have run it, and stop there. Once they say it "
                "is done, `hardware_lease_status` shows whether anything still stands.",
            ),
            do_not=(
                "Do not ask the operator for a statement to pass back here, and do not call again with one. No statement "
                "clears this reason, so the call answers the same refusal.",
                "Do not run the command yourself or invent the operator's confirmation. It attests a physical state only a "
                "person can speak for.",
                "Do not clear the state files under `state_root` by hand, and do not ask the operator to.",
            ),
        ),
        "config_changed": ErrorRemedy(
            meaning=(
                "The authoritative configuration changed after this incident was recorded: `recorded_config_sha256` is the "
                "digest it was recorded under and `current_config_sha256` the one this server holds now. The recorded "
                "configuration defined the resources, permissions and limits the incident happened under; clearing it "
                "under another one would clear an incident nobody has assessed against the change, so nothing was cleared."
            ),
            remediation=(_CONFIG_CHANGED_MCP_ROUTE, _CONFIG_CHANGED_SHELL_ROUTE),
            cli_remediation=(_CONFIG_CHANGED_SHELL_ROUTE, _CONFIG_CHANGED_MCP_ROUTE),
        ),
        CONFIG_WIDENING_ERROR: ErrorRemedy(
            meaning=(
                "A field-wise configuration change tried to write something other than a narrowing into a permission. A "
                "generated configuration starts with every permission granted but the two that refuse flashing while they "
                "are true, and the one direction `project_config_set` "
                "leaves is narrowing, so an agent writes `false` into a permission and never `true`. Two cases share this "
                "error because for a caller they are one fact: nothing here turns a permission on. Either the request "
                "carried a permission value that was not `false`, and `widened_keys` names those keys as the request spelled "
                "them, including a `true` sent to a permission that is already `true` and would have moved nothing; or the "
                "resulting document would have granted more than the current one, and `widened_keys` names the paths that "
                "would have opened, read out of the document before and after rather than out of the request. Nothing was "
                "written in either case, including the parts of the same call that were narrowings: a change is applied "
                "whole or not at all."
            ),
            remediation=(
                "If the intent was to narrow the bench, re-send the call with `false` values only; a call that mixes the "
                "two is refused for the widening and loses the narrowing with it. Narrowing is the one direction open "
                "here, and it is made on the operator's word.",
                "If a permission really has to come back, that is a person's decision at the command line: "
                "`{grant_command} <key>` opens that one permission in the file as it stands, and `{reopen_command}` "
                "regenerates the configuration from attached hardware at the generated defaults again. Report which "
                "permission is needed and why, name the key, and stop.",
                "`project_config_describe` says what this configuration grants right now, so the report names the actual "
                "gap rather than a guess at one.",
            ),
            do_not=(
                "Do not close a permission and reopen it later to work around something. You cannot: this refusal covers a "
                "permission you narrowed yourself a moment ago exactly as it covers one you never touched.",
                "Do not look for another key, another spelling or another tool that reaches the same value. The comparison "
                "is made on the permissions present in the document, not on the keys the request named, so every route "
                "lands here.",
                "Do not carry out the action the permission would have allowed by another route. A debugger, serial device "
                "or CAN adapter driven outside Agentic HIL defeats the policy this refusal enforces.",
                "Do not delete or move the configuration to get a different one: a regeneration over the gap undoes every "
                "narrowing in it, which is this same widening by another route.",
            ),
        ),
        "debugger_not_executable": ErrorRemedy(
            meaning=(
                "The toolchain executable this entry names is present on this host and will not run. The path resolves, it "
                "is a regular file, and the operating system refused to execute it: either its mode withholds the execute "
                "bit, or its contents are not something this machine can run as a program. Nothing was spawned, so the "
                "bench was not touched and the board is where the last call that did reach it left it."
            ),
            remediation=(
                "Read `not_executable_reason` in the refusal, because the two cases have different repairs. "
                "`permission_denied` means the file is there and may not be executed, which is what a toolchain unpacked or "
                "copied out of an archive that did not carry its execute bit looks like: restore it with `chmod +x` on the "
                "path the refusal names, and check that the filesystem it lives on is not mounted `noexec`.",
                "`not_an_executable_image` means the file was reached and is not a program this machine can run: a script "
                "whose first line is not a shebang, an archive or installer configured instead of the binary it unpacks, or "
                "a binary built for another architecture. `file <path>` on the path the refusal names says which, and the "
                "fix is to point the configuration at the real binary for this machine.",
                "Correct `debuggers.<name>.executable` (or `debug.gdb_executable` where the refusal names GDB) with "
                "`project_config_set`, then run `agentic-hil doctor`, which repeats this check and reports the toolchain's "
                "version once the file runs.",
            ),
            do_not=(
                "Do not copy the toolchain binary into the workspace to get a copy you can change. A configured executable "
                "inside the workspace is repository-controlled code running as the debugger, and the configuration refuses "
                "such a path at load.",
                "Do not run the debugger by hand to get past it. The refusal is about the file this configuration names, "
                "and a different binary that happens to be on PATH would leave the bench describing a toolchain it does not "
                "drive.",
            ),
        ),
        "debugger_config_not_found": ErrorRemedy(
            meaning=(
                "OpenOCD could not find a script it was told to read, and stopped before it reached the target. "
                "`backend_error_type` says which: `interface_config_not_found` for the script "
                "`debuggers.<name>.interface_cfg` names, `target_config_not_found` for `target_cfg`, and "
                "`config_file_not_found` for a file one of them pulls in with `source [find ...]`, missing from this "
                "OpenOCD's script tree. probe_target, flash_firmware, reset_target and debug_start_session report it "
                "alike. This is OpenOCD's script, not the Agentic HIL configuration file, and the bench was not touched."
            ),
            remediation=(
                "Read the OpenOCD output, in the result or in the log at `log_path` for a debug session: it names the file "
                "it could not find.",
                "Check `debuggers.<name>.interface_cfg` and `.target_cfg` against what is installed on this machine; "
                "`agentic-hil doctor` names the entry, says of each value whether it is an OpenOCD search name or a path, "
                "and for a path whether the file is there.",
                "Set them with `project_config_set`, either to OpenOCD's own script names for this probe and target "
                "(`interface/stlink.cfg`, `target/stm32f4x.cfg`), which the installed OpenOCD resolves against its script "
                "path, or to absolute paths of the script files. A configured script path must be absolute and must live "
                "outside the workspace.",
                "If the search names do not resolve, or `backend_error_type` is `config_file_not_found`, the OpenOCD on "
                "this machine has no complete script tree where it expects one: install the scripts or a complete OpenOCD, "
                "or point `OPENOCD_SCRIPTS` at them, or name the files by absolute path.",
            ),
            do_not=(
                "Do not copy OpenOCD scripts into the repository and point the configuration at them. A script inside the "
                "workspace is repository-controlled Tcl running in the debugger, and a configured absolute path inside the "
                "workspace is refused at load for that reason.",
                "Do not write a script under the system temporary directory and point the configuration there. It is "
                "cleared without warning, so the file would describe this bench only until the next reboot, and the "
                "configuration refuses such a path at load.",
                "Do not run `openocd` directly to get past it.",
            ),
        ),
        "config_write_in_open_run": ErrorRemedy(
            meaning=(
                "A configuration write was attempted while this server holds hardware: a declared run, an open COM or CAN "
                "session, or a debug session. Those holds were taken under the policy this file states, so changing it "
                "underneath them would move the rules during the run they govern. Nothing was written and the run is "
                "untouched. The hold can also be a lease a call could not give back, which `open_holds.leases_under_incident` "
                "names: it stays registered under the incident holding it until that incident ends."
            ),
            remediation=(
                "Finish the run and close it with `bench_run_stop`, stop any COM or CAN session with "
                "`com_session_stop` / `can_session_stop` and any debug session with `debug_stop_session`, then repeat the "
                "configuration change.",
                "`bench_run_status` says whether a run is open and which devices it declared; the refusal carries the "
                "same in `open_holds`.",
                "A lease `open_holds.leases_under_incident` names belongs to no run and no session, and no stop call frees "
                "it: it goes back when the incident it is registered under ends. `agentic-hil lease-status` names that "
                "incident and whether it stands; repeat the configuration change once it shows no open lease.",
            ),
            do_not=(
                "Do not end a run early only to get the write through. The run is holding a board for a reason, and a "
                "configuration change is never urgent enough to abandon hardware in an unconfirmed state.",
            ),
        ),
        PERMISSION_CHANGE_IN_OPEN_RUN: ErrorRemedy(
            meaning=(
                "`{grant_command}` or `agentic-hil revoke` was run while something on this machine holds this bench: an MCP "
                "server with a declared run, an open COM or CAN session, a debug session, or another terminal. Those holds "
                "were taken under the permissions this file states, so opening or closing one underneath them would move "
                "the rules during the run they govern. Nothing was written and the holder was not disturbed. The same rule "
                "as `config_write_in_open_run`; a separate error type because the holder is another process, so the remedy "
                "is to find out whose it is rather than to close a run this caller has."
            ),
            remediation=(
                "`agentic-hil lease-status` names the holder (which devices are held, which frontend took them and under "
                "which process), and `open_holds` in this refusal carries the same.",
                "Let the run finish, or ask whoever holds it to close it: `bench_run_stop` for a declared run, "
                "`com_session_stop` / `can_session_stop` for a session, `debug_stop_session` for a debug session. Then "
                "repeat the command.",
                "Nothing was lost by the refusal. The file is unchanged and the permission is exactly as changeable after "
                "the run as it was before it.",
            ),
            do_not=(
                "Do not stop somebody else's run only to get the permission change through. A board mid-flash left in an "
                "unconfirmed state costs more than waiting, and no permission change is urgent enough to buy it.",
                "Do not edit the configuration by hand instead. That is the same write without the lock check, the "
                "provenance record or the validation, and it is what these commands exist to replace.",
            ),
        ),
        "config_reload_in_open_run": ErrorRemedy(
            meaning=(
                "`project_config_reload_description` was called while this server holds hardware: a declared run, an open "
                "COM or CAN session, or a debug session. Those holds name devices by their configuration entry, and the "
                "description on disk decides which physical unit each of those names means, so re-reading it mid-run could "
                "point a held name at another board. Nothing was re-read, nothing was written, and the run is untouched. "
                "The same rule as `config_write_in_open_run` and the same remedy; it is a separate error type only because "
                "this call writes nothing, and a caller should not be told it did. The hold can also be a lease a call could "
                "not give back, which `open_holds.leases_under_incident` names: it stays registered under the incident "
                "holding it until that incident ends."
            ),
            remediation=(
                "Finish the run and close it with `bench_run_stop`, stop any COM or CAN session with "
                "`com_session_stop` / `can_session_stop` and any debug session with `debug_stop_session`, then repeat the "
                "reload.",
                "`bench_run_status` says whether a run is open and which devices it declared; the refusal carries the "
                "same in `open_holds`.",
                "A lease `open_holds.leases_under_incident` names belongs to no run and no session, and no stop call frees "
                "it: it goes back when the incident it is registered under ends. `agentic-hil lease-status` names that "
                "incident and whether it stands; repeat the reload once it shows no open lease.",
                "Nothing was lost by the refusal. The file is unchanged and the reload is exactly as available after the "
                "run as it was before it.",
            ),
            do_not=(
                "Do not end a run early only to get the reload through. The run is holding a board for a reason, and a "
                "description that is one call newer is never urgent enough to abandon hardware in an unconfirmed state.",
                "Do not ask for a server restart instead. A restart under an open run is strictly worse than this refusal: "
                "it drops the run's holds without closing them.",
            ),
        ),
        "unsafe_configured_path": ErrorRemedy(
            meaning=(
                "A configured path is not the kind of object it has to be: a component of it is a symlink, or is a file "
                "where a directory was needed, or the final object is not a single-link regular file, or its parent names "
                "one place and resolves to another. The path was refused "
                "before anything was read from it or written to it, because following it would act on an object other than "
                "the one the configuration names. "
                "The last of those has no symlink in it at all and is what a packaged agent host does to this profile: an "
                "MSIX AppContainer virtualizes %APPDATA% and %LOCALAPPDATA%, so a path under either creates, opens and "
                "writes exactly as it reads while resolving onto the package's private LocalCache tree. Walking such a "
                "chain finds nothing: no reparse point, no symlink, link count 1, and samestat holds, because the "
                "indirection lives in name resolution alone. "
                "This is about what the path *is*, not about who else on the machine holds rights on it. That second "
                "question used to be asked (a Windows ACL walk and a POSIX mode/sticky-bit walk over every ancestor), and "
                "it was removed in 0.8.0: it could only ever defend against a different account on the same "
                "machine, which was never a requirement here, and it could never defend against the operator's own "
                "processes, which own these objects and can rewrite them regardless of any ACL."
            ),
            remediation=(
                "Read `resolved_parent` first when the refusal carries one: the parent of `path` resolves to that other "
                "spelling, and the resolved spelling is the one that works. Point the setting at it, or at a location "
                "outside the redirected tree. Do not go looking for a symlink; on this profile there is none to find.",
                "Read `component` when the refusal carries one: that is the part of the chain that stopped the walk, and "
                "there the object really is a symlink or a file where a directory was needed. Replace it with a real "
                "directory, or point the setting at a path that does not go through it.",
                "{safe_user_root} is a location this tool creates for itself and is a safe answer when the discovered "
                "default cannot be used. `agentic-hil init` and `project_config_create` fall back to it on their own for "
                "both the configuration and the state_root, so re-running either is usually the whole fix.",
                "This refusal is about a path, so it is deterministic: the same command with nothing changed is refused "
                "again, with a new run id and the same two spellings. Repair the setting instead. Which setting is read "
                "off `path`, against the two roots `agentic-hil doctor` prints as `config_path` and under `State root`: a "
                "`path` under the configured `state_root` (every report, log, lease and audit record is written there) "
                "means the configuration names a root this profile will not accept, and `agentic-hil init --force` (or "
                "`project_config_create`) rewrites the file with one it will. Any other `path` is one an operator set, and "
                "it is changed in the file before the command is run again.",
                "Where each file may live: MCP resource " + PLATFORM_PATHS_URI + ".",
            ),
            do_not=(
                "Do not delete or overwrite whatever stands at the named component. It is something the operator or "
                "another program put there, and the refusal is a report about the path, not a request to clear it.",
                "Do not move the authoritative configuration or state_root inside workspace_root to get past this. Both "
                "are refused there for a reason that has nothing to do with this failure: repository content would then "
                "be able to rewrite the policy that governs the hardware.",
            ),
        ),

        # Hardware leases and recovery
        "resource_quarantined": ErrorRemedy(
            meaning=(
                "A hardware resource is held by an unresolved incident, so nothing was touched. An incident is what a "
                "call leaves behind when it could not confirm what it did to the board, and it outlives the process that "
                "raised it on purpose: the record is what keeps the next caller off a bench nobody can vouch for. "
                "`cleanup_reasons` names what is unconfirmed and `quarantine_guidance` says, per reason, what was "
                "attempted, what still holds, what nobody on this host can know, and what to check on the board. "
                "`quarantine_id` identifies this incident and changes when a new one is raised."
            ),
            remediation=(
                "Read `incident_stands` first: only an incident that stands owes a signature. For one that does not, "
                "`auto_recoverable` says how the next hardware call ends it: true, that call settles it on the evidence it "
                "reads back; false, no recovery action this bench allows can, so that call stands it down unconfirmed. "
                "Either way nothing is signed, so make the call again.",
                "Where a signature is owed, read `quarantine_guidance` and check the board against it, then run "
                "`agentic-hil recover --confirm-safe-state --quarantine-id <quarantine_id>` with the id "
                "`agentic-hil lease-status` reports right now.",
                "If that id has changed since the refusal, a newer incident has replaced this one. Read `lease-status` "
                "again and sign for the incident it names, never for the one an older result carried.",
            ),
            do_not=(
                "Do not delete the coordination record to get past this. It is the only thing keeping a second caller "
                "off a board whose state nobody has confirmed, and removing it turns an incident into a silent one.",
                "Do not sign `--confirm-safe-state` without looking at the bench. The flag attests a physical state, and "
                "that is the one claim no process on this host can make on the operator's behalf.",
            ),
        ),
        "resource_quarantined:foreign_project": ErrorRemedy(
            meaning=(
                "The resource is held by an incident belonging to a different project on this machine, so this workspace "
                "cannot clear it and the advice is the opposite of the local case. `project_resource` names the owning "
                "workspace as the digest `agentic-hil lease-status` prints for it, which is how the two are matched "
                "without a path leaving either one. `auto_recoverable`, where it is present, is derived under that "
                "project's own recovery policy and probe grants rather than this one's; absent, the record was written "
                "by a version that did not record what its policy permitted, and no claim is made rather than a stale "
                "one."
            ),
            remediation=(
                "Find the workspace whose `agentic-hil lease-status` reports the same `project_resource` digest. That is "
                "the only place this incident resolves.",
                "With `auto_recoverable: true`, nothing has to be signed at all: any hardware call made in that "
                "workspace stands the incident down on its own evidence, and this bench is free straight after it.",
                "With `auto_recoverable: false`, an operator has to check the board as `quarantine_guidance` describes "
                "and run `agentic-hil recover --confirm-safe-state --quarantine-id <quarantine_id>` in that workspace.",
                "`agentic-hil lease-status` and `agentic-hil doctor` here both report it under `standing_incidents`, so "
                "the bench can be diagnosed from either side.",
            ),
            do_not=(
                "Do not run `agentic-hil recover` in this workspace expecting it to help. Recovery requires a matching "
                "project on the record and on every marker, so it answers `nothing_to_recover` here by design.",
                "Do not delete the other workspace's coordination record, and do not point this configuration at "
                "different devices to get around it. The board is shared, and the incident is about the board.",
            ),
        ),
        "resource_busy": ErrorRemedy(
            meaning=(
                "A lock this call needs is held, so nothing was driven and nothing changed. The payload says whose hold "
                "it is. A refusal that carries `resources` met the machine-wide lock of another Agentic HIL process or "
                "command (or a lock file that could not be opened at all, which `backend_error` then says), and "
                "`resources` lists what this call asked for, not who holds it. A refusal with no `resources` was refused "
                "by this server or command itself: a debugger tool while this server's own debug session holds the "
                "debugger, or a recovery while this server still holds a lease of its own."
            ),
            remediation=(
                "When the refusal carries `resources`, call `hardware_lease_status`: `owner_active` says whether a live "
                "owner holds the project, and `device_holds` names the runs holding devices. Wait for that owner to end, "
                "or stop it (`test_reactor_stop` with its handle for a plan run), then call again; the retry is safe.",
                "When a debugger tool is refused with no `resources`, this server's own debug session holds the "
                "debugger. End it with `debug_stop_session`, then call the tool again.",
                "When a recovery is refused with no `resources`, this server still holds a session or a run of its own. "
                "End it (`debug_stop_session`, `com_session_stop`, `can_session_stop` or `bench_run_stop`), then "
                "recover again.",
            ),
            do_not=(
                "Do not delete lock files to get past this. The hold belongs to a live owner, and removing it lets two "
                "owners drive one board.",
                "Do not retry in a tight loop. The hold ends when its owner ends it, and polling does not shorten it.",
            ),
        ),
        "coordination_closed": ErrorRemedy(
            meaning=(
                "The hardware coordinator this call went to has been closed, which happens only while the server or "
                "command that owns it shuts down. Nothing was locked or driven, and nothing changed."
            ),
            remediation=(
                "Start the server or the command again and make the call against the new one; the retry is safe.",
            ),
            do_not=(
                "Do not keep calling the server that is shutting down. Its coordinator does not reopen, so every call "
                "to it answers the same way.",
            ),
        ),
        "operator_confirmation_required": ErrorRemedy(
            meaning=(
                "A recovery was asked for without the operator's confirmation that the board is in a safe state, so "
                "nothing was cleared and the quarantine stands. Clearing a quarantine attests a physical state, and only "
                "a person at the bench can make that claim."
            ),
            remediation=(
                "The operator checks the board as `quarantine_guidance` describes, then runs "
                "`agentic-hil recover --confirm-safe-state --quarantine-id <quarantine_id>` with the id "
                "`agentic-hil lease-status` reports.",
                "Over MCP, `hardware_recover` carries the confirmation as `operator_statement`: ask the operator what "
                "state the bench is in and pass their answer in their words.",
            ),
            do_not=(
                "Do not confirm a safe state nobody has looked at. The confirmation is written to the recovery ledger as "
                "the operator's, and it is the one claim no process can make for them.",
            ),
        ),
        "coordination_state_invalid": ErrorRemedy(
            meaning=(
                "A coordination record this call depends on is not one it can trust, so the call stopped at that "
                "record. The fields say which record and why. `resource` names a lease or "
                "project record that could not be read (`error_class` and `errno` say what the operating system "
                "answered), that is not JSON (`backend_error`), that was written by another version, that has fields "
                "of the wrong type, or that belongs to a different unresolved project incident. A recovery says its "
                "incident markers are inconsistent. `unlockable_lock_keys` is a declared device whose lock key the "
                "machine-wide mutex does not lock, refused before the run took anything.\n\n"
                "The same type inside an `audit_error` after a hardware action is the canonical audit ledger under "
                "`state_root`: its digest sidecar is corrupted or has an invalid format, or the ledger's size disagrees "
                "with the sidecar. There the action itself already ran; what failed is its evidence, and `audit_ok` is "
                "false on the result."
            ),
            remediation=(
                "Read which record the refusal names and why: `resource` with `error_class` and `errno`, "
                "`backend_error`, or the summary.",
                "A permission, a full disk or a file another program holds open is fixed where it is, and the same call "
                "then reads the record again; nothing else has to change.",
                "A record that is corrupted, from another version or inconsistent is the operator's to judge, and "
                "`agentic-hil lease-status` and `agentic-hil recover` stop on the same record. Hand the operator the "
                "refusal as it is, with the record it names. After checking the board they run `agentic-hil recover "
                "--confirm-safe-state --retire-records`, adding `--quarantine-id <quarantine_id>` where the project "
                "record still names one: it keeps each record's bytes under `retired/`, writes the recovery ledger "
                "first, and frees the bench. The canonical audit ledger has no such route.",
                "`unlockable_lock_keys` is a defect in a device kind, not a bench fault: report it with the plan that "
                "declared the device.",
            ),
            do_not=(
                "Do not delete or hand-edit the coordination records, the canonical ledger or its digest sidecar to get "
                "past this. They are what keeps a second owner off a board nobody has confirmed, and an edited ledger is "
                "evidence that can no longer be checked.",
                "Do not move `state_root` to start from empty records. Every incident and hold under the old root would "
                "become invisible while the hardware it describes stays where it is.",
            ),
        ),
        "quarantine_id_required": ErrorRemedy(
            meaning=(
                "The recovery named no quarantine id, so nothing was cleared. A recovery signs for one incident by its "
                "id, so that a signature never clears an incident nobody looked at."
            ),
            remediation=(
                "Read `quarantine_id` from `agentic-hil lease-status` and pass it: "
                "`agentic-hil recover --confirm-safe-state --quarantine-id <quarantine_id>`.",
            ),
            do_not=(
                "Do not guess an id or reuse one from an older result. An id names one incident, and a newer incident "
                "gets a new one.",
            ),
        ),
        "resource_not_quarantined": ErrorRemedy(
            meaning=(
                "The recovery found no quarantined incident on this project, so there was nothing to clear and nothing "
                "changed. Usually another recovery or the next hardware call already cleared it between the status read "
                "and this recovery."
            ),
            remediation=(
                "Call `hardware_lease_status`. With nothing standing, carry on with the work the incident held up.",
                "An incident listed under `standing_incidents` belongs to another project and resolves only in that "
                "project's workspace.",
            ),
            do_not=(
                "Do not sign again for an incident that is no longer there, and do not delete coordination records to "
                "make the answer change.",
            ),
        ),
        "quarantine_changed": ErrorRemedy(
            meaning=(
                "The incident this recovery signed for is not the one on record, so nothing was cleared and the "
                "quarantine stands. With no `resource`, the project's incident has another id now (a newer incident "
                "replaced it) or belongs to another project. With `resource`, the incident id matched but that "
                "resource's marker is missing or disagrees with it: another state, another id, another project, another "
                "configuration, or a resource list that does not match the incident's."
            ),
            remediation=(
                "Read `agentic-hil lease-status` again, check the board against the incident it names now, and sign for "
                "that `quarantine_id`.",
                "When the refusal names a `resource`, that marker is the disagreement. If it is another project's "
                "incident on the same device, `standing_incidents` names it and it resolves in that project's workspace "
                "first.",
                "When the same id is refused again on the same `resource`, no hardware call and no `hardware_recover` "
                "reconciles that marker: hand the operator the refusal with the `agentic-hil lease-status` output. After "
                "checking the board they run `agentic-hil recover --confirm-safe-state --retire-records --quarantine-id "
                "<quarantine_id>`, which sets the marker aside with its bytes kept and writes the recovery ledger.",
            ),
            do_not=(
                "Do not edit or delete the marker to make it match, and do not sign again with the old id.",
                "Do not sign for the new id without looking at the board. A newer incident is a new state to check.",
            ),
        ),
        "recovery_audit_failed": ErrorRemedy(
            meaning=(
                "The recovery's line could not be written to the recovery ledger under `state_root`. The ledger line is "
                "written before any marker is released, so nothing was cleared: the quarantine stands under the same "
                "`quarantine_id`. `backend_error` says what the write answered."
            ),
            remediation=(
                "Fix the cause `backend_error` names (a permission, a full disk, a file held open elsewhere), then run "
                "the same recovery again with the same `quarantine_id`.",
            ),
            do_not=(
                "Do not clear the quarantine some other way. A recovery that is not in the ledger is one nobody can "
                "account for later.",
                "Do not move `state_root` to get a writable ledger. The incident lives under the old root and would only "
                "become invisible.",
            ),
        ),
        "recovery_persist_failed": ErrorRemedy(
            meaning=(
                "The recovery is in the ledger, but not every marker it releases could be written, so the quarantine "
                "stands. `backend_error` says what the write answered. A failure after the project was marked "
                "`recovery_pending` leaves it there; a failure on that mark itself leaves the project in the state it "
                "was in."
            ),
            remediation=(
                "Fix the cause `backend_error` names, then run the recovery again with the same `quarantine_id`; the "
                "retry is safe. A project left `recovery_pending` resumes from there, and the rerun's ledger line says "
                "`resumed`.",
            ),
            do_not=(
                "Do not treat the bench as recovered. Until the rerun completes, the quarantine stands.",
                "Do not delete markers to finish the recovery by hand.",
            ),
        ),
        "device_busy": ErrorRemedy(
            meaning=(
                "A physical device is held by another owner for the duration of their run. The refusal names the holder in "
                "`holder` (pid, host, frontend, and the run label when there is one) and when it took the device in "
                "`held_since`. Nothing was touched."
            ),
            remediation=(
                "Read `holder` and wait for that run, or ask its owner to finish. This is not a fault: it is the exclusivity "
                "that replaced the read permission.",
                "A refusal that carries no `holder` is the same hold by an owner whose record does not name it yet: wait for "
                "it the same way, and do not take the missing heartbeat for a hang.",
                "If waiting is the right answer, ask for it explicitly and bounded: `wait_s` on the run start. Waiting is "
                "never silent and never unbounded.",
                "A holder whose `heartbeat_age_s` is large and `holder_heartbeat_stale` is true is hung rather than busy; "
                "the hold is still real, so stop that process rather than deleting anything.",
                "A refusal that carries `held_by_com_session` is held by this server itself: a COM session on the serial "
                "line an esptool debugger flashes and resets through. Stop it with `com_session_stop` on the port that "
                "field names, make the call again, and start the session again afterwards to read what the board prints. "
                "`next_step` says the same.",
                "A power supply call refused with `held_by_com_session` or `held_by_debug_session` is held by this server's "
                "own session on a board that supply powers, and nothing was sent to the supply: stop that session with "
                "`com_session_stop` or `debug_stop_session`, as `next_step` names it, and make the call again.",
            ),
            do_not=(
                "Do not delete the lock file, and do not retry in a loop. The hold belongs to a live process; removing it "
                "would let two runs drive one board, which is the failure the mutex exists to prevent.",
            ),
        ),
        "device_lock_root_unusable": ErrorRemedy(
            meaning=(
                "This Linux machine has the shared device-lock directory `/var/lib/agentic-hil/device-locks`, which every "
                "account in the group `agentic-hil` keeps its device locks in, and this account cannot use it. `problem` "
                "says why: the directory or its parent is a link or not a directory, it lacks the setgid bit, it grants "
                "anything to others, its group may not read, write and enter it, or this account may not. Every device "
                "lock is refused until it is fixed, so nothing was touched."
            ),
            remediation=(
                "Most often this account is not in the group yet, or was added and has not logged in again: have the "
                "operator run `sudo usermod -aG agentic-hil <account>` and start a fresh login session, then make the call "
                "again.",
                "Otherwise have the operator create the directory the way `setup` names it: `sudo groupadd agentic-hil`, "
                "`sudo install -d -m 0755 /var/lib/agentic-hil` and "
                "`sudo install -d -o root -g agentic-hil -m 2770 /var/lib/agentic-hil/device-locks`.",
                "`agentic-hil doctor` names the directory, what is wrong with it and the fix, under `device_locks`.",
            ),
            do_not=(
                "Do not delete the directory to get past this while another account on the machine uses it: its holds would "
                "stop being seen, and two runs could drive one board.",
                "Do not point the device locks anywhere else. There is no override on purpose, because an override is how "
                "two sessions stop seeing each other.",
            ),
        ),
        "com_port_identity_mismatch": ErrorRemedy(
            meaning=(
                "The device name in a COM port entry currently leads to different hardware than the entry says it belongs "
                "to. `expected_serial_number` is what the configuration names and where it says so (`expected_from`); "
                "`found_serial_number` is the adapter actually behind `configured_device` right now. The port was not "
                "opened and nothing was written to it. A device name (`COM7`, `/dev/ttyACM0`) is an enumeration order "
                "rather than an identity, so attaching a second adapter or replugging in another order can hand one entry "
                "another board; this refusal is that having happened. `expected_vid`/`expected_pid` and "
                "`found_vid`/`found_pid` are the same comparison one level up, and they are present when the entry names "
                "them: a USB serial number is unique only within a vendor, so a serial that matches under a foreign vendor "
                "or product id is refused too, and an entry for an adapter that publishes no serial at all is compared on "
                "these alone."
            ),
            remediation=(
                "Read `expected_device` when it is present: the board this entry names is still attached, under that name, "
                "and the entry's `device` is simply out of date. Set `com_ports.<name>.device` to `expected_device` with "
                "`project_config_set`, or have the operator edit the configuration, then call "
                "`project_config_reload_description` and `com_session_start` again. `next_step` names the key and the value.",
                "Without `expected_device` the named board is not attached at all. Plug it in, or work on the board that is "
                "there by naming its own entry.",
                "On Linux, prefer `/dev/serial/by-id/usb-<vendor>_<product>_<serial>-ifNN` for `device`. udev builds that "
                "name from the device's own serial, so it follows the board instead of the enumeration order.",
            ),
            do_not=(
                "Do not change `serial_number`, `vid` or `pid` to the values that were found, and do not delete those keys. "
                "That turns the one check that noticed into agreement with whatever is plugged in, which is the silent "
                "wrong-board flash this refusal exists to prevent. Change the board or change `device`; the identity is not "
                "the thing to edit.",
            ),
        ),

        # Power supplies (#733)
        "com_port_reserved_for_power_supply": ErrorRemedy(
            meaning=(
                "This port is the serial link of the power supply named in `power_supply`, so it belongs to that supply "
                "and no COM session or flash capture may use it. Nothing was opened and nothing was written: the refusal "
                "came from the configuration alone, before the port was touched."
            ),
            remediation=(
                "Drive the supply through its own tools: `power_supply_status` reads it, and `power_supply_set`, "
                "`power_supply_output` and `power_supply_cycle` change it.",
                "To read what the board prints, use the `com_ports` entry of the board's own console adapter; "
                "`com_ports_list` names every configured port and what it is for.",
            ),
            do_not=(
                "Do not point another `com_ports` entry at this port's device, and do not open the port another way. Two "
                "writers on one serial line interleave their bytes, and the supply would then read commands nobody sent.",
            ),
        ),

        # Power supplies
        "power_supply_limit_exceeded": ErrorRemedy(
            meaning=(
                "A value is above the effective limit of the channel, the lower of the supply limit and the channel limit "
                "the authoritative configuration sets. `field` names the quantity, `requested` the value and `limit` the "
                "effective limit. On `power_supply_set` the value is the one asked for, or the set point already stored "
                "for a quantity the call leaves as it is, which would stay in place beside the one written; on "
                "`power_supply_output` and `power_supply_cycle` it is the set point already stored on the supply, which "
                "would reach the board the moment the output switched on. The refusal came before any write: nothing was "
                "set, no protection was armed and no output was switched."
            ),
            remediation=(
                "Ask for a value at or below `limit`. When the stored set point is what is too high, write one within the "
                "limit with `power_supply_set` first, then switch the output. A set that leaves a stored value above the "
                "limit has to write that quantity too, in the same call.",
                "If the task needs more than `limit`, report it and stop. Only the owner raises a limit, by hand in the "
                "authoritative configuration file, followed by a restart of the server.",
            ),
            do_not=(
                "Do not raise or remove the limit, and do not drive the supply another way. The limit is the bound the "
                "board's owner chose for this bench, and it holds for every way of reaching the supply.",
            ),
        ),
        "power_supply_identity_unknown": ErrorRemedy(
            meaning=(
                "The supply answered its identity query with a model or firmware this server has no verified record for. "
                "`model` and `firmware` are what the unit reported. Nothing but the identity query was sent: no set "
                "point, no protection threshold and no output command, because a command set is trusted only on the "
                "firmware it was verified on."
            ),
            remediation=(
                "Report the reported `model` and `firmware` and stop.",
                "Check that `power_supplies.<id>.type` names the supply that is actually connected to this port; a supply "
                "on the wrong port answers with its own identity.",
            ),
            do_not=(
                "Do not change `type` to another model so the call goes through, and do not drive the supply another way. "
                "What the commands of an unverified firmware do is not known.",
            ),
        ),
        "power_supply_identity_mismatch": ErrorRemedy(
            meaning=(
                "The supply on this port reported a unit serial other than the `power_supplies.<id>.idn_serial` the "
                "authoritative configuration names, so another unit of the same type is behind this port. Only the "
                "identity query was sent; nothing was set or switched. Both serials are masked in the result."
            ),
            remediation=(
                "Check which supply is cabled to this port, and connect the unit the configuration names.",
                "If the unit was replaced on purpose, the owner writes the new `idn_serial` by hand in the authoritative "
                "configuration file and restarts the server, after checking that the limits still fit the new unit.",
            ),
            do_not=(
                "Do not drive this unit through another supply entry or another way. The limits of this entry were set "
                "for the unit it names.",
            ),
        ),
        "power_supply_no_reply": ErrorRemedy(
            meaning=(
                "The supply did not answer a command within its reply window. `retry_safe` says what that leaves. It is "
                "false when this call had written a set point, a protection threshold or the output before the silence: "
                "that write may or may not have taken effect, so the supply state is unconfirmed and the call carries the "
                "cleanup reason `power_supply_state_unconfirmed`. Without a write before it, nothing on the supply was "
                "changed by this call. `cause` says what stood in the way: `no_reply` (the supply stayed silent or "
                "answered something unreadable), `port_open_failed` (its port did not open, often because another "
                "program holds it), `write_timeout` (a write on its serial line timed out), `serial_error` (the serial "
                "line failed in another way, such as a cable pulled during the call) or `not_sent` (the backend refused "
                "the command before sending it); `backend_error` carries the error itself."
            ),
            remediation=(
                "Read `last_known_output`: the last output state this call read, and when.",
                "Read `cause` and `backend_error`. A port that did not open is usually held by another program, which "
                "has to let it go before the supply can be reached.",
                "When the result carries `power_supply_state_unconfirmed`, read `quarantine_guidance` and have the owner "
                "check the supply's set points and output on the unit itself before the bench is used again.",
                "Without a write, check the cable and the port, then call `power_supply_status` once.",
            ),
            do_not=(
                "Do not retry a write in a loop. A write that got no reply may have been applied, and repeating it on an "
                "unconfirmed state does not confirm it.",
            ),
        ),
        "power_supply_readback_mismatch": ErrorRemedy(
            meaning=(
                "A value was written and the read straight after it returned something else. `requested` is what was "
                "written and `read_back` is what the supply reports now, compared exactly. The supply answered, so its "
                "state is known: it is the `read_back` value, not the request. When that value lies above the owner's "
                "limit, the result carries `read_back_above_limit` (`field`, `read_back`, `limit`) and the cleanup reason "
                "`power_supply_above_limit`, and the bench stays held until the owner has brought the unit back within it."
            ),
            remediation=(
                "Report `requested` and `read_back`.",
                "When the result carries `power_supply_above_limit`, read `quarantine_guidance` and have the owner bring "
                "the set point on the unit itself within the limit before the bench is used again.",
                "Call `power_supply_status` to read the whole channel before deciding anything else.",
                "A supply that does not hold what it was told is a fact for the owner to look at, not one to work around.",
            ),
            do_not=(
                "Do not write the value again with an offset to land on the request, and do not retry in a loop. The "
                "comparison is exact on purpose.",
            ),
        ),
        "power_supply_protection_not_armed": ErrorRemedy(
            meaning=(
                "The device-side protection could not be armed at the configured limits, so no set point was written and "
                "no output switched. `protection` names which one (`ovp` or `ocp`), `requested` the threshold asked for, "
                "`read_back` what the supply reports (null when it reports none) and `cause` why. `backend_fault`: the "
                "supply refused the thresholds and nothing was written. `readback_mismatch` and `readback_missing`: the "
                "thresholds were sent and read back wrong or not at all, so the protection state is unknown."
            ),
            remediation=(
                "This refusal is the answer to the request. Report it and stop.",
                "The owner inspects the supply and its protection settings before it is used for this again.",
            ),
            do_not=(
                "Do not retry in a loop. Every call that changes the supply arms the protection again first, and refuses "
                "again before any write.",
                "Do not drive the supply another way. That steps around the limits and the protection both.",
            ),
        ),
        "not_supported:power_supply": ErrorRemedy(
            meaning=(
                "This supply type cannot read its output state back, so this server cannot confirm an output switch and "
                "refuses `power_supply_output` and `power_supply_cycle` on it before any contact. `capability` names "
                "what is missing (`output_state`). Set points and `power_supply_status` still work. Calling again does "
                "not change that (`retry_safe: false`)."
            ),
            remediation=(
                "Report it and stop for the part of the task that switches the output.",
                "Use `power_supply_set` and `power_supply_status` for what they cover; the owner switches the output by "
                "hand.",
            ),
            do_not=(
                "Do not switch the output another way, through the port or a script. A switch nobody can read back leaves "
                "the board's power state unknown.",
            ),
        ),
        "not_supported:unbound_power_supply": ErrorRemedy(
            meaning=(
                "The configured supply's type has no backend in this build, so this server cannot drive it. Nothing was "
                "sent to the supply and its port was not opened. Calling again does not change that (`retry_safe: false`)."
            ),
            remediation=(
                "Read `supply_type`: it is the type the configuration names for this supply.",
                "Report it and stop. Support for a supply type comes with a release of this server, not from "
                "configuration.",
            ),
            do_not=(
                "Do not retry the tool with other arguments. No argument binds a backend.",
                "Do not drive the supply another way, through its serial port or a script of your own.",
            ),
        ),
        "permission_denied:power_supply_limits": ErrorRemedy(
            meaning=(
                "Writes on this channel are refused before contact because the authoritative configuration sets no limit "
                "for one or more of the keys `missing_limits` names. A limit is never defaulted, never taken from the "
                "supply's capability range and never taken from its present set point. Nothing was sent to the supply."
            ),
            remediation=(
                "This refusal is the answer to the request. Report it and stop, naming every key in `missing_limits`.",
                "Only the owner writes these limits, by hand in the authoritative configuration file, and then restarts "
                "the Agentic HIL server, because the power_supplies section is read only at startup.",
                "`power_supply_status` still reads the supply in the meantime, and says the same in "
                "`writes_refused_reason`.",
            ),
            do_not=(
                "Do not propose, estimate or derive a value for a limit, whether from the capability range, the present "
                "set point or a datasheet.",
                "Do not drive the supply another way.",
            ),
        ),
        "adapter_start_failed": ErrorRemedy(
            meaning=(
                "The program the `adapters` entry names in `executable` could not be started. No command was sent, so "
                "nothing on the instrument changed."
            ),
            remediation=(
                "Read the summary for what the operating system said, and check that `executable` exists on this host "
                "and may be run by the account the server runs under.",
                "The owner corrects `executable` or `args` by hand in the authoritative configuration file and restarts "
                "the server.",
            ),
            do_not=(
                "Do not start the program yourself to drive the instrument. The limits of this entry hold only for "
                "commands that go through the server.",
            ),
        ),
        "adapter_process_exited": ErrorRemedy(
            meaning=(
                "The adapter program ended while the server still expected an answer from it. `exit_code` is the code it "
                "ended with, and `stderr` holds what it wrote there, when it wrote anything. The session is over. "
                "`output_off_confirmed` is false when this server could not confirm that the instrument's output is off."
            ),
            remediation=(
                "Read `exit_code` and `stderr`. They are the program's own account of why it stopped.",
                "When `output_off_confirmed` is false, have the owner check the output on the instrument itself before "
                "the bench is used again.",
                "Once the cause is fixed, call `adapter_status`. It starts the program again and checks the "
                "instrument's identity first.",
            ),
            do_not=(
                "Do not repeat a driving call in a loop. The last command may have reached the instrument before the "
                "program ended.",
            ),
        ),
        "adapter_timeout": ErrorRemedy(
            meaning=(
                "The adapter program did not send a complete line in time: `start_timeout_s` bounds the first answer "
                "after the start, `self_test_timeout_s` the answer to a self-test and `reply_timeout_s` every other one. A "
                "late line could be taken for the answer to "
                "another command, so the session was ended. `output_off_confirmed` is false when the output was told to "
                "switch off on the way, because no answer after the missing one can be trusted to confirm it."
            ),
            remediation=(
                "When `output_off_confirmed` is false, have the owner check the output on the instrument itself before "
                "the bench is used again.",
                "Check that the instrument is powered and connected, and read `stderr` for what the program says about "
                "it.",
                "If the program is only slow, the owner raises the timeout the summary names by hand in the "
                "authoritative configuration file and restarts the server.",
            ),
            do_not=("Do not repeat a driving call in a loop. The command that got no answer may have taken effect.",),
        ),
        "adapter_reply_oversized": ErrorRemedy(
            meaning=(
                "The adapter program sent a line longer than 4096 bytes, which no answer of this protocol is. The line "
                "was not used and the session was ended."
            ),
            remediation=(
                "Check that the program writes only the instrument's answers to stdout, one line for each query. "
                "Progress and log text belong in a file of the program's own.",
                "When `output_off_confirmed` is false, have the owner check the output on the instrument itself before "
                "the bench is used again.",
            ),
            do_not=("Do not take a value from the cut line. Where it ends is not where the answer ends.",),
        ),
        "adapter_reply_malformed": ErrorRemedy(
            meaning=(
                "The adapter program sent a line that is not a valid answer to the command: a measurement that is not a "
                "number, an identity without its four fields, an output state other than 0 or 1, an error queue "
                "entry without a code, text that is not ASCII, an empty line, a line no query asked for, or an "
                "empty error queue in place of an answer. Which line "
                "answers which command is no longer known, so the session was ended."
            ),
            remediation=(
                "Read the summary for the command and the line that came back.",
                "Check that the program answers queries only, with exactly one line each, and writes nothing else to "
                "stdout.",
                "When `output_off_confirmed` is false, have the owner check the output on the instrument itself before "
                "the bench is used again.",
            ),
            do_not=("Do not read a value out of the malformed line. It is not known which command it belongs to.",),
        ),
        "adapter_identity_mismatch": ErrorRemedy(
            meaning=(
                "The instrument behind the adapter program reported a manufacturer, model or serial number other than "
                "the `identity` the authoritative configuration names. Nothing was set or switched on it, and the "
                "program was ended. Serial numbers are masked in the result."
            ),
            remediation=(
                "Check which instrument is connected, and connect the unit the configuration names.",
                "If the unit was replaced on purpose, the owner writes the new `identity` by hand in the authoritative "
                "configuration file and restarts the server, after checking that the limits still fit the new unit.",
            ),
            do_not=(
                "Do not change `identity` to what was found so the call goes through, and do not drive this unit "
                "through another entry. The limits of this entry were set for the unit it names.",
            ),
        ),
        "adapter_output_unconfirmed": ErrorRemedy(
            meaning=(
                "The instrument was told to switch its output and did not confirm it: the output query answered the "
                "other state, or gave no usable answer. After a switch-off, or at the end of a session, the output may "
                "still be on. Inside a run the adapter is then refused with `resource_quarantined` until the run ends. "
                "`bench_run_stop` ends the run and fails with this error when the ending it made was not confirmed. The "
                "next session asks the instrument before it changes anything, and is refused with `adapter_output_on` "
                "while the output is on."
            ),
            remediation=(
                "Have the owner look at the output on the instrument itself and switch it off there if it is still on.",
                "Read `instrument_errors` and `stderr` for what the instrument or the program said about the switch.",
                "If a run is still open, end it with `bench_run_stop`; that gives the adapter back and proves nothing "
                "about the output. `adapter_status` then reads the output in a new session.",
            ),
            do_not=(
                "Do not take the output for off because the command was sent. Only the answer to the output query says "
                "so.",
                "Do not touch the wiring or drive the adapter again before the output is known to be off, whether or not "
                "the run has ended.",
            ),
        ),
        "adapter_output_on": ErrorRemedy(
            meaning=(
                "The adapter's output is on where the call needs it off. A self-test is not started while the output is "
                "on. A call that changes the signal is not sent when the output was on before this session switched it: "
                "an earlier session may have ended without its output confirmed off, or somebody switched it at the "
                "instrument. Nothing was changed."
            ),
            remediation=(
                "Check whether the board is meant to see the signal. If nobody put it there on purpose, tell the owner.",
                "Switch the output off with `adapter_output` and `on: false`, which reads it back, then make the call "
                "again.",
            ),
            do_not=("Do not take the value at the terminal for one this session set. Another session or a person chose it.",),
        ),
        "adapter_value_not_set": ErrorRemedy(
            meaning=(
                "The output was to be switched on, and no value has been set or ramped successfully in this session "
                "since it began or since the last range was selected. The instrument may still hold a value from "
                "before, which was never held to the limits of this entry. Nothing was sent."
            ),
            remediation=(
                "Set the value the board is to see with `adapter_set_value`, or start a ramp with `adapter_ramp`, then "
                "switch the output on.",
                "Select the range first: `adapter_select_range` makes a value set before it count no longer.",
            ),
            do_not=("Do not pick a value only to get past this refusal. It reaches the board as soon as the output is on.",),
        ),
        "adapter_no_measurement": ErrorRemedy(
            meaning=(
                "The instrument answered a measurement with one of the numbers SCPI reserves for having none, so the "
                "result carries no `value`. `reason` is `not_a_number` for 9.91E37 or NAN, `overflow` for 9.9E37 and "
                "`negative_overflow` for -9.9E37. `instrument_errors` holds what the instrument said about it, when it "
                "said anything. The session is still open."
            ),
            remediation=(
                "Read `instrument_errors` for the cause the instrument gives.",
                "Check that the range fits the signal and that the output and the wiring are as the measurement needs "
                "them, then measure again.",
            ),
            do_not=("Do not report the number from the summary as a voltage or a current. It is a marker.",),
        ),
        "adapter_instrument_error": ErrorRemedy(
            meaning=(
                "The instrument put one or more entries on its error queue. `instrument_errors` lists each with its "
                "`code` and `text`, in the order the instrument gave them. An entry read after the command belongs to "
                "that command, which may have taken effect in part or not at all. `refused_query` names a query the "
                "instrument refused to answer; an output state it asked for is then unknown, and `output_on` is null. An entry already waiting when the "
                "session was opened came from before it: the command was then not sent, unless it was the one that "
                "switches the output off."
            ),
            remediation=(
                "Look up each code of `instrument_errors` in the instrument's manual.",
                "Call `adapter_status` before the next driving call. The queue has been read, so what it reports next "
                "is new.",
                "A queue that still held entries after 32 readings ended the session. Have the owner check the "
                "instrument itself.",
            ),
            do_not=("Do not treat the command as done. The instrument said that something about it failed.",),
        ),
        "adapter_self_test_failed": ErrorRemedy(
            meaning=(
                "The instrument ran its self-test and answered with a code other than 0. `self_test_code` is that code; "
                "what it stands for is in the instrument's manual."
            ),
            remediation=(
                "Report `self_test_code` and stop the part of the task that relies on this instrument.",
                "The owner looks the code up in the manual and inspects the instrument.",
            ),
            do_not=(
                "Do not go on driving the board from an instrument that failed its own test. What it puts out is not "
                "known to be what it was told.",
            ),
        ),
        "adapter_stderr_output": ErrorRemedy(
            meaning=(
                "The adapter program wrote text to stderr, and the call found nothing else wrong. `stderr` holds the "
                "text and `stderr_truncated` says whether it was cut. The command was sent and answered and the session "
                "is still open. The call fails all the same, because a program says there what its answers on stdout do "
                "not. Text written between two calls is reported by the next one."
            ),
            remediation=(
                "Read `stderr` and decide from it whether the result of the call can be used.",
                "If the text is harmless progress output, change the program so that it writes it to a file of its own "
                "instead.",
            ),
            do_not=(
                "Do not repeat a driving call only to get a result without the text. The command already ran.",
            ),
        ),
        "adapter_limit_exceeded": ErrorRemedy(
            meaning=(
                "A value is outside the limits the authoritative configuration sets for this adapter. `quantity` names "
                "what was asked for, `requested_value` the value and `limit` the bound it crosses. For a ramp the start "
                "and the target are both held to the limits. Nothing was sent to the instrument."
            ),
            remediation=(
                "Ask for a value within the limits.",
                "If the task needs more than `limit`, report it and stop. Only the owner changes a limit, by hand in "
                "the authoritative configuration file, followed by a restart of the server.",
            ),
            do_not=(
                "Do not change or remove the limit, and do not drive the instrument another way. The limit is the bound "
                "the board's owner chose for this bench.",
            ),
        ),
        "not_supported:adapter": ErrorRemedy(
            meaning=(
                "The `adapters` entry does not list what the call asked for. `capability` names it: a range, a fault, a "
                "quantity without limits, or `faults` when the entry lists no fault at all. Nothing was sent to the "
                "instrument. Calling again does not change that (`retry_safe: false`)."
            ),
            remediation=(
                "Use a range, a fault or a quantity the entry lists.",
                "If the instrument can do it and the task needs it, report it and stop. The owner adds the name by hand "
                "in the authoritative configuration file and restarts the server.",
            ),
            do_not=("Do not replace it with another fault or range and report it as the one asked for.",),
        ),
        COM_PORT_BUSY_ERROR: ErrorRemedy(
            meaning=(
                "The server holds the serial port's device lock, but the operating system refused the exclusive open. "
                "The holder is outside the server's lock domain. It may use another account's lock directory, an older "
                "installation's home directory, or a tool that takes no device lock. Same-domain holders are refused "
                "earlier as `device_busy`. The summary identifies the server's machine or account lock directory. "
                "`configured_device` is the device name that was tried. No handle was created and nothing was written."
            ),
            remediation=(
                "Look outside the lock directory named in the summary. Check another account with a separate lock "
                "directory, an older installation using its home directory, or a tool that takes no device lock. "
                "On Linux, `fuser -v <device>` or `lsof <device>` can identify the holder.",
                "Wait for the holder to finish or have it close the port. A holder in this server's lock domain is "
                "reported as `device_busy` before the open.",
                "Retry the session once the port is free. The bench was never blocked: `retry_safe` is true and there is "
                "nothing to recover.",
            ),
            do_not=(
                "Do not run `recover --confirm-safe-state` over this. No lease was quarantined and no board state is in "
                "question; signing for a physical state nobody disturbed teaches the signature to mean nothing.",
                "Do not work around it by pointing the entry at a different device name. The other name is a different "
                "board, and a stimulus sent to the wrong board is the failure the port identity check exists to prevent.",
            ),
        ),
        f"{COM_PORT_BUSY_ERROR}:{FLASH_CAPTURE_SCOPE}": ErrorRemedy(
            meaning=(
                "The server holds the capture port's device lock, but the operating system refused the exclusive open "
                "before the flash. The holder is outside the server's lock domain. It may use another account's lock "
                "directory, an older installation's home directory, or a tool that takes no device lock. Same-domain "
                "holders are refused earlier as `device_busy`. The summary identifies the server's machine or account "
                "lock directory. `configured_device` is the device name that was tried. Nothing was flashed or reset."
            ),
            remediation=(
                "Look outside the lock directory named in the summary. Check another account with a separate lock "
                "directory, an older installation using its home directory, or a tool that takes no device lock. "
                "On Linux, `fuser -v <device>` or `lsof <device>` can identify the holder.",
                "Wait for the holder to finish or have it close the port. A holder in this server's lock domain is "
                "reported as `device_busy` before the open.",
                "Then call `flash_firmware` again with the same `capture`. Nothing was flashed, so the retry starts from "
                "nothing.",
            ),
            do_not=(
                "Do not run `recover --confirm-safe-state` over this. No lease was quarantined and the board was not "
                "touched.",
                "Do not point the entry at a different device name to get the port opened. The other name is a different "
                "board.",
            ),
        ),

        # Serial ports and capture
        "com_port_not_bound": ErrorRemedy(
            meaning=(
                "A configured `com_ports` entry names a port and no device, so there is nothing to open. `field` names the "
                "key that is empty. The entry exists because the project declared this port (its name, its baudrate and "
                "its permissions) before any bench was attached: `agentic-hil init` writes the project profile's ports "
                "that way when discovery found no board. Nothing was contacted and nothing is in doubt.\n\n"
                "It is deliberately not `com_port_not_configured`, which means the project declares no such port at all. "
                "There the caller or the plan named a port that does not exist; here both are right and the bench is not "
                "filled in, and telling an operator their plan referenced an unconfigured port sent them to look for a "
                "mistake that was not there."
            ),
            remediation=(
                "Plug the board in and run `project_config_adopt_hardware`. It fills `com_ports.<name>.device` in "
                "from the attached hardware, together with the serial number and USB ids that make the name checkable, "
                "and it fills in the probe and the toolchain path in the same call.",
                "If the port is not the probe's own virtual COM port, run `agentic-hil com-ports` to see what this host "
                "has and name the device yourself. On Linux prefer the `/dev/serial/by-id/...` name, which survives a "
                "replug.",
                "Nothing needs recovering: `retry_safe` is true, no handle was created and no line was driven.",
            ),
            do_not=(
                "Do not delete the entry to make the refusal go away. The entry is the project's statement that this bench "
                "has a `dut_uart` at this baudrate with these permissions, and a plan that names it is correct; removing "
                "it turns a precise refusal back into `com_port_not_configured`.",
                "Do not point it at whichever device happens to be free. A serial device name is an enumeration order, so "
                "a guess is a stimulus sent to whatever board took that name.",
            ),
        ),
        "com_port_not_configured": ErrorRemedy(
            meaning=(
                "The `port_id` names no entry under `com_ports` in the authoritative configuration, so there was nothing "
                "to open. Nothing was opened, contacted or written. `configured_ports` lists the names this configuration "
                "does declare. A name that is declared but has no `device` yet is answered with `com_port_not_bound` "
                "instead, so this refusal means the name in the call is not one the project declares."
            ),
            remediation=(
                "Call the tool again with one of the names in `configured_ports`. A name copied from a test plan or an "
                "older configuration that is not in that list is the mistake to fix.",
                "If the port really belongs to this project, the authoritative configuration has to declare it under "
                "`com_ports`, which is the operator's file to change; `agentic-hil com-ports` lists the devices this host "
                "has to bind it to.",
            ),
            do_not=(
                "Do not pass a device name (`COM7`, `/dev/ttyACM0`) as `port_id`. The tools reach a port only by its "
                "configured name, which is what ties it to its permissions and its identity check.",
            ),
        ),
        "com_port_open_failed": ErrorRemedy(
            meaning=(
                "Opening the configured device failed, so no session was started. `backend_error` is the line the open "
                "failed with, and `likely_causes` reads it: on a POSIX host a permission refusal (`EACCES`) means this "
                "user may not open the device node. On Windows a port another program holds is refused here too, because "
                "that refusal carries no number to tell it apart; on POSIX the same case is `com_port_busy`. No session "
                "was registered and the port is not held for it. With `retry_safe` true the failed open left no handle "
                "behind. With `cleanup_error` present, a handle the failed open left standing would not close, and that "
                "is recorded under `cleanup_reasons`."
            ),
            remediation=(
                "Read `backend_error` and `likely_causes` first: they say whether the device is missing, held by another "
                "program, or closed to this user.",
                "On Linux, a permission refusal is fixed by adding the user to the group that owns the device (`dialout` "
                "on Debian and Ubuntu, `uucp` on Arch and Fedora) and logging in again; `ls -l` on the device shows its "
                "group.",
                "A missing device means the adapter is unplugged or the host lists it under another name: plug it in, and "
                "`agentic-hil com-ports` shows what this host lists right now. On Windows, close the terminal, IDE serial "
                "monitor or flashing tool that holds the port.",
                "After deep sleep or reset, use `wait_present_s` on the plan's `uart_open` (plan format v8) to wait for "
                "identity verification and retry a safe open failure when the USB device is gone or still coming up.",
                "With `cleanup_error` present, call `com_session_start` again once the cause is fixed: that open is what "
                "settles the recorded handle, since the operating system refuses it if the handle is really still held.",
            ),
            do_not=(
                "Do not switch the entry to a different device just because that one opens. A device name is an "
                "enumeration order, so another name that opens is usually another board.",
            ),
        ),
        f"com_port_open_failed:{FLASH_CAPTURE_SCOPE}": ErrorRemedy(
            meaning=(
                "Opening the COM port a `flash_firmware` `capture` names failed, before the flash: nothing was flashed and "
                "the target was not reset. `backend_error` is the line the open failed with, and `likely_causes` reads it. "
                "No session was registered. With `cleanup_error` present, a handle the failed open left standing would not "
                "close, and that is recorded under `cleanup_reasons`."
            ),
            remediation=(
                "Read `backend_error` and `likely_causes` first: they say whether the device is missing, held by another "
                "program, or closed to this user. On Linux a permission refusal is fixed by the group that owns the device "
                "(`dialout` or `uucp`) and a new login; a missing device by plugging the adapter in, with `agentic-hil "
                "com-ports` showing what this host lists.",
                "Then call `flash_firmware` again with the same `capture`. Nothing was flashed, and with `cleanup_error` "
                "present the capture's open in that call is also what settles the recorded handle.",
            ),
            do_not=(
                "Do not switch the entry to a different device just because that one opens. A device name is an "
                "enumeration order, so another name that opens is usually another board.",
            ),
        ),
        "serial_backend_not_available": ErrorRemedy(
            meaning=(
                "pyserial, the backend Agentic HIL reaches serial ports through, could not be imported in the process that "
                "answered. `backend_error` is the import's own line with its type: `ModuleNotFoundError` means the package "
                "is not installed in that environment, any other type means it is installed and failed inside its own "
                "imports. Nothing was opened or contacted. Under `available_com_ports` or `com_ports` this is only the "
                "host listing missing; a `com_ports` entry that names hardware (`serial_number`, `vid`, `pid` or "
                "`resource_id`) is then refused by `com_session_start` as `com_port_identity_unverified` with the identity "
                "status `backend_unavailable`, not with this type."
            ),
            remediation=(
                "Install Agentic HIL with its runtime dependencies into the environment that answered, the one the MCP "
                "server or the `agentic-hil` command runs from. pyserial is one of those dependencies, so a complete "
                "install brings it.",
                "Restart the MCP server afterwards, so that it runs on the installed package, then call the tool again. "
                "The `agentic-hil` command needs no restart: run it again.",
                "If `backend_error` is not `ModuleNotFoundError`, pyserial is present and broken: reinstall it in that same "
                "environment.",
            ),
            do_not=(
                "Do not install pyserial into a different Python environment than the one that runs the server. The "
                "server imports only from its own interpreter, so the refusal stays exactly as it is.",
            ),
        ),
        "com_port_discovery_failed": ErrorRemedy(
            meaning=(
                "Enumerating the host's serial ports raised an operating system error, so this is a listing that could "
                "not be taken, not a finding that no port is attached. `backend_error` is that error. Nothing was opened. "
                "While enumeration fails, a `com_ports` entry that names hardware cannot be checked against what is "
                "behind its device name, and `com_session_start` refuses it as `com_port_identity_unverified`."
            ),
            remediation=(
                "List again with `com_ports_list` or `agentic-hil com-ports`. `likely_causes` names a USB serial driver "
                "whose state changed during discovery, and a second listing a moment later shows whether that has passed.",
                "If every listing fails, look at the host's USB serial driver rather than at the configuration: reconnect "
                "the adapter, or reinstall its driver.",
            ),
            do_not=(
                "Do not remove `serial_number`, `vid` or `pid` from a `com_ports` entry so that it opens without the "
                "check. The listing is what proves the device name still leads to the right board, and a failed listing "
                "proves nothing either way.",
            ),
        ),
        "com_port_identity_unverified": ErrorRemedy(
            meaning=(
                "This `com_ports` entry names its hardware, so it is opened only after the host confirms that its device "
                "name still leads to that hardware, and that check could not run. It is not a mismatch: nothing was found "
                "to be the wrong board, there was no way to tell. The port was not opened and nothing was written. "
                "`identity.status` says which way the check had no answer: `backend_unavailable` (the host's serial ports "
                "could not be listed), `port_not_enumerated` (the listing does not name this device exactly once), "
                "`serial_unknown` (the port reports no serial number to compare) or `usb_ids_unknown` (the port reports "
                "no USB vendor and product id while the entry names them). `retry_safe` is true."
            ),
            remediation=(
                "Read `identity.status` and `identity.summary`, and restore the check that status names: install the "
                "serial backend for `backend_unavailable`; plug the board in, or check that `device` is the name this host "
                "lists for it, for `port_not_enumerated`; use an adapter and driver that report the missing serial or USB "
                "ids for `serial_unknown` and `usb_ids_unknown`.",
                "Then call `com_session_start` again. Nothing was touched, so there is nothing to recover.",
                "If the board is itself the USB serial device and disappears from the host during deep sleep or reset, "
                "use `wait_present_s` on the plan's `uart_open` (plan format v8) in place of a fixed `delay`. The window "
                "covers both identity verification and retries for a USB device that is still coming up.",
            ),
            do_not=(
                "Do not delete `serial_number`, `vid` or `pid` from the entry to get it opened. Drop them only if the "
                "entry genuinely names no fixed board; removing them to silence this refusal opens a name that nothing "
                "checks.",
            ),
        ),
        f"com_port_identity_unverified:{FLASH_CAPTURE_SCOPE}": ErrorRemedy(
            meaning=(
                "The COM port a `flash_firmware` `capture` names could not be checked against the hardware its entry names, "
                "so it was not opened and the flash was not started: nothing was flashed and the target was not reset. It "
                "is not a mismatch, there was no way to tell. `identity.status` says which check had no answer."
            ),
            remediation=(
                "Read `identity.status` and `identity.summary`, and restore the check that status names: install the serial "
                "backend for `backend_unavailable`; plug the board in, or check that `device` is the name this host lists "
                "for it, for `port_not_enumerated`; use an adapter and driver that report the missing serial or USB ids for "
                "`serial_unknown` and `usb_ids_unknown`.",
                "Then call `flash_firmware` again with the same `capture`. Nothing was touched, so there is nothing to "
                "recover.",
            ),
            do_not=(
                "Do not delete `serial_number`, `vid` or `pid` from the entry to get it opened. Removing them to silence "
                "this refusal opens a name that nothing checks.",
            ),
        ),
        "com_reader_start_failed": ErrorRemedy(
            meaning=(
                "The port was opened, but the background reader that buffers its input could not be started, so the "
                "session was not kept. The port was closed again and `cleanup_confirmed` is true. Nothing was written to "
                "the line by this call, although the open applied the entry's `assert_dtr` and `assert_rts` as every "
                "open does. `backend_error` says why the reader would not start."
            ),
            remediation=(
                "Call `com_session_start` again: the port was closed cleanly, so a new start begins from nothing.",
                "If it fails the same way again, `backend_error` names what the server process could not do, and "
                "restarting the MCP server is the repair.",
            ),
            do_not=(
                "Do not read the port with another serial program in the meantime. It would hold the device, and the next "
                "`com_session_start` could not open it.",
            ),
        ),
        f"com_reader_start_failed:{FLASH_CAPTURE_SCOPE}": ErrorRemedy(
            meaning=(
                "The COM port a `flash_firmware` `capture` names was opened, but the background reader that buffers its "
                "input could not be started, so the port was closed again and the flash was not started: nothing was "
                "flashed and the target was not reset. `backend_error` says why the reader would not start."
            ),
            remediation=(
                "Call `flash_firmware` again with the same `capture`: the port was closed cleanly, so the retry begins "
                "from nothing.",
                "If it fails the same way again, `backend_error` names what the server process could not do, and "
                "restarting the MCP server is the repair.",
            ),
            do_not=(
                "Do not read the port with another serial program in the meantime. It would hold the device, and the "
                "capture could not open it.",
            ),
        ),
        "com_port_close_failed": ErrorRemedy(
            meaning=(
                "Closing the port, or stopping its reader, did not confirm, and `backend_error` says which part failed and "
                "how. The session remains registered so that the close can be retried: until it is, `com_read` and "
                "`com_write` on this port answer `session_not_active`, and `com_ports_list` shows it with "
                "`session_active` false. The failure is recorded under `cleanup_reasons`. `quarantined` is true only when "
                "the audit log broke as well; then the incident stands until an operator recovers it, and the handle, "
                "once closed, is no longer retried."
            ),
            remediation=(
                "Call `com_session_stop` again with the same `port_id`. The close is retried from the registered session, "
                "and a stop that succeeds releases the port. If an incident this call may not end holds the lease, the "
                "stop answers `session_lease_held` instead and names the call that ends it.",
                "`com_session_start` on the same port retries the close as well, and opens a fresh session once it "
                "succeeds.",
                "Read `quarantine_guidance` for what the failed close leaves unconfirmed. If `quarantined` is true, fix "
                "the audit destination first, then follow that guidance to the operator's signature.",
            ),
            do_not=(
                "Do not sign `agentic-hil recover --confirm-safe-state` for this while `quarantined` is false. Nothing is "
                "held for a signature: the next stop or start settles the handle, and the operating system refuses that "
                "open by itself if the handle is really stuck.",
            ),
        ),
        "session_lease_held": ErrorRemedy(
            meaning=(
                "The session's handle is closed, but its lease could not be given back: an open incident holds it, and "
                "this call may not end that incident. Inside a bench run, the run's teardown ends it; outside a run, a "
                "debug session that is still open keeps it. The session stays registered for nothing but its lease, "
                "nothing was sent to the device, and `cleanup_confirmed` is never true here because the lease is still "
                "held. `next_step` names the call that ends the incident; a CAN refusal carries the `participant`."
            ),
            remediation=(
                "Follow `next_step`: inside a run, call `bench_run_stop`; otherwise end the session that holds the "
                "incident open, a debug session with `debug_stop_session`.",
                "Then call the stop again with the same arguments. It gives the lease back without touching the device "
                "again, and a start after it opens a fresh session.",
            ),
            do_not=(
                "Do not open the device from another program in the meantime. The resource stays reserved for this "
                "session until the stop that follows the incident's end.",
                "Do not call the stop in a loop. The answer stays the same until the call `next_step` names has run.",
            ),
        ),
        f"com_port_close_failed:{FLASH_CAPTURE_SCOPE}": ErrorRemedy(
            meaning=(
                "The firmware was flashed, the target reset and its boot output read into `capture`, but closing the "
                "capture's COM session did not confirm, and `backend_error` says which part failed. The session remains "
                "registered so that the close can be retried, and the failure is recorded under `cleanup_reasons`. Until "
                "it is closed, another `capture` on this port is refused. `quarantined` is true only when the audit log "
                "broke as well."
            ),
            remediation=(
                "Call `com_session_stop` with the same `port_id`. The close is retried from the registered session, and a "
                "stop that succeeds releases the port.",
                "The flash needs nothing: the image is on the board and `capture` holds what it printed, so `flash_firmware` "
                "is not the retry for this.",
                "If `quarantined` is true, fix the audit destination first, then follow `quarantine_guidance` to the "
                "operator's signature.",
            ),
            do_not=(
                "Do not sign `agentic-hil recover --confirm-safe-state` for this while `quarantined` is false. The next stop "
                "settles the handle, and the operating system refuses a new open by itself if it is really stuck.",
            ),
        ),
        "serial_write_failed": ErrorRemedy(
            meaning=(
                "The write raised before it confirmed, so how much of the stimulus reached the line is unknown. Some of it "
                "may have arrived and been acted on, or none of it. `retry_safe` is false for that reason, and the write "
                "is recorded under `cleanup_reasons` as `com_write_effect_unconfirmed`. `backend_error` and "
                "`likely_causes` say what the driver reported."
            ),
            remediation=(
                "Call `com_read` first: what the target answered, or did not, is the best evidence of how much of the "
                "stimulus it received.",
                "Bring the target to a known state before the next stimulus that depends on its state, by its own "
                "protocol or controls, or with `reset_target` where the configuration allows it.",
                "Read `quarantine_guidance` for what the failed write leaves unconfirmed.",
            ),
            do_not=(
                "Do not send the same stimulus again as if nothing went out. Part of it may already be on the target, and "
                "a second copy can apply a command twice.",
            ),
        ),
        "serial_write_incomplete": ErrorRemedy(
            meaning=(
                "The line took only part of the payload: `bytes_written` of `bytes_requested` reached it, and `data` shows "
                "exactly which bytes. The rest never left the host. On Linux, with `write_timeout_s` above 0, a write hands "
                "the line only what it carries in that time at its baudrate and framing and does not send the rest; "
                "otherwise the remainder was retried a bounded number of times first. This "
                "is confirmed rather than unknown, so the session stays open and usable, and the short write is recorded "
                "under `cleanup_reasons` without holding the port. `likely_causes` names the usual reasons: a "
                "`write_timeout_s` too short for the payload at this baudrate, flow control, or a disconnect partway."
            ),
            remediation=(
                "Call `com_read` to see how the target took the partial command.",
                "Then send only what is missing, the bytes from offset `bytes_written` on, where the protocol accepts a "
                "command arriving in two pieces. Otherwise bring the target to a known state and send the command as a "
                "new one.",
                "If short writes keep happening, have the operator raise `write_timeout_s` for this port, or check flow "
                "control and the cable.",
            ),
            do_not=(
                "Do not repeat the whole payload. Its first `bytes_written` bytes are already on the target, and sending "
                "them again hands it those bytes twice.",
            ),
        ),
        "com_buffer_clear_failed": ErrorRemedy(
            meaning=(
                "`clear_buffer` asked for the port's receive buffers to be emptied and clearing them failed, so whether "
                "old input is still queued is unknown. A session that was already active stays open and usable, and the "
                "refusal carries no `cleanup_confirmed`. A session this call had just opened was closed again instead, "
                "and `cleanup_confirmed` is true. Where the clear had already reached the driver, it is recorded under "
                "`cleanup_reasons` as `com_buffer_clear_unconfirmed`. `backend_error` is the driver's line."
            ),
            remediation=(
                "Read `cleanup_confirmed`: true means the new session was closed again, so call `com_session_start` with "
                "`clear_buffer` again once the driver accepts the clear.",
                "Without it, the session that was already active is still open: call `com_read` once and discard what it "
                "returns, so that input the reader collected before the failed clear is not taken for an answer.",
            ),
            do_not=(
                "Do not take the first reply after this for a fresh answer to the next stimulus. Input queued before the "
                "failed clear may still arrive with it.",
            ),
        ),
        "session_not_active": ErrorRemedy(
            meaning=(
                "The tool needs a session that is not running, so nothing was sent and nothing was read. A COM call names "
                "its port in `port_id`, a CAN call its bus in `bus_id`, and a debug call refers to the one debug session. "
                "A COM session is not running when it was never started, when it was stopped, or when its reader failed; "
                "in that last case `reader_error` carries the reader's own error. A debug session is not running when it "
                "was stopped, ended in an error, or its GDB process exited."
            ),
            remediation=(
                "For a COM port, call `com_session_start` with the same `port_id`, then repeat the call.",
                "For a CAN bus, call `can_session_start` with the same `bus_id`, and on a bus with `shares` the same "
                "`participant`, then repeat the call.",
                "For a debug session, call `debug_start_session`. A debug session that ended in an error, or whose GDB "
                "process exited, has to be stopped with `debug_stop_session` before `debug_start_session` accepts a new "
                "one.",
                "When a COM refusal carries `reader_error`, read it first: the reader failed, and `com_session_start` with "
                "the same `port_id` replaces the failed session with a new one.",
            ),
            do_not=(
                "Do not retry the call in a loop hoping the session comes back. Nothing restarts a session but its start "
                "tool.",
                "Do not reach the device directly instead, with a serial terminal, a CAN tool or GDB of your own. That "
                "goes around the lock, the permissions and the log.",
            ),
        ),
        "serial_read_failed": ErrorRemedy(
            meaning=(
                "The background reader of a COM session failed: the driver raised while reading, and `reader_error` "
                "carries its `backend_error` and `likely_causes`. The session is no longer active. Input the reader had "
                "already buffered is not lost: the next `com_read` still hands it out, with `reader_error` beside it, and "
                "only an empty buffer is refused as `session_not_active`. The COM tools carry this type nested under "
                "`reader_error`. `flash_firmware` with a `capture` answers it as its own `error_type` when the capture's "
                "reader failed after a good flash: the firmware was flashed and the target reset, the capture session was "
                "stopped, and `capture` holds what was read before the failure."
            ),
            remediation=(
                "Read `likely_causes` and `backend_error` in `reader_error`. A port that was disconnected is the first of "
                "them, and the adapter has to be back before a new session can open.",
                "Call `com_read` to collect what the reader buffered before it failed; those bytes were received from the "
                "target.",
                "Then call `com_session_start` with the same `port_id`: it replaces the failed session with a new one.",
            ),
            do_not=(
                "Do not keep calling `com_read` or `com_write` on the failed session in the hope it recovers. A failed "
                "reader does not restart; only `com_session_start` opens the port again.",
            ),
        ),
        f"serial_read_failed:{FLASH_CAPTURE_SCOPE}": ErrorRemedy(
            meaning=(
                "The reader of the COM session a `flash_firmware` `capture` opened failed after a good flash: the firmware "
                "was flashed and the target reset, the capture's session was stopped, and `capture` holds what was read "
                "before the failure, with `reader_error` beside it. `capture.log_path` is the session's log of every byte "
                "received."
            ),
            remediation=(
                "Read `capture.reader_error`: its `backend_error` and `likely_causes` say why the read failed. A port that "
                "was disconnected is the first of them, and the adapter has to be back before the port can be read again.",
                "The image is on the board. To see the boot output again, call `flash_firmware` with the same `capture` "
                "once the port is back, which flashes and resets again; or open a session of your own with "
                "`com_session_start`, then `reset_target` and `com_read`, which reads the next boot without writing the "
                "image again.",
            ),
            do_not=(
                "Do not call `com_read` on the port for what the capture missed. The capture's session is stopped, and what "
                "it received is already in `capture` and in its log.",
                "Do not report the flash as failed: `success_confirmed` and `side_effect_status` say the image was written.",
            ),
        ),
        "audit_write_failed": ErrorRemedy(
            meaning=(
                "The background reader received bytes it could not append to the session's COM log, so the evidence of "
                "what the target sent is incomplete. The session stopped, and the project is quarantined with the cleanup "
                "reason `com_reader_audit_broken`: while that incident stands, hardware calls are refused as "
                "`resource_quarantined`. This error is shown in `com_ports_list`, under the port's `reader_error`, with "
                "`backend_error` saying why the log write failed. `flash_firmware` with a `capture` answers it as its own "
                "`error_type` when this happened to the capture's reader after the flash, and `capture` holds what was "
                "read. `com_session_stop` closes such a session and answers `com_port_close_failed` with `quarantined` "
                "true; the port's lease stays with the incident, and the incident stands until an operator recovers it, "
                "which this server picks up while it runs."
            ),
            remediation=(
                "Fix what `backend_error` names first: free disk space, or restore write permission where `log_path` "
                "points, since every later record goes to the same place.",
                "Then an operator reads `quarantine_guidance`, checks the board against it, and runs `agentic-hil recover "
                "--confirm-safe-state --quarantine-id <quarantine_id>` with the id `agentic-hil lease-status` reports.",
            ),
            do_not=(
                "Do not delete or truncate the log to make room. It holds the record of what the target sent up to the "
                "failure.",
                "Do not sign `--confirm-safe-state` before the log is writable again. The next record would fail the "
                "same way.",
            ),
        ),
        "undeclared_device": ErrorRemedy(
            meaning=(
                "A run reached for a device it did not declare. A run declares its devices in its test description, or in "
                "`devices` on `bench_run_start` when it was opened that way. `declared_devices` lists what it declared, "
                "`undeclared_devices` what it reached for. Nothing was touched."
            ),
            remediation=(
                "Add the device to the declaration and rerun: to the test description, or to `devices` on "
                "`bench_run_start` for a run opened with it. The declaration is what the mutex locks before the run "
                "starts, so a device that is not declared was never locked and could be driven by somebody else mid-run.",
                "A test plan declares a debugger with `debugger: <name>` and a serial line with `port_id: <name>` on the "
                "steps that use them.",
            ),
            do_not=(
                "Do not work around this by splitting the access into a separate session outside the run. That is exactly "
                "the outside observation the declaration exists to keep out of a running test.",
            ),
        ),
    }

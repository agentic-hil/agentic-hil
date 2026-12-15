"""The shared bench is documented in the same change as its listener (#891).

Each test reads the pages one point of the documentation lives in and says
what is missing. The CI example is held to the shape the issue asks for: it
builds, submits with `agentic-hil remote submit --wait --junit-xml` and
publishes the result, under the trust rule of the existing hardware job.

These pages are repository content a source distribution does not carry, so
MANIFEST.in excludes this module.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path

import yaml
from test_remote_client import nonloopback_bench_example_schemes, remote_action_help

from agentic_hil import cli

REPO = Path(__file__).resolve().parents[1]
# The addresses a page may show: loopback, the wildcard, the private ranges and the documentation ranges.
SHOWABLE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("127.0.0.0/8", "0.0.0.0/32", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)
IPV4_LITERAL = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.])")
PINNED_ACTION = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def read(relative: str) -> str:
    return (REPO / relative).read_text(encoding="utf-8")


def words(text: str) -> str:
    """The text as one lower-case line, so a sentence wrapped anywhere still reads as itself."""
    return " ".join(text.split()).lower()


def missing_from(text: str, required: tuple[str, ...]) -> list[str]:
    flat = words(text)
    return [phrase for phrase in required if phrase.lower() not in flat]


def stray_addresses(text: str) -> list[str]:
    """Every IPv4 literal outside loopback, the wildcard, the private and the documentation ranges."""
    stray = []
    for literal in IPV4_LITERAL.findall(text):
        try:
            address = ipaddress.ip_address(literal)
        except ValueError:
            continue
        if not any(address in network for network in SHOWABLE_NETWORKS):
            stray.append(literal)
    return stray


def section(text: str, heading: str) -> str:
    """The body under the first `## ` heading that contains `heading`, up to the next one."""
    for part in text.split("\n## ")[1:]:
        title, _, body = part.partition("\n")
        if heading.lower() in title.lower():
            return body
    return ""


def test_the_shared_bench_page_is_published_with_its_boundary() -> None:
    navigation = read("mkdocs.yml")
    if "shared-bench.md" not in navigation:
        raise AssertionError("docs/shared-bench.md is not in the mkdocs.yml navigation")
    page = read("docs/shared-bench.md")
    missing = missing_from(page, (
        # Setup and configuration, with the Host rule.
        "shared bench", "bench server", "agentic-hil serve", "server.listen", "allowed_networks", "hostnames", "127.0.0.1", "0.0.0.0",
        # Admin answers 127.0.0.1 alone, so a listener bound elsewhere cannot be reached for it.
        "drain", "recover", "loopback",
        # The queue, the submitter name and what a drain lasts.
        "queue", "anonymous", "restart", "--user", "login name", "self-declared", "everyone",
        # Submitting with curl and with the client.
        "curl", "agentic-hil remote submit", "--wait", "--junit-xml", "agentic_hil_bench_url", ".agentic-hil/remote/",
        # What this release protects and what it does not.
        "authenticat", "max_job_runtime_s", "origin", "firewall",
    ))
    assert missing == [], f"docs/shared-bench.md does not say: {missing}"
    assert re.search(r"unreachable|cannot be reached|cannot reach|not reachable", words(page)), "docs/shared-bench.md does not say where drain and recover cannot be reached"
    assert stray_addresses(page) == []


def test_queue_and_leases_document_job_visibility() -> None:
    queue_guide = words(section(read("docs/shared-bench.md"), "The queue")).replace("`", "")
    changelog = read("CHANGELOG.md")

    queued_jobs = r"(?:waiting|queued) jobs?"
    assert re.search(rf"/v1/queue[^.!?]*{queued_jobs}|{queued_jobs}[^.!?]*/v1/queue", queue_guide), (
        "describe the jobs the queue shows"
    )
    assert re.search(r"/v1/leases[^.!?]*(?:hold|held)", queue_guide), "describe the holds the lease read shows"
    assert re.search(
        r"/v1/queue[^.!?]*(?:first|before|then|followed by)[^.!?]*/v1/leases"
        r"|(?:first|after reading)[^.!?]*/v1/queue[^.!?]*/v1/leases"
        r"|/v1/leases[^.!?]*after[^.!?]*/v1/queue",
        queue_guide,
    ), "tell clients to read the queue before the leases"
    assert any(
        re.search(r"between (?:(?:the|these|those) )?(?:two )?(?:reads|requests)", sentence)
        and re.search(r"\bstart(?:s|ing|ed)?\b", sentence)
        and re.search(r"\b(?:second|leases?|holds?)\b", sentence)
        for sentence in re.split(r"[.!?]\s+", queue_guide)
    ), "explain how the lease read covers a job that starts between reads"
    assert re.search(
        r"(?:no|not (?:a|an|grant|reserve)|neither|do(?:es)? not)[^.!?]*reserv",
        queue_guide,
    ), "explain that the reads grant no reservation"
    assert re.search(
        r"(?:submit(?:ted|s|ting)?|submission|new job)[^.!?]*start[^.!?]*(?:any time|anytime|whenever)",
        queue_guide,
    ), "explain that a later job can start at any time"

    releases = re.findall(
        r"(?ms)^##[ \t]+(?:\[Unreleased\]|\[\d+\.\d+\.\d+\] - \d{4}-\d{2}-\d{2})[ \t]*\n(.*?)(?=^##[ \t]|\Z)",
        changelog,
    )
    entries = [
        entry
        for release in releases
        for fixed in re.findall(r"(?ms)^###[ \t]+Fixed[ \t]*\n(.*?)(?=^###[ \t]|\Z)", release)
        for entry in re.split(r"(?m)^[*+-][ \t]+", fixed)[1:]
        if re.search(r"#937\b", entry)
    ]
    assert len(entries) == 1, "record exactly one #937 entry under Fixed"
    assert re.search(r"\bjobs?\b", entries[0], re.I) and re.search(
        r"\b(?:holds?|held|leases)\b", entries[0], re.I
    ), "describe the job hold fix in the #937 entry"


def test_readme_names_the_shared_bench() -> None:
    readme = read("README.md")
    if "shared bench" not in words(readme) or "docs/shared-bench.md" not in readme:
        raise AssertionError("README.md does not name the shared bench")
    assert missing_from(readme, ("curl", "mcp", "http")) == []


def test_root_shared_bench_paragraphs_match_remote_submit_help_on_nonloopback_schemes() -> None:
    help_schemes = nonloopback_bench_example_schemes(remote_action_help(cli.build_parser(), "submit"))
    schemes_by_file = {}
    for path in ("README.md", "AGENTS.md", "CLAUDE.md"):
        paragraphs = (words(paragraph) for paragraph in re.split(r"\n[ \t]*\n", read(path)))
        schemes_by_file[path] = {
            scheme
            for paragraph in paragraphs
            if "`agentic-hil serve`" in paragraph and "docs/shared-bench.md" in paragraph
            for scheme in re.findall(r"\b(?:over|via|using|uses?) (https?)\b", paragraph)
        }

    if help_schemes != {"https"} or any(schemes != help_schemes for schemes in schemes_by_file.values()):
        raise AssertionError(
            "The shared-bench submission paragraphs in README.md, AGENTS.md and CLAUDE.md "
            "must each agree with the rendered remote submit --bench help on HTTPS for non-loopback benches"
        )


def test_security_design_states_the_shared_bench_boundary() -> None:
    design = read("docs/security-design.md")
    headings = [line for line in design.splitlines() if line.startswith("#")]
    if not any("shared bench" in line.lower() for line in headings):
        raise AssertionError("docs/security-design.md has no section on the shared bench")
    boundary = section(design, "shared bench")
    assert missing_from(boundary, ("authenticat", "127.0.0.1", "allowed_networks", "origin", "host", "max_job_runtime_s")) == []
    assert "creates no listener" not in words(design)
    assert stray_addresses(design) == []


def yaml_examples(page: str) -> list[dict]:
    examples = []
    for block in re.findall(r"^```(?:yaml|yml)[ \t]*\n(.*?)^```[ \t]*$", page, re.MULTILINE | re.DOTALL):
        try:
            example = yaml.safe_load(block)
        except yaml.YAMLError:
            continue
        if isinstance(example, dict):
            examples.append(example)
    return examples


def test_shared_bench_documents_a_second_tls_listener_for_the_candidate() -> None:
    page = read("docs/shared-bench.md")
    listeners = [
        (example, example["server"])
        for example in yaml_examples(page)
        if example.get("version") == 4 and isinstance(example.get("server"), dict)
    ]
    has_separate_listener = False
    for candidate, server in listeners:
        tls = server.get("tls")
        if not (
            candidate.get("workspace_root") and candidate.get("state_root")
            and server.get("listen") and server.get("job_root")
            and server.get("allowed_networks") and server.get("hostnames")
            and isinstance(tls, dict) and tls.get("cert_file") and tls.get("key_file")
        ):
            continue
        port = str(server["listen"]).rpartition(":")[2]
        has_separate_listener = any(
            existing.get("listen") and existing.get("job_root")
            and str(existing["listen"]).rpartition(":")[2] != port
            and existing["job_root"] != server["job_root"]
            and server is not existing
            and candidate["state_root"] != existing_config.get("state_root")
            for existing_config, existing in listeners
        )
        if has_separate_listener:
            break
    page_words = words(page).replace("`", "")
    if not has_separate_listener or missing_from(
        page_words, ("candidate", "second listener", "AGENTIC_HIL_CONFIG", "agentic-hil serve"),
    ):
        raise AssertionError(
            "docs/shared-bench.md lacks a worked second TLS listener using the candidate configuration, "
            "separate port and storage, certificate and key, and serve command"
        )


def second_listener_section() -> str:
    return section(read("docs/shared-bench.md"), "Run a second listener")


def has_statement(text: str, *patterns: str) -> bool:
    """Look for related terms in one sentence, list item or table row."""
    statements = re.split(r"(?<=[.!?])\s+|\n\s*\n|\n(?=[ \t]*(?:[-*] |\d+\. |\|))", text)
    for statement in statements:
        plain = words(statement).replace("`", "").replace("*", "")
        if all(re.search(pattern, plain) for pattern in patterns):
            return True
    return False


def test_second_listener_control_boundaries() -> None:
    guide = second_listener_section()
    separate = r"\b(?:each|own|separat\w*|per|local|independent)\b"
    configuration = r"\b(?:configurations?|state_root|state roots?)\b"
    listener = r"\b(?:listeners?|schedulers?)\b"
    availability = r"\b(?:available|accessible|usable|admit\w*|run|start|accept\w*)\b"
    if not all((
        has_statement(guide, r"\bphysical\b", r"\bdevice locks?\b", r"\bshar\w*\b"),
        has_statement(guide, configuration, separate, r"\bquarantine records?\b"),
        has_statement(guide, configuration, separate, r"\bdebugger discovery locks?\b"),
        has_statement(guide, listener, separate, r"\bdrains?\b"),
        has_statement(guide, listener, separate, r"\b(?:queue )?reservations?\b|\breserv\w* (?:jobs?|devices?)\b"),
        all(has_statement(guide, action, r"\b(?:one|either|first)\b", r"\b(?:other|second)\b", availability)
            for action in (r"\bquarantin\w*\b", r"\bdrain\w*\b")),
    )):
        raise AssertionError(
            "The second-listener section must distinguish shared physical device locks, per-configuration quarantine "
            "records and debugger discovery locks, and per-listener drains and queue reservations, and warn that a "
            "board quarantined or drained on one listener can remain available through the other"
        )


def test_second_listener_checks_both_configurations_before_startup() -> None:
    guide = second_listener_section()
    serve = re.search(r"(?m)^[ \t]*(?:[^ \t\n`]*/)?agentic-hil[ \t]+serve\b", guide)
    before_serve = guide[:serve.start()] if serve else ""
    command = r"\bagentic-hil lease-status\b"
    both = r"\b(?:both|each|existing and candidate|respective)\b"
    config = r"\b(?:configurations?|configs?|agentic_hil_config)\b"
    recovery = r"\b(?:resolv\w*|recover\w*|clear\w*|address\w*)\b"
    status_commands = re.findall(
        r"(?m)^[ \t]*(?:AGENTIC_HIL_CONFIG=\S+[ \t]+)?(?:\S*/)?agentic-hil[ \t]+lease-status\b", before_serve,
    )
    workspaces = r"\bworkspaces?\b"
    if not (
        (has_statement(before_serve, command, both, config) or len(status_commands) >= 2)
        and (has_statement(before_serve, workspaces, both)
             or len(set(re.findall(r"(?m)^[ \t]*cd[ \t]+(.+)$", before_serve))) >= 2)
        and has_statement(before_serve, recovery, r"\b(?:standing|outstanding|unresolved|open)\b", r"\bincidents?\b")
        and has_statement(before_serve, r"\b(?:incident|resolv|recover|clear)\w*\b", config,
                          r"\b(?:own|same|report\w*|affected|found|corresponding|respective)\b")
    ):
        raise AssertionError(
            "Before the candidate serve command, the second-listener section must direct operators to run agentic-hil "
            "lease-status in each workspace under its own configuration and resolve standing incidents where reported "
            "before starting the candidate"
        )


def test_second_listener_drains_both_listeners_before_removal() -> None:
    guide = second_listener_section()
    body = words(guide).replace("`", "")
    both = r"\b(?:both|each|existing and candidate|respective)\b"
    route = r"/v1/devices/[^/\s]+/drain\b"
    finish = (
        r"(?:\bjobs?\b[^.!?]*\b(?:finish|end|complete|stop|exit)\w*\b"
        r"|\b(?:no|neither)\b[^.!?]*\b(?:active|running)\b[^.!?]*\bjobs?\b)"
    )
    remove = r"\b(?:remov|disconnect|unplug|take)\w*\b"
    removal_after_jobs = (
        rf"{finish}[^.!?]*(?:[.!?]\s+)?\b(?:before|then|once|when)\b[^.!?]*{remove}"
        rf"|{remove}[^.!?]*\b(?:after|once|until|when)\b[^.!?]*{finish}"
        rf"|\bbefore\b[^.!?]*{remove}[^.!?]*{finish}"
        rf"|\b(?:after|once|when)\b[^.!?]*{finish}[^.!?]*{remove}"
    )
    if not (
        re.search(r"\bpost\b", body)
        and re.search(route, body)
        and (has_statement(guide, both, r"\b(?:listeners?|endpoints?)\b", r"\bdrain\w*\b")
             or all(re.search(rf":{port}{route}", body) for port in (8765, 8766)))
        and has_statement(guide, r"\badmin\b", r"\b(?:token|credential|bearer)\w*\b", both)
        and has_statement(guide, r"\b(?:check|confirm|verif|succeed|success)\w*\b", r"\bdrain\w*\b", both)
        and re.search(removal_after_jobs, body)
        and has_statement(guide, r"\brestart\w*\b", r"\bdrains?\b",
                          r"\b(?:clear|reset|lose|lost|end|until|reapply|repeat)\w*\b")
    ):
        raise AssertionError(
            "The second-listener section must explain how to POST the device drain with each listener's admin "
            "credentials on both listeners, confirm both drains and wait for active jobs on either listener to "
            "finish before removal, and note that a restart clears that listener's drain"
        )


def test_shared_bench_issues_two_tokens_and_grants_disjoint_devices() -> None:
    page = read("docs/shared-bench.md")
    issued = set(re.findall(r"\bagentic-hil server token add[ \t]+([\w.-]+)", page))
    disjoint_grants = False
    for example in yaml_examples(page):
        users = example.get("users")
        if not isinstance(users, dict):
            continue
        grants = [
            set(user["devices"])
            for name, user in users.items()
            if name in issued and isinstance(user, dict) and user.get("roles") == ["submit"]
            and user.get("token_sha256") and isinstance(user.get("devices"), list)
            and user["devices"] and all(isinstance(device, str) for device in user["devices"])
        ]
        if any(left.isdisjoint(right) for index, left in enumerate(grants) for right in grants[index + 1:]):
            disjoint_grants = True
            break
    boundary = words(section(page, "what this release protects")).replace("`", "")
    if (
        not disjoint_grants
        or missing_from(page, ("server/users.yaml",))
        or not any(
            not missing_from(sentence, ("submit", "device"))
            and re.search(r"\b(?:role|grant|assign)\w*", sentence)
            for sentence in re.split(r"[.!?]\s+", boundary)
        )
        or re.search(r"any user[^.!?]*token[^.!?]*can submit", boundary)
    ):
        raise AssertionError(
            "docs/shared-bench.md must show separate token issuance and submit grants for two users "
            "on different physical boards and explain that a token alone grants no submission rights"
        )


def test_shared_bench_documents_verified_client_reads_and_crossed_submissions() -> None:
    page = read("docs/shared-bench.md")
    paragraphs = [words(part).replace("`", "") for part in page.split("\n\n")]
    verified_tls = any(
        not missing_from(part, ("certificate", "hostname"))
        and "verif" in part
        for part in paragraphs
    )
    own_token = any(
        re.search(r"\b(?:each|both|two)\b", part)
        and re.search(r"\b(?:own|separate|distinct|different)\b", part)
        and "token" in part
        for part in paragraphs
    )
    assigned_read = any(not missing_from(part, ("assigned", "read")) for part in paragraphs)
    waits_for_read = any(
        not missing_from(part, ("agentic-hil remote submit", "--plan", "--wait"))
        for part in paragraphs
    )
    crossed_refusal = any(
        "forbidden_device" in part
        and re.search(r"\b(?:before\b[^.!?]*\bqueu\w*|pre-queue)\b", part)
        and re.search(r"\b(?:cross\w*|other (?:board|device|plan|user))", part)
        for part in paragraphs
    )
    if (
        not all((verified_tls, own_token, assigned_read, waits_for_read, crossed_refusal))
        or missing_from(page, ("https://", "AGENTIC_HIL_BENCH_TOKEN", "AGENTIC_HIL_BENCH_CA_FILE"))
    ):
        raise AssertionError(
            "docs/shared-bench.md must show both clients verifying the HTTPS certificate and hostname "
            "with their own credentials, reading their assigned boards and crossing plans for "
            "pre-queue forbidden_device refusals"
        )


def test_security_design_explains_authenticated_device_admission() -> None:
    design = read("docs/security-design.md")
    boundary = section(design, "shared bench")
    paragraphs = [words(part).replace("`", "") for part in boundary.split("\n\n")]
    if (
        not any(not missing_from(part, ("tls", "certificate", "hostname")) and "verif" in part for part in paragraphs)
        or not any(not missing_from(part, ("authorization: bearer", "principal")) for part in paragraphs)
        or not any(
            not missing_from(part, ("submit", "devices", "unassigned", "unknown", "forbidden_device"))
            and re.search(r"\b(?:before\b[^.!?]*\bqueu\w*|pre-queue)\b", part)
            for part in paragraphs
        )
        or not any(
            not missing_from(part, ("status", "bearer token"))
            and re.search(r"\b(?:no job token|without (?:a|the) job token)\b", part)
            for part in paragraphs
        )
    ):
        raise AssertionError(
            "docs/security-design.md must distinguish TLS endpoint verification, bearer identity and submit rights, "
            "refuse unassigned and unknown devices as forbidden_device before queueing and clarify status credentials"
        )


def test_support_and_action_design_say_no_hosted_bench() -> None:
    support = read("docs/support.md")
    action = read("docs/github-action-design.md")
    if "no hosted bench" not in words(support) or "no hosted bench" not in words(action):
        raise AssertionError("docs/support.md and docs/github-action-design.md do not say no hosted bench")
    assert "no remote bench" not in words(support)
    assert "hosted or remote bench" not in words(action)
    assert missing_from(support, ("agentic-hil serve",)) == []
    assert missing_from(action, ("agentic-hil serve", "`local` is the only accepted value")) == []


def test_mcp_hosts_documents_the_bench_server_over_http() -> None:
    hosts = read("docs/mcp-hosts.md")
    entry = next((part for part in hosts.split("\n## ")[1:] if "HTTP" in part.partition("\n")[0]), None)
    if entry is None:
        raise AssertionError("docs/mcp-hosts.md has no HTTP entry for the bench server")
    title = entry.partition("\n")[0]
    assert not any(pinned in title for pinned in ("Tool Annotations", "Claude Code", "OpenCode", "OpenAI Codex")), title
    assert missing_from(entry, ("/mcp", "streamable http", "agentic-hil serve")) == []


def test_configuration_and_mcp_hosts_document_credential_setup() -> None:
    """#1058: the configuration page and the MCP hosts page say how a user gets a bearer token and how a client sends it."""
    configuration = read("docs/configuration.md")
    hosts = read("docs/mcp-hosts.md")
    gaps = {
        "docs/configuration.md": missing_from(configuration, ("server token add", "users.yaml")),
        "docs/mcp-hosts.md": missing_from(hosts, ("server token add", "AGENTIC_HIL_BENCH_TOKEN", "Authorization: Bearer")),
    }
    gaps = {page: phrases for page, phrases in gaps.items() if phrases}
    if gaps:
        # The phrases each page lacks go to the captured output, so the failure names them without changing its message.
        print(f"phrases missing from the credential setup: {gaps}")
        raise AssertionError("docs/configuration.md and docs/mcp-hosts.md do not document credential setup")
    if "there is no authentication" in words(hosts):
        raise AssertionError("docs/mcp-hosts.md still says the bench has no authentication")


def test_mcp_hosts_says_when_non_interactive_codex_needs_the_approval_mode() -> None:
    """Non-interactive Codex needs the approval mode for the bench tools, and the page says what it allows.

    Under `codex exec -a never` Codex refuses every Agentic HIL call that needs an
    approval, flashing among them, and the session ends without touching the
    board. The paragraph of the OpenAI Codex section that names the key has to
    say when it is needed, that it lets Codex run those calls without asking so
    that the Agentic HIL permissions are the only gate, and that interactive Codex
    keeps asking and does not need it.
    """
    section = read("docs/mcp-hosts.md").partition("\n## OpenAI Codex\n")[2].split("\n## ", 1)[0]
    key = 'default_tools_approval_mode = "approve"'
    phrases = ("[mcp_servers.agentic-hil]", "codex exec", "never", "without asking", "permissions", "only gate", "keeps asking")
    notes = [paragraph for paragraph in section.split("\n\n") if key in paragraph]
    if not any(not missing_from(note, phrases) for note in notes):
        raise AssertionError("the OpenAI Codex section of docs/mcp-hosts.md does not say when non-interactive Codex needs default_tools_approval_mode")


def _codex_refusal_step(number: int) -> str:
    """Step `number` of the list under `### Cybersecurity refusals`, with any wrapped lines joined.

    Empty when the step is missing, so the test that reads it fails on what it asserts.
    """
    section = read("docs/mcp-hosts.md").partition("\n### Cybersecurity refusals\n")[2].split("\n## ", 1)[0]
    lines = section.split("\n")
    start = next((index for index, line in enumerate(lines) if line.startswith(f"{number}. ")), None)
    if start is None:
        return ""
    step = [lines[start]]
    for line in lines[start + 1 :]:
        if not line.strip() or re.match(r"\d+\. ", line):
            break
        step.append(line)
    return " ".join(step)


def test_codex_refusal_step_one_reports_a_repeated_refusal_through_the_bug_report_form() -> None:
    """A repeated Codex refusal is reported as a new issue through the bug report form, with the session's MCU, board, agent and model.

    The four words are checked in the sentence that holds the form link, as
    whole words. The rest of step 1 already says "MCU" and "board", and the form's
    own URL contains "agent" inside "agentic", so a check across the whole step
    would pass without the report asking for them.
    """
    step = _codex_refusal_step(1)
    form = "https://github.com/agentic-hil/agentic-hil/issues/new?template=bug_report.yml"
    sentence = next((part for part in re.split(r"(?<=[.!?])\s+", step) if form in part), "")
    missing = [word for word in ("MCU", "board", "agent", "model") if not re.search(rf"\b{word}\b", sentence, re.IGNORECASE)]
    if form not in step or "https://github.com/agentic-hil/agentic-hil/issues/982" in step or missing:
        raise AssertionError("step 1 under Cybersecurity refusals in docs/mcp-hosts.md does not send a repeated refusal to the bug report form with the session's MCU, board, agent and model")


def test_codex_refusal_step_one_says_steps_two_to_seven_still_apply() -> None:
    """After the report in step 1, steps 2 to 7 still apply, so the list does not read as a stop."""
    if "steps 2 to 7 still apply" not in _codex_refusal_step(1):
        raise AssertionError("step 1 under Cybersecurity refusals in docs/mcp-hosts.md does not say that steps 2 to 7 still apply")


def test_codex_refusal_step_one_tells_accurate_context_from_wording_to_get_past_the_check() -> None:
    """Step 1 separates the accurate context steps 3 and 4 ask for from wording meant only to get past the check."""
    step = _codex_refusal_step(1)
    if "accurate context" not in step or "only to get past the check" not in step:
        raise AssertionError("step 1 under Cybersecurity refusals in docs/mcp-hosts.md does not tell accurate context from wording meant only to get past the check")


def test_codex_refusal_step_three_example_is_on_our_own_board() -> None:
    """The step 3 example is text the user writes to the agent, so it names a board the user owns: our own, not your own."""
    if "STM32F446RE on our own NUCLEO-F446RE" not in _codex_refusal_step(3):
        raise AssertionError("step 3 under Cybersecurity refusals in docs/mcp-hosts.md does not give the example STM32F446RE on our own NUCLEO-F446RE")


def test_both_skills_give_the_example_on_our_own_board() -> None:
    """Both copies of the agentic-hil skill give the same example, so the agent is not read as the board's owner."""
    example = "(for example STM32F446RE on our own NUCLEO-F446RE)"
    copies = ("src/agentic_hil/skills/agentic-hil/SKILL.md", "plugins/agentic-hil/skills/agentic-hil/SKILL.md")
    # Both copies are read before either is checked: a generator inside all() would stop at the first copy
    # that lacks the example, and the second copy would never be read.
    texts = [read(copy) for copy in copies]
    if not all(example in text for text in texts):
        raise AssertionError("the skill does not give the example STM32F446RE on our own NUCLEO-F446RE")


def test_configuration_says_a_shared_bench_is_configured_on_its_own_machine() -> None:
    configuration = read("docs/configuration.md")
    flat = words(configuration)
    if "configured once" not in flat or "plugged into" not in flat:
        raise AssertionError("docs/configuration.md does not say a shared bench is configured once, on the machine the hardware is plugged into")
    assert missing_from(configuration, ("allowed_networks",)) == []
    assert "does not open a listener" not in flat


def test_can_service_design_says_the_broker_never_listens_on_the_network() -> None:
    if "never listens on the network" not in words(read("docs/can-service-design.md")):
        raise AssertionError("docs/can-service-design.md does not say the broker never listens on the network")


def test_agent_instructions_name_the_bench_server() -> None:
    texts = {name: words(read(name)) for name in ("CLAUDE.md", "AGENTS.md")}
    if not all("agentic-hil serve" in text and "bench server" in text for text in texts.values()):
        raise AssertionError("CLAUDE.md and AGENTS.md do not name the bench server")


def test_the_ci_example_submits_to_a_shared_bench_and_publishes_the_result() -> None:
    page = read("docs/ci-examples.md")
    if "examples/ci/shared-bench.yml" not in page:
        raise AssertionError("docs/ci-examples.md does not name examples/ci/shared-bench.yml")
    text = read("examples/ci/shared-bench.yml")
    workflow = yaml.safe_load(text)
    hardware = yaml.safe_load(read("examples/ci/github-actions.yml"))["jobs"]["hardware"]

    # PyYAML reads a bare `on` as the boolean true.
    triggers = workflow.get("on", workflow.get(True, {}))
    assert not {"pull_request_target", "workflow_run"} & set(triggers or {}), triggers
    (job,) = workflow["jobs"].values()
    runs_on = job["runs-on"]
    assert "self-hosted" in (runs_on if isinstance(runs_on, list) else [runs_on]), runs_on
    # The trust rule of the hardware job, unchanged: no fork, no pull_request_target, no workflow_run.
    assert job["if"] == hardware["if"]

    steps = job["steps"]
    commands = [str(step.get("run", "")) for step in steps]
    submit = next(index for index, command in enumerate(commands) if "agentic-hil remote submit" in command)
    assert "--wait" in commands[submit] and "--junit-xml" in commands[submit], commands[submit]
    assert any("build" in str(step.get("name", "")).lower() for step in steps[:submit]), "nothing is built before the plan is submitted"
    published = [step for step in steps[submit + 1:] if str(step.get("uses", "")).startswith("actions/upload-artifact@")]
    assert published and published[0].get("if") == "always()", published
    assert all(PINNED_ACTION.match(str(step["uses"])) for step in steps if "uses" in step), [step.get("uses") for step in steps]
    # The version comes from the repository's own variable, never a literal this project would have to keep in step.
    assert any("agentic-hil==${{ vars.AGENTIC_HIL_VERSION }}" in command for command in commands), commands
    assert re.search(r"agentic-hil==\d", text) is None
    assert "AGENTIC_HIL_BENCH_URL" in text

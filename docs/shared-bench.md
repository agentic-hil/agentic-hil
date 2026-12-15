# Shared bench

A shared bench is a machine with the hardware plugged into it that takes test
plans from other machines on its network. It runs the bench server,
`agentic-hil serve`, which queues each admitted plan as a job, runs it with the
bench's configuration and permissions, and provides a report, a JUnit file and
an evidence bundle. A client needs a bench user token, the right to submit on
the devices in its plan, and a way to verify the HTTPS endpoint. It needs no
local probe or bench configuration.

This page is the bench operator's setup, what a submitter does, and what this
release protects and what it does not. The configuration keys are specified in
[Configuration](configuration.md#bench-job-configuration-version-4).

## Setting up the bench server

The bench is configured once, on the machine the hardware is plugged into, in
its authoritative configuration: `version: 4` and a `server` block.

```yaml
version: 4
server:
  job_root: /var/lib/agentic-hil/jobs
  listen: 0.0.0.0:8765
  tls:
    cert_file: /etc/agentic-hil/bench.pem
    key_file: /etc/agentic-hil/bench.key
  allowed_networks: [192.168.1.0/24]
  hostnames: [bench.example]
```

Then, on that machine:

```bash
agentic-hil serve
```

The server runs in the foreground until it is stopped. Without `server.listen`
it listens on 127.0.0.1 alone, so only the bench machine itself reaches it,
which is the way to try it before opening it to anybody. To be reached from
other machines it has to listen on one of the bench's own IPv4 addresses, such
as `192.168.1.20:8765`, or on `0.0.0.0`, which is every IPv4 address of the
machine. `listen` takes an IPv4 address and nothing else: a name would be
resolved to whatever it resolves to at startup, so a name or an IPv6 address is
refused when the server starts.

A listener on any address other than loopback serves TLS, and `server.tls` names
its certificate and key: `cert_file`, a PEM certificate or chain, and `key_file`,
its PEM private key without a passphrase. The server loads both with Python's
standard `ssl` module before it opens the job service or binds the port. Without
them, or when they cannot be read or do not belong together, `agentic-hil serve`
refuses to start and says why (`server_tls_required` or `server_tls_unusable`).
Loopback may use `server.tls` too. The certificate has to name the address clients
reach the bench by: an IPv4 address in its subject alternative names, such as
`192.168.1.20`, or a DNS name.

Three checks decide who is answered, and each reads what the connection itself
says rather than anything a request claims about itself:

- **The peer's network.** `allowed_networks` lists the IPv4 networks, in CIDR
  form, whose connections are answered. A connection from anywhere else is
  closed before a byte of it is read, with no answer at all. Loopback is always
  answered. The default is the three private ranges, `10.0.0.0/8`,
  `172.16.0.0/12` and `192.168.0.0/16`; naming the one network the submitters
  are on is narrower and better.
- **The Host rule.** A request's `Host` header has to name this listener: the
  listen address, or for a `0.0.0.0` listener the address the connection
  arrived on, or one of the names in `hostnames`, with the bound port when it
  carries a port. Anything else is refused as `host_refused`. That is what
  stops a web page that points a name of its own at the bench's address (DNS
  rebinding) from reaching it through a browser on the network. Submitters
  who reach the bench by address need no entry; a name they use instead, such
  as `bench.example` above, has to be listed in `hostnames`.
- **The browser origin.** A request carrying an `Origin` header outside
  `allowed_origins` is refused before its body is read, and no answer carries
  a CORS header. Empty, the default, means no browser can submit or read.

The `server.limits` block bounds what one submission may take: the upload size,
how long a job waits for its artifacts, `max_job_runtime_s` for one run, how long
a job may wait in the queue, and how many jobs one submitter may have waiting or
running. All server settings are read at startup, so a change to them takes a
restart.

### Users and their tokens

Every request carries the bearer token of a bench user, as
`Authorization: Bearer <token>`. A request with no token, or with one the bench
does not hold, is refused as `unauthorized` before any route answers it, and the
refusal names no credential. The bench operator issues each user a token on the
bench machine:

```bash
agentic-hil server token add alice
```

The token is printed once, and the bench keeps only its SHA-256 digest, in the
users file `server/users.yaml` under the state root. The file is owner-only and
lies outside every workspace and job directory. Give the token to the user, who
keeps it as `AGENTIC_HIL_BENCH_TOKEN` where `agentic-hil remote` and the MCP host
read it. Issuing a user a new token replaces that user's old one at once, and
keeps the user's roles, devices and deny list and every other user as they were.
The bench reads the file on every request, so no restart is needed. A file other
accounts can read, or one that is not a users file, admits nobody: every request
is answered `unauthorized`. `agentic-hil server token add` refuses to change such a
file and reports it as `config_invalid`; for a file other accounts can read,
`chmod 600` on it is the fix.

A job's own token is a second credential, separate from the user's. It travels in
the `Agentic-HIL-Job-Token` header, beside the user's `Authorization: Bearer`.

### Behind a reverse proxy

A reverse proxy can end TLS instead of the bench. Keep `listen` on 127.0.0.1, name
the proxy's public address in `server.public_url` with `https://`, and list its
name in `hostnames`:

```yaml
server:
  listen: 127.0.0.1:8765
  public_url: https://bench.example
  hostnames: [bench.example]
```

The proxy forwards the request's `Host` header without a port, so the name passes
the Host rule, and the links the bench writes, the upload command and the report
links, use `public_url`. Every request the proxy forwards arrives from 127.0.0.1,
so `allowed_networks` no longer tells submitters apart. The users' tokens still do:
a request is answered as the user whose token it carries, so a drain or recover
is answered only to an admin token, whichever client the proxy serves. The proxy
still has to limit who reaches it, the way a firewall would.

## Run a second listener for the candidate version

On the bench machine, make an operator-controlled copy of the authoritative
configuration for the candidate. Keep both boards' hardware bindings and
permissions, and set `workspace_root` to the absolute path of the candidate
workspace. Give the candidate its own `state_root` for its users and its own
`server.job_root` for its queue and jobs. Run both listeners under the same
bench account and keep the physical-device identities consistent so they
share the physical device locks.

Each configuration keeps separate quarantine records and debugger discovery
locks under its own `state_root`. Each listener maintains its own drains and
queue reservations. A board quarantined or drained on one listener can remain
available through the other.

Bind the candidate to an unused port on the bench's IPv4 address, such as 8766
alongside the existing listener on 8765.
In this example, both clients resolve `bench.example` to `192.168.1.20`.
Allow the clients' network through the host firewall and in `allowed_networks`.
The server certificate must include `bench.example` in its DNS subject
alternative names. Use the existing certificate and key if they cover that
name and the candidate service account can read them. Merge these settings
into the candidate copy, preserving its hardware entries.

```yaml
version: 4
workspace_root: /srv/agentic-hil/candidate
state_root: /var/lib/agentic-hil/candidate-state
server:
  listen: 192.168.1.20:8766
  job_root: /var/lib/agentic-hil/candidate-jobs
  tls:
    cert_file: /etc/agentic-hil/bench.pem
    key_file: /etc/agentic-hil/bench.key
  allowed_networks: [192.168.1.0/24]
  hostnames: [bench.example]
```

In the candidate workspace, set `AGENTIC_HIL_CONFIG` to the absolute path of
that copy and use the candidate executable to issue two separate tokens.

```bash
cd /srv/agentic-hil/candidate
export AGENTIC_HIL_CONFIG=/etc/agentic-hil/candidate.yaml
/opt/agentic-hil-candidate/bin/agentic-hil server token add alice
/opt/agentic-hil-candidate/bin/agentic-hil server token add bob
```

Give each user only their own token through a private channel. Issuing a token
grants no submission rights. Edit the existing owner-only
`<state_root>/server/users.yaml` on the bench, keeping each generated
`token_sha256` value. Give Alice and Bob the `submit` role and one device
each. Here `f446_uart` and `h533_uart` are configured `com_ports` entries
bound to separate physical boards, using each adapter's own hardware identity.

```yaml
users:
  alice:
    token_sha256: "<keep Alice's generated digest>"
    roles: [submit]
    devices: [f446_uart]
  bob:
    token_sha256: "<keep Bob's generated digest>"
    roles: [submit]
    devices: [h533_uart]
```

Before starting the candidate, run `agentic-hil lease-status` under both the
existing and candidate configurations. For each check, use the corresponding
workspace and executable, and set `AGENTIC_HIL_CONFIG` to the absolute path of
that configuration. Resolve any standing incidents under the configuration
that reports them.

When both configurations are clear of standing incidents, start the second
listener from the candidate workspace with its configuration selected.

```bash
/opt/agentic-hil-candidate/bin/agentic-hil serve
```

### Verify the two device assignments

Use two separate client machines. On each, set the same HTTPS URL and load
that client's own token into `AGENTIC_HIL_BENCH_TOKEN`. On every HTTPS
connection, the client verifies the certificate chain and checks the hostname
against the certificate. If the CA is already in the client's system trust
store, leave `AGENTIC_HIL_BENCH_CA_FILE` unset. Otherwise, copy the trusted CA
certificate to that client and set its path as shown in this Bash example.

```bash
export AGENTIC_HIL_BENCH_URL=https://bench.example:8766
export AGENTIC_HIL_BENCH_CA_FILE=/path/to/bench-ca.pem
read -r -s -p 'Bench token: ' AGENTIC_HIL_BENCH_TOKEN
export AGENTIC_HIL_BENCH_TOKEN
```

Put both read plans on each client. In this example, each board is already
running firmware that emits a known UART line. In `read-f446.yaml`, open
`f446_uart` with `uart_open`, use `uart_read` with a `comparator.pattern`
matching the expected line, then close with `uart_close`. Route all three
steps with `port_id: f446_uart`. Use `port_id: h533_uart` and that board's
expected line in `read-h533.yaml`. See the [test plan contract](test-plan-contract.md)
for the step syntax.

Run `agentic-hil --json remote submit --plan <file> --wait` on each client,
first with its assigned board's plan. Check that the job passes and that the
report shows a successful hardware read. Then submit the other board's plan
from each client with its original token. Both crossed submissions must
return `forbidden_device` before queueing, with no job ID.

| Client | Assigned read | Crossed submission |
| --- | --- | --- |
| Alice | `read-f446.yaml` | `read-h533.yaml` |
| Bob | `read-h533.yaml` | `read-f446.yaml` |

For the acceptance record, note each client, its assigned board, the
certificate and hostname verification, the two successful read job IDs and
both crossed refusals. Keep bearer tokens, job tokens and credential files
out of the record.

### Drain a board before removal

Send `POST /v1/devices/<device>/drain` to both listeners, using ports 8765 and
8766 in this example. Use each listener's admin token and its configured device
names. Repeat the request for every configured device on the board, including
any separately configured debugger and UART. See
[Draining and recovering a device](#draining-and-recovering-a-device) for an
authenticated request example.

Confirm the drains on both listeners by checking that each response reports
`"drained": true`. Check `GET /v1/leases` on both listeners for any remaining
holds on the board. Wait for any jobs using the board on either listener to
finish and verify the holds have cleared before removing it. A restart clears
that listener's drains. If a listener restarts before removal, repeat the drain
requests on that listener and check for holds again.

## The queue

Each admitted submission becomes a job in the listener's queue. A job starts
when every device its plan names is free, and the bench's own device locks are
the ones a local run takes, so a run started on the bench machine and a job
never drive a device at once. After `reserve_after_s` in the queue a job's
devices are claimed for it, so younger jobs stop passing it on them. The queue
is open to read: `GET /v1/queue`, or `agentic-hil remote queue`, shows every
waiting job, whose it is, and what it waits for.

Jobs on disjoint devices can run concurrently. One job can keep a UART
session open while another uses a different UART, flashes firmware or resets
its own target. Jobs using distinct probes can also flash or reset at the same
time. A job that needs a device held by another job waits in the queue.
Debugger discovery is exclusive within the bench's coordination state.
Enumeration and operations on named probes cannot overlap, and a lock
refusal identifies the device or discovery lock that is busy. An esptool
flash uses the bound serial port and can run during debugger discovery.

`GET /v1/leases` shows holds for active jobs from dispatch until the scheduler
records their end, as well as recorded device holds from outside the queue.
Its `locks` list also appears in the served `hardware_lease_status` tool and
includes discovery, serial ports and the project update lock. Match the
`contended_lock_id` in a refusal to a row's `lock_id`. A lock has state
`unknown` when the bench cannot confirm a hold.
To check whether a device is in use, read `/v1/queue` first, then `/v1/leases`.
A job that starts between the two reads appears in the second answer if it is
still active. The reads grant no reservation. A job submitted after the reads
can start at any time.

Every job has an owner: the user whose bearer token submitted it. The bench
records that verified user as the job's `principal`. Only the owner uploads its
artifacts and withdraws it. The owner and a user with the `admin` role read its
status, report, JUnit file, evidence and logs, an admin without the job token.
A user's job list shows only that user's own jobs, and any other user who asks
for the job gets `job_not_found`, the answer a job that does not exist gets.
The name the job was submitted under is a label beside it.
`agentic-hil remote submit` sends `--user` when it is given and this machine's
login name when it is not; a request without a `From` header, such as a bare
`curl`, is labelled `anonymous`. The label is self-declared: nothing verifies it,
anybody holding a token can send any name, and no name a request sends changes
whose job it is or whose `max_queued_jobs_per_user` quota it counts against. The queue shows
each waiting job with its owner, and everyone the bench admits reads that owner
there and in a device's recent jobs. It is the owner of a job, not a label, that
the bench checks.

The jobs are kept under `job_root`, so a restart of the server keeps the jobs it
had and their tokens. A job whose worker is still running when the server starts
again is asked to stop rather than adopted, because nothing supervised it in
between.

## Draining and recovering a device

Two requests change the bench rather than read it, and the server answers them
only to a user holding the `admin` role in the users file (`roles: [submit, admin]`),
from any peer the listener admits. A user without the role is refused
`forbidden_device` before the request body is read, so the device is not touched.
From the bench machine itself, over loopback, an admin calls the listener at
127.0.0.1:

```bash
curl --cacert bench-ca.pem -H "Authorization: Bearer $AGENTIC_HIL_BENCH_TOKEN" -X POST https://127.0.0.1:8765/v1/devices/dut/drain
curl --cacert bench-ca.pem -H "Authorization: Bearer $AGENTIC_HIL_BENCH_TOKEN" -X POST -d '{"operator_statement": "Board power-cycled and checked by hand."}' \
  https://127.0.0.1:8765/v1/devices/dut/recover
```

On a listener with `server.tls`, these calls use `https://`, and the certificate
has to name 127.0.0.1 for `curl` to check it. On a loopback listener without
`server.tls`, use `http://` and leave out `--cacert`.

A drain stops new jobs from starting on the device, so it can be taken off the
bench once the job using it ends; jobs already queued for it stay in the queue.
A drain is not kept: it lasts until the server restarts. Recover is the
`agentic-hil recover` of a quarantined device, with the operator's statement
that the bench is in a safe state; add `"accept_config_change": true` when the
configuration changed since the incident.

The role decides, not the address. A forwarding header is never read, and the
peer's address does not matter: a drain from another machine that holds the admin
role is answered like one from loopback, and a listener on one LAN address, such
as `192.168.1.20:8765`, serves it as well. A request from a user without the role
is refused whatever the peer, so keep the admin token to the people who may drain
a device.

## Submitting a plan

### With curl

A submission is one `POST /v1/jobs`: either the plan alone as
`application/yaml`, or a multipart form with the plan in a part named `plan`
and each artifact in a part named by the path the plan uses for it. The examples use the bench's TLS
address: `--cacert` names the CA file that signed its certificate. A loopback
listener without `server.tls` takes `http://` and no `--cacert`.

The examples read the user's token from `AGENTIC_HIL_BENCH_TOKEN`, the variable
`agentic-hil remote` reads too. `curl -K -` takes the header from its standard input,
so the user's token is in no command line.

```bash
printf 'header = "Authorization: Bearer %s"\n' "$AGENTIC_HIL_BENCH_TOKEN" | curl -K - --cacert bench-ca.pem -H "From: alice" \
  -F plan=@testconfig.yaml \
  -F build/app.elf=@build/app.elf \
  https://192.168.1.20:8765/v1/jobs
```

The answer, `202 Accepted`, carries the `job_id` and the `job_token`. The token
is shown once and the bench keeps only its digest, so keep it: reading the
report, the JUnit file, the evidence bundle and the logs, uploading an artifact
later and withdrawing the job all take it in the `Agentic-HIL-Job-Token` header.
Every one of those requests also carries the user's `Authorization: Bearer`. A
job's status needs the user's token and no job token. A user's token for a job
it does not own gets the answer a job that does not exist gets, `job_not_found`,
even with that job's token. An admin's token reads any job's status, report,
JUnit file, evidence and logs without a job token, and cannot upload to or
withdraw a job it does not own.

The compact job report is the default. It includes the job ID, plan name,
plan and artifact SHA-256 digests, the overall verdict, and a link to the
verbose report.
Passing steps use one line each, with the observed value or match for reads.
Failed steps keep their full details, including safety and cleanup information.
Attach the compact report to a pull request.

The verbose report is the full report stored with the job. Retrieve it with
the same job token and `GET /v1/jobs/<job_id>/report?verbose=1`.

```bash
printf 'header = "Authorization: Bearer %s"\n' "$AGENTIC_HIL_BENCH_TOKEN" | curl -K - --cacert bench-ca.pem https://192.168.1.20:8765/v1/jobs/<job_id>
printf 'header = "Authorization: Bearer %s"\n' "$AGENTIC_HIL_BENCH_TOKEN" | curl -K - --cacert bench-ca.pem -H "Agentic-HIL-Job-Token: <job_token>" https://192.168.1.20:8765/v1/jobs/<job_id>/report
printf 'header = "Authorization: Bearer %s"\n' "$AGENTIC_HIL_BENCH_TOKEN" | curl -K - --cacert bench-ca.pem -H "Agentic-HIL-Job-Token: <job_token>" -o junit.xml https://192.168.1.20:8765/v1/jobs/<job_id>/junit
printf 'header = "Authorization: Bearer %s"\n' "$AGENTIC_HIL_BENCH_TOKEN" | curl -K - --cacert bench-ca.pem -X DELETE -H "Agentic-HIL-Job-Token: <job_token>" https://192.168.1.20:8765/v1/jobs/<job_id>
```

A status read with `If-None-Match` set to the status's `ETag` and
`Prefer: wait=60` is held until the job changes or the wait ends, and
`GET /v1/jobs/<job_id>/events` streams every change as server-sent events.
A plan submitted alone waits for its artifacts, `PUT` one at a time to
`/v1/jobs/<job_id>/artifacts/<path>`, and expires as `artifact_missing` when
they do not arrive within `max_artifact_wait_s`. `POST /v1/plans/check` checks a
plan against the bench without queueing it.

### With the client

`agentic-hil remote` is the same thing from the command line, with nothing to
configure on the submitting machine:

```bash
export AGENTIC_HIL_BENCH_URL=https://192.168.1.20:8765
export AGENTIC_HIL_BENCH_TOKEN=<user_token>
agentic-hil remote submit --plan testconfig.yaml --wait --junit-xml junit.xml
```

`AGENTIC_HIL_BENCH_TOKEN` is the token the bench operator issued to you. `remote`
sends it as the `Authorization: Bearer` of every request and never prints it.

An `https://` bench is verified: its certificate must name the address, and it
must chain to the system trust store or to the CA file that
`AGENTIC_HIL_BENCH_CA_FILE` names. Set that variable to the bench's CA file when
the bench's certificate is not in the system trust store. Verification is never
switched off. The client refuses to send a user or job token over plain HTTP
unless the bench address is localhost or a loopback IP address
(`bench_credentials_require_https`).

`submit` reads the plan, sends it with every artifact it names in one
submission, and refuses before sending anything when one of them is missing
(`remote_artifact_missing`). `--bench` names the bench on the command line,
`AGENTIC_HIL_BENCH_URL` when it is not given. Without `--wait` it answers as
soon as the bench has accepted the job. With `--wait` it follows the job through
the queue to its end and prints the job report. It exits successfully when
the job passes and the requested report files are retrieved.
`--junit-xml` writes the run's JUnit file. `--user` names the submitter, as
above.

The job's token is kept in `.agentic-hil/remote/<job_id>.json` under the
directory the command ran in, readable by this account alone where the platform
can say so, so `agentic-hil remote withdraw --job <job_id>` and
`agentic-hil remote fetch --job <job_id> --into <directory>` from the same
directory find it. These commands send the job token only to the same scheme,
host, effective port and base path recorded at submission. An explicit default
port, such as `:443` for HTTPS, matches an omitted port. If the addresses
differ, select the original bench to resolve `job_token_bench_mismatch`.
`agentic-hil remote status --job <job_id>` and
`agentic-hil remote queue` need the user's token and no job token. A bench that does
not answer is `bench_unreachable`.

Add `--verbose` to `remote submit --wait` to print the full report or to
`remote fetch` to save it in `report.json`. Both commands default to the
compact report.

`examples/ci/shared-bench.yml` is a GitHub Actions workflow that builds, submits
with `--wait --junit-xml` and uploads the result; see
[CI examples](ci-examples.md).

### From an MCP host

The bench server also answers MCP over Streamable HTTP at `/mcp`, with the
plan-only tools: check a plan, run it, follow it, read its report, and read the
bench and its queue. [MCP hosts](mcp-hosts.md#the-bench-server-over-http) has
the entry.

The MCP host sends the user's token as `Authorization: Bearer` on every request to
`/mcp`. A session answers only the user who opened it, and another user's request
gets the same answer an unknown session gets.

`test_reactor_report` returns the compact report by default. Pass
`{"run":"<job_id>","verbose":true}` for the full report. Include `job_token`
when reading from a different MCP session.

## What this release protects, and what it does not

Every request needs a valid bench user token. The bench refuses a missing or
invalid token as `unauthorized`. To submit a plan, the user needs the `submit`
role and a grant for every device the plan names. An authenticated user can read
the queue, the device inventory and the metadata of the jobs a device has run,
including their owners' names. Issue tokens only to users the bench trusts. A
user's job list shows only their own jobs, and a job's verdict reaches only its
owner and admins.
The owner's `job_token` keeps a job's report, logs, evidence and withdrawal to
whoever submitted it, and the admin role reads them without it.

What a submission cannot do is reach past the plan. The bench's authoritative
configuration decides which devices exist and what may be done to them, a plan
asking for more is refused at admission as it would be locally, and an upload
is stored as bytes: it is never built, imported or executed by the server.
`max_job_runtime_s` bounds how long one job holds the devices it names: a plan
that could not finish inside it is refused at admission, and a run that passes
it is stopped as `plan_runtime_exceeded`. The per-submitter limit counts the jobs
each verified user owns, so a name a client sends does not move a job onto another
user's limit.

Off loopback the server speaks TLS to encrypt plans, artifacts and tokens
in transit. The client uses the certificate to verify the bench's identity.
The bench uses the bearer token to verify the user's identity. Anyone who
obtains that token can act with the user's grants until the operator replaces
the token. A listener on loopback without `server.tls` is plain HTTP and only
the bench machine reaches it. Run a shared bench on a trusted network and use
the host firewall to restrict the port to the submitters' network.
`allowed_networks` filters connections that already reached the server.

A CI runner on the bench machine itself needs one rule. Drain and recover are
answered to the admin role, not to an account's address, so a runner that executes
a pull request's code must never hold an admin token. Give the runner a user token
without `admin` and keep the admin token off the machine. A runner with the
`submit` role can submit plans for its granted devices and read its own jobs.
The bench refuses drain and recover for that runner from every address.

The server is the only part of Agentic HIL that listens on the network. The MCP
server an agent starts speaks over its standard input and output, and the CAN
broker never listens on the network.

## Related

- [Configuration](configuration.md#bench-job-configuration-version-4): the
  `server` block and its limits.
- [CI examples](ci-examples.md): the workflows, including the shared bench one.
- [Security design](security-design.md#the-shared-bench): the boundary this page
  describes, as a design.
- [Safety model](safety-model.md): the locks and the quarantine a job runs
  under.

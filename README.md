# ArrayGuard — diagnostic collection prototype

A read-only diagnostic collection and analysis prototype for HPE Smart Array ADU reports. Not a deployed monitoring service and not a vendor-certified failure predictor.

## Run

Requires Python 3.10+ (Python 3.12 recommended).

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m arrayguard --host lab-01 /path/to/report1.zip /path/to/report2.zip
```

Provide two or more reports from the same host and timezone. The CLI sorts them by the report-local timestamp and outputs JSON for consecutive comparisons. Reports and JSON output may contain sensitive hardware identifiers; keep them private.

## Collect one report over SSH

Requires OpenSSH on the collector, an existing SSH key-based login, a verified host key
in known_hosts, and SSACLI at `/opt/smartstorageadmin/ssacli/bin/ssacli` on ESXi.
Use a dedicated key and the least privilege supported by the host. Do not disable
host-key checking or open SSH access beyond the management network.

```sh
mkdir -p -m 700 reports
python -m arrayguard.collector --host lab-01 --target root@192.0.2.10 \
    --slot 0 --output reports/first.zip
```

Select the controller slot using `ssacli ctrl all show config` on the host before
collecting. The command above uses a documentation-only address. Use a stable alias
for `--host`, and use the same alias for later analysis. Optional flags include
`--identity-file` and `--timeout` (default 180 seconds). The collector streams the
ZIP over SSH, validates it using the existing parser, and saves it with mode 0600.
An existing output file is never overwritten. The remote report is created under
a unique private `/tmp/arrayguard-*` directory and normally removed by a shell trap.
Remote cleanup cannot be guaranteed after disconnection or timeout; inspect the
host for an orphaned diagnostic process or temporary file before retrying. No RAID
configuration is changed. The host still needs temporary space to generate the
report. Successful collection does not establish disk health.

Generate a second report at a later time, with a different output filename, and
use the existing offline CLI to compare both snapshots. Do not schedule repeated
collection until duration and I/O impact have been measured on a real host.

## Multi-host pilot scheduler

Copy `hosts.example.yaml` to the ignored local `hosts.yaml`, edit the host aliases,
SSH targets and verified controller slots, then restrict access to the file:

```sh
cp hosts.example.yaml hosts.yaml
chmod 600 hosts.yaml
python -m arrayguard.scheduler --config hosts.yaml --cycles 1
```

The example addresses are reserved for documentation. Set `enabled: false` to
skip a host; SSH settings and host keys are inherited from OpenSSH. Each host
currently supports one configured controller slot. Do not configure multiple
aliases for the same physical endpoint or run multiple schedulers for the same
hosts. The worker count is bounded (1–64); the host list has no fixed cap.

For an approved pilot after checking storage I/O impact, use `--cycles 2` to
collect a baseline and analyze a second snapshot in the same process, or `--run`
for continuous collection. Each cycle completes before the configured interval
starts; this is a fixed-delay schedule, not a fixed-rate schedule. Start with
one worker and a conservative interval. The runner creates private local
scratch directories and deletes them after each job, including failed jobs.
It emits JSON lines with per-host results: `baseline`, `analyzed`, `error`, or
`paused`. Failures preserve the last successful snapshot and set `stale: true`.
A collection timeout pauses the host until an operator checks remote cleanup
and restarts the runner (or explicitly resumes the host in persistent mode).
The finite runner exits nonzero if any attempt failed.
Logs may contain private host aliases or diagnostic error messages; keep them
out of Git. Stop with Ctrl+C; active SSH jobs may take until their timeout to
finish. Without `--state`, a restart requires a new baseline.
This pilot has no jitter, distributed queue, HTTP API or monitoring exporter yet.
Do not deploy unattended until live testing is complete.

## Persistent pilot state (Linux)

```sh
mkdir -p -m 700 private
python -m arrayguard.scheduler --config hosts.yaml --state private/state.db --cycles 1
# Run again after the approved diagnostic interval, using the same state file.
python -m arrayguard.scheduler --config hosts.yaml --state private/state.db --cycles 1
```

Use a private local directory owned by the service user, not a shared/network
filesystem. The database (0600) stores one latest snapshot and latest attempt and
successful assessment per host, not time-series history. It contains sensitive
identifiers and SSH targets; do not publish it. Failure leaves the last success
intact but records stale status. A database error stops the runner instead of
silently falling back to RAM. Disabled/removed host rows are retained; do not reuse
an alias for a different host. Changed target or controller slot is rejected.
The state file is exclusively locked by one runner; never run different state
files against overlapping targets. A recorded timeout pause survives restart.
After verifying that no remote diagnostic is still running and cleanup is safe,
stop the runner and explicitly resume the affected host:

```sh
python -m arrayguard.scheduler --config hosts.yaml --state private/state.db \
    --resume-host lab-01 --cycles 1
```

A hard process/host crash before a timeout can be recorded is not covered by
persistent pause; inspect remote jobs before restarting after an abnormal exit.
`unknown` is not healthy. Findings now include `incomplete`,
`unavailable_counters`, `unavailable_deltas` and `counter_decreases` to help
investigate unsupported, missing or reset counters. These fields do not prove
why a hardware counter is unavailable. Report-local clocks still determine delta
intervals; validate clock synchronization before unattended deployment.

## Implemented

- Bounded ZIP member reads and hardened XML parsing.
- Physical disk identity by host, controller, location and serial number.
- Selected factory counters and error-log count, with missing values and all-ones hexadecimal fields treated as unknown (conservative provisional policy).
- Per-interval deltas, replacement/missing-disk detection and counter-decrease detection.
- Provisional rate rules: at least 10 new timeouts or 20 log entries per 15 minutes, normalized over each interval. New selected severe errors trigger `high`; historical severe counters trigger `watch`. Missing baselines produce `unknown` if no stronger rule triggers. `no_rule_triggered` does not prove disk health.
- One-shot OpenSSH collection with strict host-key checking, timeout, private temporary files, parser validation and non-overwriting publication.
- Bounded multi-host pilot scheduler with YAML configuration, per-cycle exclusivity, temporary report cleanup and in-memory or optional SQLite baselines.
- Synthetic unit tests for parser, collector and scheduler, plus local shell tests using a fake SSACLI. No customer reports included.

## Proposed next steps (not implemented)

- Extend the pilot scheduler with per-host scheduling, jitter, backoff and controller discovery. Never execute RAID modification commands.
- Measure diagnostic collection duration and storage latency on one host before selecting cadence or concurrency. Fast status collection is separate from ADU collection.
- Validate timezones and clock drift for live collection; add state retention/pruning for retired hosts and crash recovery safeguards.
- Prometheus cached `/metrics` and Zabbix HTTP/JSON with discovery; external monitoring owns long-term time series. Scrapes must never initiate diagnostics. Include collection age and success metrics. Consider optional serial label cardinality and counter resets.
- Scale through independent host shards before introducing a broker. If distributed work assignment becomes necessary, evaluate a durable queue and idempotent jobs with leases. Kafka is a separate option for durable event replay, not a prerequisite for monitoring.
- Live integration, real host permissions, hardware compatibility, status/rebuild parsing, collector security and operational testing are still outstanding. Thresholds and sentinel semantics need validation. No public release or license chosen yet.

## Data handling

Do not commit real ADU reports, real host inventories, secrets, or private analysis output. The included tests construct synthetic records. The parser emits serial numbers in local JSON; protect that output. SSH collection runs the diagnostic command and creates temporary files only; it does not change RAID configuration.

### Read-only RAID status pilot

Use the same private host configuration for a separate, lightweight status poll:

```sh
python -m arrayguard.raid --config hosts.yaml --cycles 1
python -m arrayguard.raid --config hosts.yaml --cycles 2 --interval 60
```

This polls controller/cache/battery status, logical drive status and rebuild
percentage (when reported), and physical drive status using three read-only
SSACLI `show status` queries in one SSH connection per host. It does not create
ADU reports or change the SQLite state. `stale: false` means collection was
successful, not that hardware is healthy. Missing percentages and optional
controller fields are `null`, not zero. Non-rebuild progress is not treated as
rebuild progress. Unknown hardware states are preserved verbatim; incomplete
or unsupported output fails closed. RAID-only configurations with at least one
logical and physical drive per controller are supported in this pilot.

`--run` repeats status polling until interrupted; `--timeout` defaults to 30
seconds for each host. A failed host is isolated and yields `stale: true`; a
finite run exits nonzero if any collection failed. For now run status and ADU
pilots separately: shared scheduling, cross-process coordination, restart
persistence for RAID status, and monitoring endpoints are not implemented.
Validate output against SSACLI on real hardware before production use.

# ArrayGuard — offline proof of concept

A read-only diagnostic analysis prototype for HPE Smart Array ADU reports. Not a deployed monitoring service and not a vendor-certified failure predictor.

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

## Implemented

- Bounded ZIP member reads and hardened XML parsing.
- Physical disk identity by host, controller, location and serial number.
- Selected factory counters and error-log count, with missing values and all-ones hexadecimal fields treated as unknown (conservative provisional policy).
- Per-interval deltas, replacement/missing-disk detection and counter-decrease detection.
- Provisional rate rules: at least 10 new timeouts or 20 log entries per 15 minutes, normalized over each interval. New selected severe errors trigger `high`; historical severe counters trigger `watch`. Missing baselines produce `unknown` if no stronger rule triggers. `no_rule_triggered` does not prove disk health.
- Nine synthetic unit tests. No customer reports included.

## Proposed next steps (not implemented)

- Host inventory with stable IDs; bounded asynchronous scheduler, per-host exclusivity, jitter, backoff, timeouts and verified SSH host keys. Discover controller slots before collecting. Never execute RAID modification commands.
- Measure diagnostic collection duration and storage latency on one host before selecting cadence or concurrency. Fast status collection is separate from ADU collection.
- SQLite state backend storing only latest successful snapshots, last attempts, freshness and assessment. Commit updates atomically. Preserve last successful data on collection errors but mark stale; do not return healthy for missing data. Validate timezones and clock drift for live collection.
- Prometheus cached `/metrics` and Zabbix HTTP/JSON with discovery; external monitoring owns long-term time series. Scrapes must never initiate diagnostics. Include collection age and success metrics. Consider optional serial label cardinality and counter resets.
- Scale through independent host shards before introducing a broker. If distributed work assignment becomes necessary, evaluate a durable queue and idempotent jobs with leases. Kafka is a separate option for durable event replay, not a prerequisite for monitoring.
- Live integration, real host permissions, hardware compatibility, status/rebuild parsing, collector security and operational testing are still outstanding. Thresholds and sentinel semantics need validation. No public release or license chosen yet.

## Data handling

Do not commit real ADU reports, real host inventories, secrets, or private analysis output. The included tests construct synthetic records. The parser emits serial numbers in local JSON; protect that output. No SSH or infrastructure changes are made by this prototype.

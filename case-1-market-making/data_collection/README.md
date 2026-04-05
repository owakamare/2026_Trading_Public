# Data Collection

This folder contains observe-only data capture utilities for Case 1.

## Scripts

- `collect_beta_data.py`
  - single session collector for a fixed duration
- `collect_beta_data_long.py`
  - supervisor loop that reconnects automatically across period/disconnect boundaries
  - writes one subfolder per session under a parent run folder

## Quick Start

From `case-1-market-making/`:

```bash
source ../.venv/bin/activate
```

Single session (15 minutes):

```bash
python data_collection/collect_beta_data.py \
  --duration 900 \
  --snapshot-every 1
```

Long observation (8 hours, auto-reconnect):

```bash
python data_collection/collect_beta_data_long.py \
  --total-duration 28800 \
  --snapshot-every 5 \
  --reconnect-delay-seconds 2 \
  --parent-log-dir logs/obs-long-8h
```

## Long-Run Output Layout

`collect_beta_data_long.py` writes:

- `PARENT/session-0001-YYYYmmdd-HHMMSS/events.jsonl`
- `PARENT/session-0002-.../events.jsonl`
- ...
- `PARENT/run_manifest.jsonl` (one row per session)
- `PARENT/run_summary.json` (overall totals)

This makes it easy to stitch sessions later even when the exchange ends each period.

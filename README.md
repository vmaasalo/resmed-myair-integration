# myair_sync

Fetches nightly CPAP data from the ResMed myAir API and syncs it to a [sleep-tracker](../sleep-tracker) instance. Runs as a cron job; re-posting is idempotent.

> **Warning:** Uses an undocumented, reverse-engineered EU API. ResMed may change its structure at any time without notice.

## How it works

1. Authenticates with the myAir EU API
2. Fetches the last N nights of CPAP records
3. For each record, POSTs to `POST /api/entries` on your sleep-tracker instance
4. The sleep tracker's COALESCE upsert merges CPAP fields into existing entries without overwriting manually-entered sleep, energy, or bedtime data

## Requirements

```bash
pip install requests
```

## Configuration

All configuration is via environment variables:

| Variable | Required | Description |
|---|---|---|
| `MYAIR_EMAIL` | yes | ResMed myAir email address |
| `MYAIR_PASSWORD` | yes | ResMed myAir password |
| `SLEEP_TRACKER_URL` | yes | Sleep tracker base URL, e.g. `https://example.com/sleep-tracker` |
| `SLEEP_TRACKER_API_KEY` | yes | API key sent as `X-API-Key` header |
| `FETCH_DAYS` | no (default: 30) | Number of past days to fetch |

## Running manually

```bash
export MYAIR_EMAIL="you@example.com"
export MYAIR_PASSWORD="yourpassword"
export SLEEP_TRACKER_URL="https://example.com/sleep-tracker"
export SLEEP_TRACKER_API_KEY="your-api-key"

python3 myair_sync.py
```

Exit code is 0 on success, 1 if any records failed to sync or required env vars are missing.

## Cron setup

Run daily at 07:00, logging to a file:

```
0 7 * * * /usr/bin/python3 /path/to/myair_sync.py >> /var/log/myair_sync.log 2>&1
```

Log lines look like:

```
2026-03-15 07:00:03 INFO Login successful (https://eu.myair.resmed.com/api/v2/auth)
2026-03-15 07:00:04 INFO Fetched 30 records from myAir
2026-03-15 07:00:07 INFO 30 records synced, 0 failed
```

### Storing credentials for cron

Option A — export from a file sourced by the cron environment:

```bash
# /etc/myair.env  (chmod 600, owned by cron user)
export MYAIR_EMAIL="you@example.com"
export MYAIR_PASSWORD="yourpassword"
export SLEEP_TRACKER_URL="https://example.com/sleep-tracker"
export SLEEP_TRACKER_API_KEY="your-api-key"
```

```cron
0 7 * * * . /etc/myair.env && /usr/bin/python3 /path/to/myair_sync.py >> /var/log/myair_sync.log 2>&1
```

Option B — inline in the crontab (less readable, but simple):

```cron
0 7 * * * MYAIR_EMAIL=you@example.com MYAIR_PASSWORD=secret SLEEP_TRACKER_URL=https://example.com/sleep-tracker SLEEP_TRACKER_API_KEY=key /usr/bin/python3 /path/to/myair_sync.py >> /var/log/myair_sync.log 2>&1
```

## Fields synced

| Field | Type | Description |
|---|---|---|
| `date` | `YYYY-MM-DD` | Night date (primary key) |
| `usage_minutes` | float | CPAP usage in minutes |
| `ahi` | float | Apnea-Hypopnea Index (events/hour) |
| `mask_off_count` | int | Mask disconnection count |
| `mask_leak_pct` | float | Mask leak (95th percentile) |
| `sleep_score` | int | myAir overall score (0–100) |

Fields missing from a given night's record are omitted from the POST payload, so the sleep tracker's existing values are preserved.

## Files

| File | Description |
|---|---|
| `myair_sync.py` | Main sync script |

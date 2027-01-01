# myair-integration

Fetches nightly CPAP data from the ResMed myAir API and syncs it to a [sleep-tracker](../sleep-tracker) instance. Runs as a daily cron job; re-posting is idempotent.

> **Warning:** Uses an undocumented, reverse-engineered EU API. ResMed may change its structure at any time without notice.

## How it works

```
06:50 cron: myair_auth.py
  │  Authenticates via Okta PKCE + email MFA
  │  Sends OTP email → Gmail → Zapier → otp_receiver.cgi → /tmp/myair_otp.txt
  │  Polls OTP file, verifies code, exchanges for access + refresh tokens
  │  Writes token.json
  │
07:00 cron: myair_sync.py
  │  Reads token.json (refreshes if expired)
  │  Fetches last N nights of CPAP records via GraphQL
  │  POSTs each record to /api/entries on your sleep-tracker instance
  │  Dates are shifted +1 day (myAir dates by evening; sleep tracker by morning)
```

The sleep tracker's COALESCE upsert merges CPAP fields into existing entries without overwriting manually-entered sleep, energy, or bedtime data.

## Requirements

```bash
pip install -r requirements.txt
```

## Configuration

Copy `.env.example` to `.env` and fill in your values.

| Variable | Required | Description |
|---|---|---|
| `MYAIR_EMAIL` | yes | ResMed myAir email address |
| `MYAIR_PASSWORD` | yes | ResMed myAir password |
| `SLEEP_TRACKER_URL` | yes | Sleep tracker base URL, e.g. `https://example.com/sleep-tracker` |
| `SLEEP_TRACKER_API_KEY` | yes | API key sent as `X-API-Key` header |
| `OTP_FILE` | no (default: `/tmp/myair_otp.txt`) | Path where `otp_receiver.cgi` writes the OTP |
| `FETCH_DAYS` | no (default: 30) | Number of past days to fetch |
| `MYAIR_COUNTRY` | no (default: `FI`) | Two-letter country code |

## Files

| File | Description |
|---|---|
| `myair_auth.py` | Authentication script — run before `myair_sync.py` |
| `myair_sync.py` | Sync script — reads `token.json`, fetches and posts records |
| `otp_receiver.fcgi` | FCGI webhook for Dreamhost — receives OTP from Zapier |
| `token.json` | Access + refresh tokens (gitignored, written by `myair_auth.py`) |

## Cron setup

```cron
50 6 * * *  /path/to/.venv/bin/python /path/to/myair_auth.py >> /var/log/myair_auth.log 2>&1
 0 7 * * *  /path/to/.venv/bin/python /path/to/myair_sync.py >> /var/log/myair_sync.log 2>&1
```

Cron uses the server's time zone. Schedule the sync for after you normally get up: nights still in progress are only completed by the next run.

The `.env` file is loaded automatically from the script directory, so no extra cron environment setup is needed.

## MFA automation: Zapier + otp_receiver.cgi

Email OTP delivery is automated via Gmail → Zapier → an FCGI webhook:

1. **Trigger**: Email by Zapier — New Inbound Email
2. **Formatter**: Formatter by Zapier – Text → Extract Pattern (from Body Plain) → regex `\b(\d{6})\b` → match all: false
3. **Webhook**: POST to `https://yourserver.com/myair/otp_receiver.fcgi`
   - Body type: JSON
   - Body: `{"code": "{{step2.output 0}}"}` (you may need to do a test run to see the outputs)
  
Once you have set Zapier up, configure an email rule in Gmail to forward all login code messages sent by MyAir to Zapier. 
The target email address can be found in `Email by Zapier`’s tab `Configure`. 
Gmail wants to verify the address by sending a link to click, you can find it in Zapier’s history.

### Deploying otp_receiver.fcgi (Dreamhost)

1. Upload `otp_receiver.fcgi` to your web directory (e.g. `~/example.com/myair/`)
2. `chmod +x otp_receiver.fcgi`. The first line must point to a Python that has `flup` installed; the system Python does not.
3. Add to `.htaccess` in that directory:
   ```apache
   Options +ExecCGI
   AddHandler fcgid-script .fcgi
   ```
4. `OTP_FILE` is hardcoded to `/home/valter/tmp/myair_otp.txt` as the default — create the directory if needed: `mkdir -p ~/tmp`
5. Test:
   ```bash
   curl -X POST -H "Content-Type: application/json" \
        -d '{"code":"000000"}' \
        https://yourserver.com/myair/otp_receiver.fcgi
   ```
   Expected response: `OK`

## Fields synced

| Field | Type | Description |
|---|---|---|
| `date` | `YYYY-MM-DD` | Morning date (shifted +1 day from myAir's evening date) |
| `usage_minutes` | float | CPAP usage in minutes |
| `ahi` | float | Apnea-Hypopnea Index (events/hour) |
| `mask_off_count` | int | Mask disconnection count |
| `mask_leak_pct` | float | Mask leak (95th percentile) |
| `sleep_score` | int | myAir overall score (0–100) |
| `mask_on_time` | `HH:MM` | First mask-on of the night (Europe/Helsinki), from the Nightly Timeline |
| `mask_off_time` | `HH:MM` | Last mask-off of the night (Europe/Helsinki), from the Nightly Timeline |

Fields missing from a given night's record are omitted from the POST payload, preserving any existing values in the sleep tracker. `time_in_bed` is intentionally not synced — the sleep tracker derives it from bedtime and `mask_off_time` (or `usage_minutes`) as a fallback, so manually entered values are never overwritten. Likewise `bedtime` is not synced — the sleep tracker falls back to `mask_on_time`.

Mask times are best effort: if the timeline query fails, a warning is logged and the other fields still sync.

## Running manually

```bash
# Step 1: authenticate (enter OTP when prompted via Zapier)
python myair_auth.py

# Step 2: sync
python myair_sync.py
```

Exit code is 0 on success, 1 if authentication fails, required env vars are missing, or any records failed to sync.

#!/usr/bin/env python3
"""
ResMed myAir – daily CPAP sync to sleep-tracker API.
Uses the unofficial (reverse-engineered) EU API.

Configuration:
    Copy .env.example to .env and fill in your values.

    MYAIR_EMAIL           ResMed myAir email address (required)
    MYAIR_PASSWORD        ResMed myAir password (required)
    SLEEP_TRACKER_URL     Sleep tracker API base URL, e.g. https://example.com/sleep-tracker (required)
    SLEEP_TRACKER_API_KEY API key sent as X-API-Key header (required)
    FETCH_DAYS            Number of days to fetch (default: 30)

Warning: This uses an undocumented API. ResMed may change its structure at any time without notice.

Installation:
    pip install requests python-dotenv

Cron example (daily at 07:00):
    0 7 * * * /usr/bin/python3 /path/to/myair_sync.py >> /var/log/myair_sync.log 2>&1
"""

import json
import logging
import os
import sys
from datetime import datetime, date
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

# ── Logging ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# ── myAir endpoints ────────────────────────────────────────────────────────────
BASE_URL     = "https://eu.myair.resmed.com"
AUTH_URL     = f"{BASE_URL}/api/v2/auth"

BASE_URL_ALT = "https://myair.resmed.eu"
AUTH_URL_ALT = f"{BASE_URL_ALT}/api/v2/auth"

HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
}


# ── myAir API ──────────────────────────────────────────────────────────────────
def login(email: str, password: str) -> tuple[str | None, str | None]:
    """Login to myAir and return (access_token, base_url)."""
    payload = {"email": email, "password": password}

    for auth_url, base_url in [(AUTH_URL, BASE_URL), (AUTH_URL_ALT, BASE_URL_ALT)]:
        try:
            r = requests.post(auth_url, json=payload, headers=HEADERS, timeout=15)
            if r.status_code == 200:
                data = r.json()
                token = data.get("access_token") or data.get("token") or data.get("accessToken")
                if token:
                    log.info("Login successful (%s)", auth_url)
                    return token, base_url
            elif r.status_code == 401:
                log.error("Login failed: invalid email or password")
                return None, None
        except requests.RequestException as e:
            log.warning("Connection error (%s): %s", auth_url, e)
            continue

    log.error("Login failed on all endpoints")
    return None, None


def fetch_records(token: str, base_url: str, days: int = 30) -> list[dict]:
    """Fetch CPAP records for the last N days."""
    data_url = f"{base_url.rstrip('/')}/api/v2/records"
    headers = {**HEADERS, "Authorization": f"Bearer {token}"}
    params = {"limit": days}

    try:
        r = requests.get(data_url, headers=headers, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
        records = (
            data.get("records")
            or data.get("sleepRecords")
            or data.get("data")
            or (data if isinstance(data, list) else [])
        )
        return records
    except requests.HTTPError as e:
        log.error("HTTP error fetching records: %s – response: %s", e, r.text[:200])
        return []
    except requests.RequestException as e:
        log.error("Network error fetching records: %s", e)
        return []


def parse_record(raw: dict) -> dict | None:
    """Normalise a single record – different API versions use different keys."""
    def pick(*keys):
        for k in keys:
            v = raw.get(k)
            if v is not None:
                return v
        return None

    date_str = pick("startDate", "date", "sleepDate", "recordDate")
    if not date_str:
        return None

    try:
        if "T" in str(date_str):
            d = datetime.fromisoformat(str(date_str).replace("Z", "+00:00")).date()
        else:
            d = date.fromisoformat(str(date_str)[:10])
    except ValueError:
        d = str(date_str)[:10]

    return {
        "date":           str(d),
        "usage_minutes":  pick("totalUsage", "usageMinutes", "usage", "minutesAsleep"),
        "ahi":            pick("ahi", "AHI", "ahiEvents", "eventsPerHour"),
        "mask_off_count": pick("maskPairCount", "maskOffCount", "maskOnOff"),
        "mask_leak_pct":  pick("leakPercentile", "maskLeak", "leak95"),
        "sleep_score":    pick("myAirScore", "sleepScore", "score", "totalScore"),
    }


# ── Sleep tracker API ──────────────────────────────────────────────────────────
def post_to_sleep_tracker(record: dict, base_url: str, api_key: str) -> bool:
    """POST a CPAP record to the sleep tracker API. Returns True on success."""
    url = f"{base_url.rstrip('/')}/api/entries"
    payload = {k: v for k, v in record.items() if v is not None}

    try:
        r = requests.post(
            url,
            json=payload,
            headers={"X-API-Key": api_key, "Content-Type": "application/json"},
            timeout=15,
        )
        if r.status_code == 200:
            return True
        log.error("Failed to post record for %s: HTTP %s – %s", record.get("date"), r.status_code, r.text[:200])
        return False
    except requests.RequestException as e:
        log.error("Network error posting record for %s: %s", record.get("date"), e)
        return False


# ── Main ───────────────────────────────────────────────────────────────────────
def main():
    required = {
        "MYAIR_EMAIL": os.environ.get("MYAIR_EMAIL"),
        "MYAIR_PASSWORD": os.environ.get("MYAIR_PASSWORD"),
        "SLEEP_TRACKER_URL": os.environ.get("SLEEP_TRACKER_URL"),
        "SLEEP_TRACKER_API_KEY": os.environ.get("SLEEP_TRACKER_API_KEY"),
    }
    missing = [k for k, v in required.items() if not v]
    if missing:
        log.error("Missing required environment variables: %s", ", ".join(missing))
        sys.exit(1)

    fetch_days = int(os.environ.get("FETCH_DAYS", "30"))

    token, myair_base_url = login(required["MYAIR_EMAIL"], required["MYAIR_PASSWORD"])
    if not token:
        sys.exit(1)

    raw_records = fetch_records(token, myair_base_url, days=fetch_days)
    if not raw_records:
        log.error("No records returned. The API structure may have changed.")
        sys.exit(1)

    log.info("Fetched %d records from myAir", len(raw_records))

    debug_path = Path(__file__).parent / "last_fetch.json"
    debug_path.write_text(json.dumps(raw_records, indent=2, default=str))
    log.info("Raw records saved to %s", debug_path)

    synced = 0
    failed = 0
    for raw in raw_records:
        record = parse_record(raw)
        if not record or not record.get("date"):
            log.warning("Skipping record with missing date: %s", raw)
            continue
        if post_to_sleep_tracker(record, required["SLEEP_TRACKER_URL"], required["SLEEP_TRACKER_API_KEY"]):
            synced += 1
        else:
            failed += 1

    log.info("%d records synced, %d failed", synced, failed)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()

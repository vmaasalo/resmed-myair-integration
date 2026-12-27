#!/usr/bin/env python3
"""
ResMed myAir – daily CPAP sync to sleep-tracker API.
Uses the reverse-engineered GraphQL/Hyperdrive API with Okta authentication.

Run myair_auth.py first (e.g. at 06:50) to obtain/refresh token.json,
then run this script (e.g. at 07:00).

Configuration:
    Copy .env.example to .env and fill in your values.

    SLEEP_TRACKER_URL     Sleep tracker API base URL, e.g. https://example.com/sleep-tracker (required)
    SLEEP_TRACKER_API_KEY API key sent as X-API-Key header (required)
    FETCH_DAYS            Number of days to fetch (default: 30)
    MYAIR_COUNTRY         Two-letter country code, e.g. FI (default: FI)

Warning: This uses an undocumented API. ResMed may change its structure at any time without notice.

Cron example:
    50 6 * * * /path/to/.venv/bin/python /path/to/myair_auth.py >> /var/log/myair_auth.log 2>&1
     0 7,10 * * * /path/to/.venv/bin/python /path/to/myair_sync.py >> /var/log/myair_sync.log 2>&1
"""

import calendar
import json
import logging
import os
import re
import sys
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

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

# ── Constants ──────────────────────────────────────────────────────────────────
OKTA_TOKEN_URL  = "https://id.resmed.eu/oauth2/aus2uznux2sYKTsEg417/v1/token"
OKTA_CLIENT_ID  = "0oa2uz04d2Pks2NgR417"
REDIRECT_URI    = "https://myair.resmed.eu"
GRAPHQL_URL     = "https://graphql.hyperdrive.resmed.eu/graphql"

# myAir stamps timeline events with the standard-time offset all year round,
# so they must be converted to get correct wall-clock times in summer.
LOCAL_TZ = ZoneInfo("Europe/Helsinki")

TOKEN_FILE = Path(__file__).parent / "token.json"
APPSYNC_API_KEY = "da2-o66oo6xdnfh5hlfuw5yw5g2dtm"

GRAPHQL_QUERY = """
query GetPatientSleepRecords($startMonth: AWSDate!, $endMonth: AWSDate!) {
  getPatientWrapper {
    sleepRecords(startMonth: $startMonth, endMonth: $endMonth) {
      items {
        startDate
        totalUsage
        sleepScore
        ahi
        maskPairCount
        leakPercentile
      }
    }
  }
}
"""

TIMELINE_QUERY = """
query GetDailyTherapyData($startDate: AWSDate!, $endDate: AWSDate!) {
  getPatientWrapper {
    dailyTherapyData(startDate: $startDate, endDate: $endDate) {
      date
      therapyStatusEvents {
        date
        eventType
      }
    }
  }
}
"""


# ── myAir API ──────────────────────────────────────────────────────────────────
def _load_token(token_file: Path) -> str:
    """Read token.json and return a valid access token, refreshing if needed."""
    if not token_file.exists():
        raise SystemExit(
            f"token.json not found at {token_file}. Run myair_auth.py first."
        )

    data = json.loads(token_file.read_text())
    access_token  = data.get("access_token")
    expires_at    = data.get("expires_at", 0)
    refresh_token = data.get("refresh_token")

    # Use the existing access token if it has more than 5 minutes left
    if access_token and time.time() < expires_at - 300:
        log.info("Using cached access token (expires in %.0fs)", expires_at - time.time())
        return access_token

    if not refresh_token:
        raise SystemExit(
            "Access token expired and no refresh token in token.json. "
            "Run myair_auth.py to re-authenticate."
        )

    log.info("Access token expired, refreshing …")
    try:
        r = requests.post(
            OKTA_TOKEN_URL,
            data={
                "grant_type":    "refresh_token",
                "refresh_token": refresh_token,
                "client_id":     OKTA_CLIENT_ID,
                "redirect_uri":  REDIRECT_URI,
                "scope":         "openid profile email offline_access",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=15,
        )
        r.raise_for_status()
    except requests.RequestException as e:
        raise SystemExit(f"Token refresh failed: {e}") from e

    body = r.json()
    new_access  = body.get("access_token")
    new_refresh = body.get("refresh_token", refresh_token)
    expires_in  = body.get("expires_in", 7200)

    if not new_access:
        raise SystemExit(f"Token refresh returned no access_token: {body}")

    updated: dict = {
        "access_token":  new_access,
        "expires_at":    time.time() + expires_in,
        "refresh_token": new_refresh,
    }
    token_file.write_text(json.dumps(updated, indent=2))
    log.info("Token refreshed and token.json updated")
    return new_access


def _month_ranges(days: int) -> list[tuple[str, str]]:
    """Return (startMonth, endMonth) pairs covering the last N days."""
    today = date.today()
    start = today - timedelta(days=days - 1)

    months = []
    d = start.replace(day=1)
    while d <= today:
        last_day = calendar.monthrange(d.year, d.month)[1]
        months.append((
            d.strftime("%Y-%m-01"),
            d.strftime(f"%Y-%m-{last_day:02d}"),
        ))
        if d.month == 12:
            d = d.replace(year=d.year + 1, month=1)
        else:
            d = d.replace(month=d.month + 1)
    return months


def _headers(token: str, country: str) -> dict:
    return {
        "Authorization":    f"Bearer {token}",
        "x-api-key":        APPSYNC_API_KEY,
        "Content-Type":     "application/json",
        "Accept":           "application/json",
        "User-Agent":       "Mozilla/5.0",
        "RMDAppVersion":    "2.0.0",
        "RMDCountry":       country,
        "RMDHandsetId":     str(uuid.uuid4()),
        "RMDHandsetModel":  "Python",
        "RMDHandsetOSVersion": "3",
        "RMDHandsetPlatform":  "Web",
        "RMDLanguage":      "en",
        "RMDProduct":       "myAir EU",
    }


def fetch_mask_times(token: str, days: int, country: str) -> dict[str, dict]:
    """Return {myAir date: {maskOnTime, maskOffTime}} from the nightly timeline.

    First maskOn and last maskOff of the night, as Finnish HH:MM. Best effort:
    returns {} on failure so the other CPAP fields still sync.
    """
    today = date.today()
    payload = {
        "operationName": "GetDailyTherapyData",
        "variables": {
            "startDate": str(today - timedelta(days=days - 1)),
            "endDate":   str(today),
        },
        "query": TIMELINE_QUERY,
    }
    try:
        r = requests.post(GRAPHQL_URL, json=payload, headers=_headers(token, country), timeout=15)
        r.raise_for_status()
        data = r.json()
        if data.get("errors"):
            log.warning("Timeline GraphQL errors, skipping mask times: %s", data["errors"])
            return {}

        result = {}
        for night in data["data"]["getPatientWrapper"]["dailyTherapyData"] or []:
            times: dict[str, list[datetime]] = {"maskOn": [], "maskOff": []}
            for event in night.get("therapyStatusEvents") or []:
                if event["eventType"] in times:
                    # Drop fractions: Python < 3.11 rejects e.g. "17.61"
                    stamp = re.sub(r"\.\d+", "", event["date"]).replace("Z", "+00:00")
                    times[event["eventType"]].append(
                        datetime.fromisoformat(stamp).astimezone(LOCAL_TZ)
                    )
            result[night["date"]] = {
                "maskOnTime":  min(times["maskOn"]).strftime("%H:%M") if times["maskOn"] else None,
                "maskOffTime": max(times["maskOff"]).strftime("%H:%M") if times["maskOff"] else None,
            }
        return result
    except (requests.RequestException, KeyError, TypeError, ValueError) as e:
        log.warning("Timeline fetch failed, skipping mask times: %s", e)
        return {}


def fetch_records(token: str, days: int, country: str) -> list[dict]:
    """Fetch CPAP records for the last N days via GraphQL."""
    headers = _headers(token, country)
    cutoff = str(date.today() - timedelta(days=days - 1))
    all_records = []

    for start_month, end_month in _month_ranges(days):
        payload = {
            "operationName": "GetPatientSleepRecords",
            "variables":     {"startMonth": start_month, "endMonth": end_month},
            "query":         GRAPHQL_QUERY,
        }
        try:
            r = requests.post(GRAPHQL_URL, json=payload, headers=headers, timeout=15)
            r.raise_for_status()
            data = r.json()
            if "errors" in data:
                log.error("GraphQL errors for %s: %s", start_month[:7], data["errors"])
                continue
            items = (
                data.get("data", {})
                    .get("getPatientWrapper", {})
                    .get("sleepRecords", {})
                    .get("items", [])
            )
            log.info("Fetched %d records for %s (unfiltered)", len(items), start_month[:7])
            all_records.extend(items)
        except requests.RequestException as e:
            log.error("Network error fetching %s: %s", start_month[:7], e)

    # Note: myAir dates sessions by the evening they start; myair_sync.py shifts
    # dates forward by one day when posting. This means the most recent myAir
    # record (last night) may not yet be available at sync time, so the effective
    # window is often days-1 records rather than days.
    log.info("Filtering for last %d days (cutoff: %s)", days, cutoff)
    return [rec for rec in all_records if rec.get("startDate", "") >= cutoff]


def parse_record(raw: dict) -> dict | None:
    """Normalise a raw GraphQL record."""
    date_str = raw.get("startDate")
    if not date_str:
        return None
    try:
        if "T" in str(date_str):
            d = datetime.fromisoformat(str(date_str).replace("Z", "+00:00")).date()
        else:
            d = date.fromisoformat(str(date_str)[:10])
    except ValueError:
        d = str(date_str)[:10]

    usage_minutes = raw.get("totalUsage")
    return {
        # myAir dates the session by the evening it started; shift forward one day
        # so it aligns with the morning the user woke up (sleep tracker convention).
        "date":           str(d + timedelta(days=1)),
        "usage_minutes":  usage_minutes,
        "ahi":            raw.get("ahi"),
        "mask_off_count": raw.get("maskPairCount"),
        "mask_leak_pct":  raw.get("leakPercentile"),
        "sleep_score":    raw.get("sleepScore"),
        "mask_on_time":   raw.get("maskOnTime"),
        "mask_off_time":  raw.get("maskOffTime"),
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
        "SLEEP_TRACKER_URL":     os.environ.get("SLEEP_TRACKER_URL"),
        "SLEEP_TRACKER_API_KEY": os.environ.get("SLEEP_TRACKER_API_KEY"),
    }
    missing = [k for k, v in required.items() if not v]
    if missing:
        log.error("Missing required environment variables: %s", ", ".join(missing))
        sys.exit(1)

    fetch_days = int(os.environ.get("FETCH_DAYS", "30"))
    country    = os.environ.get("MYAIR_COUNTRY", "FI")

    token = _load_token(TOKEN_FILE)

    raw_records = fetch_records(token, fetch_days, country)
    if not raw_records:
        log.error("No records returned.")
        sys.exit(1)

    mask_times = fetch_mask_times(token, fetch_days, country)
    for raw in raw_records:
        raw.update(mask_times.get(str(raw.get("startDate"))[:10], {}))

    log.info("Fetched %d records from myAir (within last %d days)", len(raw_records), fetch_days)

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

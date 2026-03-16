#!/usr/bin/env python3
"""
ResMed myAir – Okta PKCE authentication with email MFA.

Obtains an access token (and refresh token if offline_access is granted)
and writes token.json next to this script.  Run this before myair_sync.py.

Configuration (via .env or environment):
    MYAIR_EMAIL     ResMed myAir account email (required)
    MYAIR_PASSWORD  ResMed myAir account password (required)
    OTP_FILE        Path where the webhook writes the 6-digit OTP
                    (default: /tmp/myair_otp.txt)
"""

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import time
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

# ── Constants ──────────────────────────────────────────────────────────────────
OKTA_BASE       = "https://id.resmed.eu"
OKTA_AUTHN_URL  = f"{OKTA_BASE}/api/v1/authn"
OKTA_AUTH_SERVER = "aus2uznux2sYKTsEg417"
OKTA_AUTHORIZE_URL = f"{OKTA_BASE}/oauth2/{OKTA_AUTH_SERVER}/v1/authorize"
OKTA_TOKEN_URL     = f"{OKTA_BASE}/oauth2/{OKTA_AUTH_SERVER}/v1/token"
OKTA_CLIENT_ID  = "0oa2uz04d2Pks2NgR417"
REDIRECT_URI    = "https://myair.resmed.eu"

TOKEN_FILE = Path(__file__).parent / "token.json"
OTP_POLL_INTERVAL = 2   # seconds
OTP_TIMEOUT       = 180 # seconds


# ── PKCE helpers ───────────────────────────────────────────────────────────────
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _pkce_pair() -> tuple[str, str]:
    verifier  = _b64url(os.urandom(64))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


# ── Auth steps ─────────────────────────────────────────────────────────────────
def _authn(email: str, password: str) -> dict:
    """POST /api/v1/authn and return the response body."""
    r = requests.post(
        OKTA_AUTHN_URL,
        json={"username": email, "password": password},
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=15,
    )
    if r.status_code == 404:
        log.error(
            "POST /api/v1/authn returned 404. "
            "This Okta org may use OIE (Interaction Code flow) instead of Classic. "
            "Update myair_auth.py to use the OIE flow."
        )
        sys.exit(1)
    r.raise_for_status()
    return r.json()


def _trigger_email_otp(factor_id: str, state_token: str) -> None:
    """Send the OTP email by calling verify with no passCode."""
    url = f"{OKTA_AUTHN_URL}/factors/{factor_id}/verify"
    r = requests.post(
        url,
        json={"stateToken": state_token},
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=15,
    )
    # MFA_CHALLENGE response is expected here — any 2xx is fine
    if not r.ok:
        log.warning("Trigger OTP returned HTTP %s: %s", r.status_code, r.text[:200])


def _wait_for_otp(otp_file: str, auth_start: float) -> str:
    """Poll otp_file until a fresh code appears or timeout."""
    log.info("Waiting for OTP in %s (timeout %ds) …", otp_file, OTP_TIMEOUT)
    deadline = auth_start + OTP_TIMEOUT
    while time.time() < deadline:
        if os.path.exists(otp_file):
            if os.path.getmtime(otp_file) > auth_start:
                code = Path(otp_file).read_text().strip()
                os.unlink(otp_file)
                log.info("OTP received")
                return code
        time.sleep(OTP_POLL_INTERVAL)
    log.error("Timed out waiting for OTP after %ds", OTP_TIMEOUT)
    sys.exit(1)



def _verify_otp(factor_id: str, state_token: str, otp: str) -> str:
    """Submit the OTP and return the sessionToken."""
    url = f"{OKTA_AUTHN_URL}/factors/{factor_id}/verify"
    r = requests.post(
        url,
        json={"stateToken": state_token, "passCode": otp},
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=15,
    )
    r.raise_for_status()
    body = r.json()
    if body.get("status") != "SUCCESS":
        log.error("MFA verify did not return SUCCESS: %s", body)
        sys.exit(1)
    session_token = body.get("sessionToken")
    if not session_token:
        log.error("No sessionToken in verify response: %s", body)
        sys.exit(1)
    return session_token


def _establish_session_cookie(session_token: str, http: requests.Session) -> None:
    """/login/sessionCookieRedirect exchanges a sessionToken for a real sid cookie.

    This is the correct mechanism for custom Okta domains.  Okta sets the sid
    cookie and then redirects — following the redirect chain via requests.Session
    captures the cookie for subsequent requests.
    """
    r = http.get(
        f"{OKTA_BASE}/login/sessionCookieRedirect",
        params={"token": session_token, "redirectUrl": f"{OKTA_BASE}/"},
        timeout=15,
        # allow_redirects=True (default) so we follow the redirect and collect cookies
    )
    if "sid" in http.cookies:
        log.info("Okta sid cookie established")
    else:
        log.warning(
            "No sid cookie after sessionCookieRedirect (HTTP %s). "
            "Cookies present: %s — will attempt authorize anyway.",
            r.status_code,
            list(http.cookies.keys()),
        )


def _authorize(code_challenge: str, state: str, http: requests.Session) -> str:
    """GET the authorize endpoint with prompt=none using the sid session cookie.

    Requires _establish_session_cookie to have been called first so that `http`
    carries a valid sid cookie for id.resmed.eu.
    """
    params = {
        "client_id":             OKTA_CLIENT_ID,
        "response_type":         "code",
        "response_mode":         "okta_post_message",
        "scope":                 "openid profile email offline_access",
        "redirect_uri":          REDIRECT_URI,
        "state":                 state,
        "code_challenge":        code_challenge,
        "code_challenge_method": "S256",
        "prompt":                "none",
    }
    r = http.get(OKTA_AUTHORIZE_URL, params=params, timeout=15)

    # The postMessage payload uses JS assignment:  data.code = 'VALUE';
    # Values may contain JS \xNN hex escapes (e.g. \x2D for '-').
    def _decode_js(s: str) -> str:
        return re.sub(r'\\x([0-9A-Fa-f]{2})', lambda m: chr(int(m.group(1), 16)), s)

    err_match = re.search(r"data\.error\s*=\s*'([^']+)'", r.text)
    if err_match:
        err_desc = re.search(r"data\.error_description\s*=\s*'([^']+)'", r.text)
        log.error(
            "Authorize error: %s – %s",
            _decode_js(err_match.group(1)),
            _decode_js(err_desc.group(1)) if err_desc else "(no description)",
        )
        sys.exit(1)

    code_match = re.search(r"data\.code\s*=\s*'([^']+)'", r.text)
    if not code_match:
        log.error(
            "Could not find 'code' in okta_post_message HTML (HTTP %s). "
            "Cookies sent: %s\nFull body:\n%s",
            r.status_code,
            list(http.cookies.keys()),
            r.text,
        )
        sys.exit(1)

    return _decode_js(code_match.group(1))


def _exchange_code(code: str, code_verifier: str) -> dict:
    """POST /v1/token to exchange the auth code for tokens."""
    r = requests.post(
        OKTA_TOKEN_URL,
        data={
            "grant_type":    "authorization_code",
            "code":          code,
            "code_verifier": code_verifier,
            "client_id":     OKTA_CLIENT_ID,
            "redirect_uri":  REDIRECT_URI,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=15,
    )
    if not r.ok:
        log.error("Token exchange failed: HTTP %s – %s", r.status_code, r.text[:400])
        sys.exit(1)
    return r.json()


# ── Main ───────────────────────────────────────────────────────────────────────
def main() -> None:
    email    = os.environ.get("MYAIR_EMAIL")
    password = os.environ.get("MYAIR_PASSWORD")
    otp_file = os.environ.get("OTP_FILE", "/tmp/myair_otp.txt")

    if not email or not password:
        log.error("MYAIR_EMAIL and MYAIR_PASSWORD must be set")
        sys.exit(1)

    # Persistent session so the sid cookie flows from /api/v1/sessions → /v1/authorize
    http = requests.Session()

    # 1. PKCE pair
    code_verifier, code_challenge = _pkce_pair()
    state = secrets.token_hex(16)

    # 2. Primary authentication
    log.info("Authenticating as %s …", email)
    authn_body = _authn(email, password)

    status = authn_body.get("status")
    if status == "SUCCESS":
        # No MFA required — unlikely but handle it
        session_token = authn_body.get("sessionToken")
        if not session_token:
            log.error("Unexpected SUCCESS response without sessionToken")
            sys.exit(1)
        log.info("Authentication succeeded without MFA")
    elif status == "MFA_ENROLL":
        log.error(
            "Account requires MFA enrolment — complete enrolment in the browser first."
        )
        sys.exit(1)
    elif status in ("MFA_REQUIRED", "MFA_CHALLENGE"):
        # Find the email factor
        factors = authn_body.get("_embedded", {}).get("factors", [])
        email_factor = next(
            (f for f in factors if f.get("factorType") == "email"),
            None,
        )
        if not email_factor:
            factor_list = [(f.get("factorType"), f.get("provider")) for f in factors]
            log.error(
                "No email factor found. Available factors: %s. "
                "Add an email factor in the myAir account settings.",
                factor_list,
            )
            sys.exit(1)

        factor_id   = email_factor["id"]
        state_token = authn_body["stateToken"]

        # Record the time before triggering — OTP file must be newer than this
        auth_start = time.time()

        # Trigger the OTP email
        log.info("Triggering OTP email (factor %s) …", factor_id)
        _trigger_email_otp(factor_id, state_token)

        # Wait for the webhook to deliver the code
        otp = _wait_for_otp(otp_file, auth_start)

        # Verify the OTP
        log.info("Submitting OTP …")
        session_token = _verify_otp(factor_id, state_token, otp)
    else:
        log.error("Unexpected authn status: %s – full response: %s", status, authn_body)
        sys.exit(1)

    # 3. Exchange sessionToken for a real sid cookie, then get the auth code
    log.info("Establishing Okta session cookie …")
    _establish_session_cookie(session_token, http)

    log.info("Exchanging session for auth code …")
    auth_code = _authorize(code_challenge, state, http)

    # 4. Token exchange
    log.info("Exchanging auth code for tokens …")
    token_body = _exchange_code(auth_code, code_verifier)

    access_token  = token_body.get("access_token")
    refresh_token = token_body.get("refresh_token")
    expires_in    = token_body.get("expires_in", 7200)

    if not access_token:
        log.error("No access_token in token response: %s", token_body)
        sys.exit(1)

    if not refresh_token:
        log.warning(
            "No refresh_token returned. offline_access scope may not be granted. "
            "myair_auth.py must re-run each day."
        )

    # 5. Write token.json
    token_data: dict = {
        "access_token": access_token,
        "expires_at":   time.time() + expires_in,
    }
    if refresh_token:
        token_data["refresh_token"] = refresh_token

    TOKEN_FILE.write_text(json.dumps(token_data, indent=2))
    log.info("token.json written (expires in %ds)", expires_in)


if __name__ == "__main__":
    main()

#!/home/valter/sleep-tracker/venv/bin/python3
"""
FCGI webhook for Dreamhost shared hosting.
Receives the Zapier POST with the 6-digit OTP and writes it to OTP_FILE.

Deploy alongside .htaccess that has:
    AddHandler fcgid-script .fcgi
    Options +ExecCGI

chmod +x this file.

Test with:
    curl -X POST -H "Content-Type: application/json" \
         -d '{"code":"482931"}' \
         https://yourserver.com/myair/otp_receiver.fcgi
"""

import json
import os
from pathlib import Path

from flup.server.fcgi import WSGIServer

OTP_FILE = os.environ.get("OTP_FILE", "/home/valter/tmp/myair_otp.txt")


def app(environ, start_response):
    try:
        length = int(environ.get("CONTENT_LENGTH", 0))
        body   = environ["wsgi.input"].read(length)
        code   = json.loads(body)["code"].strip()
        if not (code.isdigit() and len(code) == 6):
            raise ValueError(f"code must be exactly 6 digits, got: {code!r}")
        Path(OTP_FILE).write_text(code)
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"OK\n"]
    except Exception as e:
        start_response("400 Bad Request", [("Content-Type", "text/plain")])
        return [f"Bad Request: {e}\n".encode()]


WSGIServer(app).run()

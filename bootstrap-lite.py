"""Initialize the first Streamdesk Lite admin through Dispatcharr's local API."""

import json
import os
import secrets
import time
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Keep setup credentials on loopback, even when proxy environment variables are set.
OPENER = build_opener(ProxyHandler({}), NoRedirect())


def request(path, payload=None):
    port = int(os.environ.get("DISPATCHARR_PORT", "9191"))
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    url = f"http://127.0.0.1:{port}/api/accounts/{path}/"
    headers = {"Content-Type": "application/json"} if body is not None else {}
    with OPENER.open(Request(url, data=body, headers=headers), timeout=5) as response:
        return json.load(response)


def initialize():
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        try:
            status = request("initialize-superuser")
        except (URLError, OSError, ValueError):
            time.sleep(3)
            continue
        if status.get("superuser_exists"):
            return
        if status.get("setup_allowed"):
            break
        print("Streamdesk Lite: local setup is unavailable. Use the setup page.", flush=True)
        return
    else:
        print("Streamdesk Lite: admin setup timed out waiting for Dispatcharr.", flush=True)
        return

    credentials = {"username": "admin", "password": secrets.token_urlsafe(24)}
    try:
        request("initialize-superuser", credentials)
    except (URLError, OSError, ValueError):
        # A timed-out response may still have committed the account.
        pass

    try:
        signed_in = bool(request("token", credentials).get("access"))
    except (URLError, OSError, ValueError):
        signed_in = False
    if signed_in:
        print(f"Streamdesk Lite initial login: admin / {credentials['password']}", flush=True)
    else:
        print("Streamdesk Lite: automatic admin setup could not be confirmed. Check the setup page.", flush=True)


if __name__ == "__main__":
    initialize()

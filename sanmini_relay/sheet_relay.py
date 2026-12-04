#!/usr/bin/env python3
"""sheet_relay — read the client's KOL sheet with a READ-ONLY Google token
and push its "Content Status" rows to KOL Watch (/api/dca_rows) for the
daily content-status report. Runs on sanmini from cron.

Why: on 23 Nov 2026 the client closed "anyone with the link" on
1O6ls0VtoCxZHlIEsZ6J9FqJSSUuQjaPcKV_FZ6QkGgM, so KOL Watch's logged-out
download answers 401. San's account can still open it. San: don't change
the sheet's sharing, never make anything public.

The token can only READ Google Sheets (scope spreadsheets.readonly): no
Gmail, no Drive, no writing, no admin. Revoke it any time at
myaccount.google.com/permissions.

    python3 sheet_relay.py auth --client ~/Downloads/client_secret_XXX.json [--copy-to sanmini]
        On a Mac with a browser. Opens Google's "Allow" page; San allows it
        once. Saves ~/.kolwatch/sheet_relay_token.json (0600) and, with
        --copy-to, copies it to that host.
    python3 sheet_relay.py check      read the tab, print size + header (no push)
    python3 sheet_relay.py run [--dry] [--jitter MIN]
        Read the tab and POST it to KOL Watch.

Config ~/.kolwatch/sheet_relay.json:
    {"api": "https://kol-watch-production.up.railway.app",
     "key": "<a KOLWATCH_API_KEYS key>",
     "sheet_id": "1O6ls0VtoCxZHlIEsZ6J9FqJSSUuQjaPcKV_FZ6QkGgM",
     "tab": "Content Status"}
"""
import argparse
import base64
import hashlib
import http.server
import json
import os
import random
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~")
CONF = os.path.join(HOME, ".kolwatch", "sheet_relay.json")
TOKEN = os.path.join(HOME, ".kolwatch", "sheet_relay_token.json")
SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
RANGE_COLS = "A:CZ"     # wide enough for the header to move right a lot
MAX_CELL = 500          # KOL Watch trims to this anyway
TH = timezone(timedelta(hours=7))


def log(*a):
    print(datetime.now(TH).strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def _write_private(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _post_form(url, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/x-www-form-urlencoded"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=30).read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            err = json.loads(body)
            msg = err.get("error_description") or err.get("error") or body
            code = err.get("error", "")
        except ValueError:
            msg, code = body[:300], ""
        raise RuntimeError(f"{code or e.code}: {msg}") from None


# ---------------------------------------------------------------- auth
def cmd_auth(args):
    with open(os.path.expanduser(args.client)) as f:
        c = json.load(f)
    c = c.get("installed") or c.get("web") or c
    client_id, client_secret = c["client_id"], c.get("client_secret", "")

    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in q or "error" in q:
                got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = ("เรียบร้อย ปิดแท็บนี้ได้เลย" if "code" in got
                   else f"ไม่สำเร็จ: {got.get('error', '?')}")
            self.wfile.write(f"<p style='font:18px sans-serif'>{msg}</p>".encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://127.0.0.1:{srv.server_port}"
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect,
        "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent",
        "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256"})
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("Opening Google's Allow page (if it doesn't open, paste this):\n" + url)
    if not os.environ.get("SHEET_RELAY_NO_BROWSER"):
        webbrowser.open(url)
    t0 = time.time()
    while not got and time.time() - t0 < 600:
        time.sleep(0.5)
    srv.shutdown()
    if got.get("state") != state or "code" not in got:
        raise SystemExit(f"not allowed: {got.get('error') or 'timed out / state mismatch'}")
    tok = _post_form(TOKEN_URL, {
        "client_id": client_id, "client_secret": client_secret,
        "code": got["code"], "code_verifier": verifier,
        "grant_type": "authorization_code", "redirect_uri": redirect})
    if not tok.get("refresh_token"):
        raise SystemExit("Google gave no refresh token — remove the app at "
                         "myaccount.google.com/permissions and run auth again")
    if SCOPE not in (tok.get("scope") or "").split():
        raise SystemExit(f"unexpected scope: {tok.get('scope')}")
    _write_private(TOKEN, {"client_id": client_id, "client_secret": client_secret,
                           "refresh_token": tok["refresh_token"], "scope": SCOPE,
                           "created": datetime.now(TH).isoformat()})
    print(f"saved {TOKEN} (read-only Sheets)")
    if args.copy_to:
        h = args.copy_to
        subprocess.run(["ssh", h, "mkdir -p ~/.kolwatch && chmod 700 ~/.kolwatch"], check=True)
        subprocess.run(["scp", "-q", TOKEN, f"{h}:.kolwatch/sheet_relay_token.json"], check=True)
        subprocess.run(["ssh", h, "chmod 600 ~/.kolwatch/sheet_relay_token.json"], check=True)
        print(f"copied to {h}:~/.kolwatch/sheet_relay_token.json")


# ---------------------------------------------------------------- reading
def access_token():
    with open(TOKEN) as f:
        t = json.load(f)
    r = _post_form(TOKEN_URL, {"client_id": t["client_id"],
                               "client_secret": t.get("client_secret", ""),
                               "refresh_token": t["refresh_token"],
                               "grant_type": "refresh_token"})
    return r["access_token"]


def read_tab(sheet_id, tab):
    rng = urllib.parse.quote(f"'{tab}'!{RANGE_COLS}", safe="")
    url = (f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{rng}"
           "?majorDimension=ROWS&valueRenderOption=FORMATTED_VALUE")
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + access_token()})
    try:
        data = json.loads(urllib.request.urlopen(req, timeout=60).read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            msg = json.loads(body)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            msg = body[:300]
        raise RuntimeError(f"Sheets API {e.code}: {msg}") from None
    rows = data.get("values") or []
    return [[str(v)[:MAX_CELL] for v in r] for r in rows]


def load_conf():
    with open(CONF, encoding="utf-8") as f:
        c = json.load(f)
    for k in ("api", "key", "sheet_id"):
        if not c.get(k):
            raise SystemExit(f"{CONF}: {k} is required")
    c.setdefault("tab", "Content Status")
    return c


def push(conf, body):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        conf["api"].rstrip("/") + "/api/dca_rows", data=data, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + conf["key"]})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=60).read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"KOL Watch {e.code}: {e.read()[:300]!r}") from None


def cmd_check(args):
    conf = load_conf()
    rows = read_tab(conf["sheet_id"], conf["tab"])
    print(f"{len(rows)} rows · widest {max((len(r) for r in rows), default=0)} cols · "
          f"{len(json.dumps(rows, ensure_ascii=False)) // 1024} KB")
    if len(rows) > 1:
        print("header:", [(i, h) for i, h in enumerate(rows[1]) if h][:60])


def cmd_run(args):
    if args.jitter:
        time.sleep(random.uniform(0, args.jitter * 60))
    conf = load_conf()
    try:
        rows = read_tab(conf["sheet_id"], conf["tab"])
    except Exception as e:
        log("read failed:", e)
        if not args.dry:
            try:
                push(conf, {"sheet_id": conf["sheet_id"], "tab": conf["tab"],
                            "ok": False, "error": str(e)[:300]})
            except Exception as e2:
                log("could not report the error either:", e2)
        sys.exit(1)
    log(f"read {len(rows)} rows")
    if args.dry:
        return
    r = push(conf, {"sheet_id": conf["sheet_id"], "tab": conf["tab"], "ok": True,
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "rows": rows})
    log("pushed:", r)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("auth")
    a.add_argument("--client", required=True, help="OAuth client JSON (Desktop app)")
    a.add_argument("--copy-to", help="ssh host to copy the token to, e.g. sanmini")
    sub.add_parser("check")
    r = sub.add_parser("run")
    r.add_argument("--dry", action="store_true")
    r.add_argument("--jitter", type=float, default=0, help="random wait, minutes")
    args = ap.parse_args()
    {"auth": cmd_auth, "check": cmd_check, "run": cmd_run}[args.cmd](args)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise the disposable appliance's real Dex, PAM and console session."""

import http.client
import http.cookiejar
import json
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from uuid import UUID, uuid4

from smoke_status import STREAM, snapshot, wait_closed


class LoginForm(HTMLParser):
    action = None
    csrf = None

    def handle_starttag(self, tag, fields):
        values = dict(fields)
        if tag == "form" and values.get("method", "").lower() == "post":
            self.action = values["action"]
        elif tag == "input" and values.get("name") == "csrf":
            self.csrf = values["value"]



def endpoint_name(url):
    path = urllib.parse.urlsplit(url).path
    if path in ("/", "/oidc/auth", "/oidc/approval", "/oidc/consent",
                "/oidc/callback/pam", "/oidc/callback/pam/complete",
                "/oauth2/callback", "/oauth2/start"):
        return path
    return "other endpoint"


class RedirectTrace(urllib.request.HTTPRedirectHandler):
    def __init__(self):
        self.steps = []

    def redirect_request(self, request, fp, code, message, headers, new_url):
        self.steps.append(f"{code} {endpoint_name(new_url)}")
        return super().redirect_request(request, fp, code, message, headers, new_url)



def put(browser, url, body, headers):
    """Only the dispatch timer's temporary ledger contention warrants a retry."""
    payload = json.dumps(body).encode()
    for attempt in range(6):
        request = urllib.request.Request(url, method="PUT", data=payload, headers=headers)
        try:
            with browser.open(request, timeout=10) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            if error.code != 409 or attempt == 5 or json.load(error)["error"]["code"] != "busy":
                raise
            time.sleep(0.5)


def expect_stale(browser, url, body, headers):
    try:
        put(browser, url, body, headers)
    except urllib.error.HTTPError as error:
        if error.code != 412 or json.load(error)["error"]["code"] != "stale":
            raise
    else:
        raise SystemExit("Management accepted a stale write.")


def management(browser, cookies, host, mode):
    """Use the browser's real same-origin session, including with the controller stopped."""
    mount = "/api/v1/management/"

    def read(path, timeout=30):
        if not path.startswith(mount):
            raise SystemExit("Management discovery escaped its route.")
        request = urllib.request.Request(host + path, headers={"Accept": "application/hal+json"})
        with browser.open(request, timeout=timeout) as reply:
            return json.load(reply)

    # Type=exec can report active before the listener is accepting connections.
    for _ in range(10):
        try:
            links = read(mount, 6)["_links"]
            if read(links["rpt:health"]["href"], 6)["status"]["worker"]:
                break
        except urllib.error.HTTPError as error:
            if error.code not in (502, 503, 504):
                raise
        time.sleep(1)
    else:
        raise SystemExit("Authenticated management and its job service did not become ready.")
    if not read(links["describedby"]["href"])["paths"]:
        raise SystemExit("Empty management OpenAPI contract.")
    schedule_path = links["rpt:backup-schedule"]["href"]
    schedule = read(schedule_path)
    if schedule["configuration"]["enabled"]:
        raise SystemExit("Backups must start with scheduling disabled.")
    destination = read(links["rpt:backup-destination"]["href"])
    if destination["configuration"]["kind"] != "local" or not destination["status"]["ready"]:
        raise SystemExit("The local backup mount is unavailable.")
    operations = links["rpt:operations"]["href"]
    if not operations.startswith(mount):
        raise SystemExit("Management operations escaped their route.")
    saved = Path.home() / "smoke-backup"
    result = Path.home() / "smoke-receipt"
    token = next(cookie.value for cookie in cookies if cookie.name == "__Host-rpt-csrf")
    body = {"configuration": {"submitted": True, "action": {"action": "create_backup"}}}
    headers = {"Content-Type": "application/hal+json", "Origin": host}
    create = {**headers, "If-None-Match": "*"}
    if mode == "submit":
        template = read(operations)["_links"]["rpt:request"]["href"]
        path = template.replace("{request}", str(uuid4()))
        if not path.startswith(operations):
            raise SystemExit("Unexpected management operation template.")
        try:
            put(browser, host + path, body, create)
        except urllib.error.HTTPError as error:
            if error.code != 403:
                raise
        else:
            raise SystemExit("Management accepted a submission without its CSRF token.")
        create["X-CSRF-Token"] = token
        for expected in (202, 200):
            status, reply = put(browser, host + path, body, create)
            if (status != expected or reply["_links"]["self"]["href"] != path or
                    reply["configuration"] != body["configuration"] or
                    (expected == 202 and reply["receipt"]["state"] != "queued")):
                raise SystemExit("A backup submission did not return the admitted operation.")
        expect_stale(browser, host + schedule_path, {"configuration": schedule["configuration"]},
                     {**headers, "If-Match": '"stale"', "X-CSRF-Token": token})
        if read(schedule_path) != schedule:
            raise SystemExit("A stale write changed the backup schedule.")
        saved.write_text(path, encoding="ascii")
    elif mode in ("receipt", "offline"):
        path = saved.read_text(encoding="ascii")
        boot, request = path.removeprefix(operations).strip("/").split("/")
        if path != f"{operations}{UUID(boot)}/{UUID(request)}/":
            raise SystemExit("Invalid management receipt path.")
        if read(operations)["boot_id"] == boot:
            raise SystemExit("The management service did not restart.")
        for _ in range(60):
            receipt = read(path)["receipt"]
            if receipt["state"] not in ("queued", "running"):
                break
            time.sleep(1)
        if receipt["state"] != "succeeded" or not receipt["result"]["backup_id"]:
            raise SystemExit("The admitted backup did not reconcile after restart.")
        if mode == "receipt":
            result.write_text(json.dumps(receipt), encoding="ascii")
            return
        create["X-CSRF-Token"] = token
        expect_stale(browser, host + path, {"configuration": {"submitted": False}}, create)
        if receipt != json.loads(result.read_text(encoding="ascii")) or read(path)["receipt"] != receipt:
            raise SystemExit("The successful backup receipt changed.")
        status, retry = put(browser, host + path, body, create)
        if status != 200 or retry["_links"]["self"]["href"] != path or retry["receipt"] != receipt:
            raise SystemExit("Offline replay did not return the same successful receipt.")


def browser_status(host, cookies, context):
    request = urllib.request.Request(host + STREAM, headers={"Origin": host})
    cookies.add_cookie_header(request)
    conn = http.client.HTTPSConnection(urllib.parse.urlsplit(host).netloc, context=context, timeout=15)
    return snapshot(conn, dict(request.header_items()))


def accounts_interruption(browser, host, cookies, context):
    """Use the same authenticated browser before, during and after account loss."""
    request = urllib.request.Request(host + "/api/v1/health/", headers={"Accept": "application/hal+json"})

    def revision():
        with browser.open(request, timeout=15) as reply:
            return UUID(json.load(reply)["status"]["active_revision"])

    before = revision()
    with browser_status(host, cookies, context) as (boot, reader):
        try:
            subprocess.run(["sudo", "systemctl", "stop", "rpt-advanced-accounts.service"], check=True)
            wait_closed(reader)
            try:
                revision()
            except urllib.error.HTTPError as error:
                if error.code not in (401, 403, 503) or str(before).encode() in error.read():
                    raise
            else:
                raise SystemExit("An existing browser session retained access during account loss.")
        finally:
            subprocess.run(["sudo", "systemctl", "start", "rpt-advanced-accounts.service"], check=True)
    for _ in range(20):
        try:
            if revision() != before:
                raise SystemExit("The station revision changed during account restart.")
            with browser_status(host, cookies, context) as (resumed, _):
                if resumed != boot:
                    raise SystemExit("The station boot changed during account restart.")
            return
        except urllib.error.HTTPError as error:
            if error.code != 503:
                raise
            time.sleep(1)
    raise SystemExit("Authenticated access did not recover after account restart.")


def main():
    host = f"https://{sys.argv[1]}"
    password_path = Path(sys.argv[2])
    try:
        password = password_path.read_text(encoding="ascii").strip()
    finally:
        password_path.unlink()
    context = ssl.create_default_context(cafile="/etc/rpt_advanced/appliance-ca.pem")
    redirects = RedirectTrace()
    cookies = http.cookiejar.CookieJar()
    browser = urllib.request.build_opener(
        redirects,
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=context),
        urllib.request.HTTPCookieProcessor(cookies),
    )
    with browser.open(host + "/oauth2/start?rd=%2F", timeout=30) as page:
        form = LoginForm()
        form.feed(page.read(65536).decode())
    if not form.action or not form.action.startswith("/oidc/callback/pam?") or not form.csrf:
        raise SystemExit("The appliance did not offer its Linux sign-in form.")
    fields = urllib.parse.urlencode({"username": "rpt-smoke", "password": password, "csrf": form.csrf})
    request = urllib.request.Request(
        host + form.action, data=fields.encode(),
        headers={"Origin": host, "Content-Type": "application/x-www-form-urlencoded"},
    )
    with browser.open(request, timeout=30) as signed_in:
        destination, status = signed_in.geturl(), signed_in.status
    if destination.split("?", 1)[0] in (host + "/oidc/approval", host + "/oidc/consent"):
        raise SystemExit("Linux sign-in unexpectedly required a second consent action.")
    if destination.rstrip("/") != host:
        raise SystemExit(
            f"Linux sign-in stopped at {endpoint_name(destination)} (HTTP {status}). "
            f"Redirects: {', '.join(redirects.steps)}"
        )
    mode = sys.argv[3]
    management(browser, cookies, host, mode)
    if mode == "offline":
        return
    request = urllib.request.Request(host + "/api/v1/", headers={"Accept": "application/hal+json"})
    with browser.open(request, timeout=30) as reply:
        api = json.load(reply)
    if "rpt:access-users" not in api.get("_links", {}):
        raise SystemExit("The signed-in Linux owner did not receive its controller authority.")
    if mode == "accounts":
        accounts_interruption(browser, host, cookies, context)


if __name__ == "__main__":
    main()

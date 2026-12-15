#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise the disposable appliance's real Dex, PAM and console session."""

import http.cookiejar
import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from uuid import UUID, uuid4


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



def management(browser, cookies, host, mode):
    """Use the browser's real same-origin session, including with the controller stopped."""
    mount = "/api/v1/management/"

    def read(path):
        if not path.startswith(mount):
            raise SystemExit("Management discovery escaped its route.")
        request = urllib.request.Request(host + path, headers={"Accept": "application/hal+json"})
        with browser.open(request, timeout=30) as reply:
            return json.load(reply)

    links = read(mount)["_links"]
    if not read(links["rpt:health"]["href"])["status"]["worker"]:
        raise SystemExit("Management job service is unavailable.")
    if not read(links["describedby"]["href"])["paths"]:
        raise SystemExit("Empty management OpenAPI contract.")
    if read(links["rpt:backup-schedule"]["href"])["configuration"]["enabled"]:
        raise SystemExit("Backups must start with scheduling disabled.")
    destination = read(links["rpt:backup-destination"]["href"])
    if destination["configuration"]["kind"] != "local" or not destination["status"]["ready"]:
        raise SystemExit("The local backup mount is unavailable.")
    operations = links["rpt:operations"]["href"]
    saved = Path.home() / "smoke-backup"
    if mode == "submit":
        template = read(operations)["_links"]["rpt:request"]["href"]
        path = template.replace("{request}", str(uuid4()))
        if not path.startswith(operations):
            raise SystemExit("Unexpected management operation template.")
        token = next(cookie.value for cookie in cookies if cookie.name == "__Host-rpt-csrf")
        body = json.dumps({"configuration": {"submitted": True, "action": {"action": "create_backup"}}})
        headers = {"Content-Type": "application/hal+json", "If-None-Match": "*", "Origin": host}

        def put():
            request = urllib.request.Request(host + path, method="PUT", data=body.encode(), headers=headers)
            with browser.open(request, timeout=30) as response:
                return response.status, json.load(response)["_links"]["self"]["href"]

        try:
            put()
        except urllib.error.HTTPError as error:
            if error.code != 403:
                raise
        else:
            raise SystemExit("Management accepted a submission without its CSRF token.")
        headers["X-CSRF-Token"] = token
        if put() != (202, path) or put() != (200, path):
            raise SystemExit("A repeated backup submission did not return the admitted operation.")
        saved.write_text(path, encoding="ascii")
    elif mode in ("receipt", "offline"):
        path = saved.read_text(encoding="ascii")
        boot, request = path.removeprefix(operations).strip("/").split("/")
        if path != f"{operations}{UUID(boot)}/{UUID(request)}/":
            raise SystemExit("Invalid management receipt path.")
        for _ in range(60):
            receipt = read(path)["receipt"]["state"]
            if receipt not in ("queued", "running"):
                break
            time.sleep(1)
        if receipt != "succeeded":
            raise SystemExit("The admitted backup did not reconcile after restart.")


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


if __name__ == "__main__":
    main()

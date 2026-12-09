#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise the disposable appliance's real Dex, PAM and console session."""

import http.cookiejar
import json
import ssl
import sys
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path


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



def main():
    host = f"https://{sys.argv[1]}"
    password_path = Path(sys.argv[2])
    try:
        password = password_path.read_text(encoding="ascii").strip()
    finally:
        password_path.unlink()
    context = ssl.create_default_context(cafile="/etc/rpt_advanced/appliance-ca.pem")
    redirects = RedirectTrace()
    browser = urllib.request.build_opener(
        redirects,
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=context),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
    )
    with browser.open(host + "/oauth2/start?rd=%2F", timeout=10) as page:
        form = LoginForm()
        form.feed(page.read(65536).decode())
    if not form.action or not form.action.startswith("/oidc/callback/pam?") or not form.csrf:
        raise SystemExit("The appliance did not offer its Linux sign-in form.")
    fields = urllib.parse.urlencode({"username": "rpt-smoke", "password": password, "csrf": form.csrf})
    request = urllib.request.Request(
        host + form.action, data=fields.encode(),
        headers={"Origin": host, "Content-Type": "application/x-www-form-urlencoded"},
    )
    with browser.open(request, timeout=10) as signed_in:
        if signed_in.geturl().rstrip("/") != host:
            endpoint = endpoint_name(signed_in.geturl())
            body = signed_in.read(65536)
            kind = (
                "Dex consent form" if b'name="approval"' in body
                else "Linux credentials rejected" if b"Linux username or password was rejected." in body
                else "other response"
            )
            raise SystemExit(
                f"Linux sign-in stopped at {endpoint} (HTTP {signed_in.status}; {kind}). "
                f"Redirects: {', '.join(redirects.steps)}"
            )
    request = urllib.request.Request(host + "/api/v1/", headers={"Accept": "application/hal+json"})
    with browser.open(request, timeout=10) as reply:
        api = json.load(reply)
    if "rpt:access-users" not in api.get("_links", {}):
        raise SystemExit("The signed-in Linux owner did not receive its controller authority.")


if __name__ == "__main__":
    main()

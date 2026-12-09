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


def main():
    host = f"https://{sys.argv[1]}"
    password_path = Path(sys.argv[2])
    try:
        password = password_path.read_text(encoding="ascii").strip()
    finally:
        password_path.unlink()
    context = ssl.create_default_context(cafile="/etc/rpt_advanced/appliance-ca.pem")
    browser = urllib.request.build_opener(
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
            url = urllib.parse.urlsplit(signed_in.geturl())
            path = url.path
            endpoint = (
                "unexpected host" if url.hostname != sys.argv[1]
                else "Linux sign-in form" if path.startswith("/oidc/callback/pam")
                else "identity provider" if path.startswith("/oidc/")
                else "browser sign-in proxy" if path.startswith("/oauth2/")
                else "console root with extra URL fields" if path == "/"
                else "other local path"
            )
            raise SystemExit(
                f"Linux sign-in did not return to the console (HTTP {signed_in.status}, {endpoint})."
            )
    request = urllib.request.Request(host + "/api/v1/", headers={"Accept": "application/hal+json"})
    with browser.open(request, timeout=10) as reply:
        api = json.load(reply)
    if "rpt:access-users" not in api.get("_links", {}):
        raise SystemExit("The signed-in Linux owner did not receive its controller authority.")


if __name__ == "__main__":
    main()

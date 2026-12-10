#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Enroll a new appliance with the first user created by Raspberry Pi Imager."""

import grp
import json
import os
import pwd
import re
import secrets
import shutil
import ssl
import time
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

CONFIG = Path("/etc/rpt_advanced")
NGINX = Path("/etc/rpt-advanced/nginx")
STORE = Path("/var/lib/rpt-advanced/configuration")
CREDENTIALS = CONFIG / "image-credentials"
SERVICE = CONFIG / "rpt_advanced.service.json"
IDENTITY = CONFIG / "image-identity.json"
KEY_ID = "image-key-1"
CLI = CONFIG / "cli"
STORE_KEY = f"rpt-advanced.aead.{KEY_ID}"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def write(path, data, mode=0o600, group=None):
    """Publish a complete configuration file with its intended permissions."""
    with TemporaryDirectory(dir=path.parent) as temp:
        stage = Path(temp) / "new"
        stage.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        stage.chmod(mode)
        if group:
            os.chown(stage, 0, grp.getgrnam(group).gr_gid)
        with stage.open("rb") as stream:
            os.fsync(stream.fileno())
        stage.replace(path)


def put_json(path, value, **kwargs):
    write(path, json.dumps(value, indent=2) + "\n", **kwargs)


def directory(path, mode):
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(mode)


def openssl(stage, *args):
    run("openssl", *args, cwd=stage, stdout=subprocess.DEVNULL)


def switch_generation(stage):
    with TemporaryDirectory(dir=CREDENTIALS) as temp:
        link = Path(temp) / "active"
        link.symlink_to(stage.name)
        link.replace(CREDENTIALS / "active")


def certificates_due(now=None):
    now = time.time() if now is None else now
    for name in ("issuer", "frontend", "server-leaf", "proxy-leaf", "operator-leaf"):
        path = CREDENTIALS / "active" / (name + ".pem")
        issued = subprocess.check_output(
            ["openssl", "x509", "-in", path, "-noout", "-startdate"], text=True
        ).strip()
        if now >= ssl.cert_time_to_seconds(issued.partition("=")[2]) + 90 * 86400:
            return True
    return False


def make_certificates(host, *, renew=False):
    if (CREDENTIALS / "active").is_symlink() and not renew:
        return
    if not CREDENTIALS.exists():
        with TemporaryDirectory(dir=CONFIG) as temp:
            root = Path(temp) / "credentials"
            root.mkdir(mode=0o700)
            openssl(root, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-noenc", "-keyout", "root.key", "-out", "ca.pem", "-days", "3650",
                    "-subj", "/CN=RPT Advanced Root " + host, "-addext",
                    "basicConstraints=critical,CA:TRUE,pathlen:1", "-addext",
                    "keyUsage=critical,keyCertSign,cRLSign", "-addext", "subjectKeyIdentifier=hash")
            (root / "root.key").chmod(0o600)
            write(root / STORE_KEY, secrets.token_bytes(32))
            root.rename(CREDENTIALS)

    def issue(stage, name, subject, parent, key, extensions):
        (stage / "extensions").write_text(extensions, encoding="ascii")
        openssl(stage, "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-noenc", "-keyout", name + ".key", "-out", name + ".csr", "-subj", "/CN=" + subject)
        openssl(stage, "x509", "-req", "-in", name + ".csr", "-CA", parent, "-CAkey", key,
                "-set_serial", str(secrets.randbits(128) | 1), "-days", "120",
                "-extfile", "extensions", "-out", name + ".pem")
        openssl(stage, "x509", "-in", name + ".pem", "-outform", "DER", "-out", name + ".der")
        (stage / (name + ".csr")).unlink()

    with TemporaryDirectory(dir=CREDENTIALS) as temp:
        stage = Path(temp) / "generation"
        stage.mkdir(mode=0o700)
        issue(stage, "issuer", "RPT Advanced Issuer " + host,
              CREDENTIALS / "ca.pem", CREDENTIALS / "root.key",
              "basicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\n"
              "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
        for name, subject, usage, san in (
            ("frontend", host, "serverAuth", f"DNS:{host}"),
            ("server-leaf", "localhost", "serverAuth", "DNS:localhost,IP:127.0.0.1"),
            ("proxy-leaf", "rpt-advanced-nginx", "clientAuth", ""),
            ("operator-leaf", "rpt-advanced-cli", "clientAuth", ""),
        ):
            extensions = ("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                          f"extendedKeyUsage={usage}\nauthorityKeyIdentifier=keyid\n")
            if san:
                extensions += f"subjectAltName={san}\n"
            issue(stage, name, subject, "issuer.pem", "issuer.key", extensions)
            if name != "server-leaf":
                leaf = stage / (name + ".pem")
                (stage / (name + "-chain.pem")).write_bytes(leaf.read_bytes() + (stage / "issuer.pem").read_bytes())
        openssl(stage, "x509", "-in", CREDENTIALS / "ca.pem", "-outform", "DER", "-out", "client-ca.der")
        openssl(stage, "pkcs8", "-topk8", "-nocrypt", "-in", "server-leaf.key", "-outform", "DER",
                "-out", "server-key.der")
        for name in ("extensions", "issuer.key", "server-leaf.key"):
            (stage / name).unlink()
        for name, purpose in (("frontend", "sslserver"), ("server-leaf", "sslserver"),
                              ("proxy-leaf", "sslclient"), ("operator-leaf", "sslclient")):
            openssl(stage, "verify", "-CAfile", CREDENTIALS / "ca.pem", "-untrusted", "issuer.pem",
                    "-purpose", purpose, name + ".pem")
        published = CREDENTIALS / ("generation-" + uuid4().hex)
        stage.rename(published)
        switch_generation(published)


def enroll_store(identity):
    if not STORE.exists():
        directory(STORE, 0o700)
    owner = pwd.getpwnam("rpt-advanced")
    os.chown(STORE, owner.pw_uid, owner.pw_gid)
    run("systemd-run", "--quiet", "--wait", "--pipe", "--collect",
        "-p", "User=rpt-advanced", "-p", "UMask=0077",
        "-p", f"LoadCredential={STORE_KEY}:{CREDENTIALS / STORE_KEY}", "--",
        "/usr/bin/rpt-advanced-store", "init", STORE, identity, KEY_ID)


def management_ip():
    # Query the routing table without contacting a remote host.
    route = subprocess.run(
        ["ip", "-j", "-4", "route", "get", "1.1.1.1"],
        capture_output=True, text=True, check=False,
    )
    return json.loads(route.stdout)[0].get("prefsrc") if route.returncode == 0 else None


def link_credential(destination, source):
    with TemporaryDirectory(dir=destination.parent) as temp:
        link = Path(temp) / "credential"
        link.symlink_to(source)
        link.replace(destination)


def configure_controller(identity, host, owner):
    origin = "https://" + host
    document = {
        "store_path": str(STORE),
        "store_uuid": identity,
        "write_key_id": KEY_ID,
        "listen": "127.0.0.1:8443",
        "authorities": ["localhost:8443"],
        "origins": [origin],
        "server_chain": ["server-leaf", "issuer"],
        "server_key": "server-key",
        "client_issuers": ["client-ca"],
        "clients": [
            {"identity": "operator-cli", "leaf_certificate": "operator-leaf"},
            {"identity": "console-proxy", "leaf_certificate": "proxy-leaf",
             "browser_principal_proxy": True},
        ],
        "access": {
            "account_socket": "/run/rpt-advanced-accounts/admin.sock",
            "issuer": origin + "/oidc",
        },
    }
    address = management_ip()
    if address:
        document["webrtc_bind_address"] = address
    directory(CLI, 0o700)
    for source, dest in (("ca.pem", "server-ca.pem"), ("active/operator-leaf-chain.pem", "client.pem"),
                         ("active/operator-leaf.key", "client.key")):
        link_credential(CLI / dest, CREDENTIALS / source)

    dropin = Path("/etc/systemd/system/rpt-advanced.service.d")
    directory(dropin, 0o755)
    imports = [
        f"LoadCredential=rpt-advanced.tls.{name}:{CREDENTIALS / 'active' / (name + '.der')}"
        for name in ("server-leaf", "issuer", "server-key", "client-ca", "operator-leaf", "proxy-leaf")
    ]
    imports.append(f"LoadCredential={STORE_KEY}:{CREDENTIALS / STORE_KEY}")
    imports.extend(f"LoadCredential=rpt-advanced.cli.{name}:{CLI / source}" for name, source in
                   (("server-ca", "server-ca.pem"), ("client-cert", "client.pem"), ("client-key", "client.key")))
    write(dropin / "image-credentials.conf", "[Service]\n" + "\n".join(imports) + "\n", 0o644)
    write(CONFIG / "accounts.env", f"RPT_ADVANCED_ACCOUNT_OWNERS={owner}\nRPT_ADVANCED_PAM_CALLER=rpt-console-proxy\n")
    put_json(SERVICE, document, mode=0o640, group="rpt-advanced")


def configure_console(host):
    origin = "https://" + host
    directory(NGINX, 0o755)
    for source, dest in (("active/frontend-chain.pem", "frontend.pem"), ("active/frontend.key", "frontend.key"),
                         ("active/proxy-leaf-chain.pem", "management-client.pem"),
                         ("active/proxy-leaf.key", "management-client.key"), ("ca.pem", "management-ca.pem")):
        link_credential(NGINX / dest, CREDENTIALS / source)
    write(CONFIG / "appliance-ca.pem", (CREDENTIALS / "ca.pem").read_bytes(), 0o644)
    client_secret = secrets.token_urlsafe(32)
    put_json(CONFIG / "dex.json", {
        "issuer": origin + "/oidc",
        "storage": {"type": "sqlite3", "config": {"file": "/var/lib/rpt-advanced-dex/dex.db"}},
        "web": {"http": "127.0.0.1:5556"},
        "frontend": {"dir": "/usr/local/share/rpt-advanced-dex/web"},
        "oauth2": {"skipApprovalScreen": True},
        "enablePasswordDB": False,
        "staticClients": [{"id": "rpt-advanced-console", "secret": client_secret,
                           "name": "RPT Advanced", "redirectURIs": [origin + "/oauth2/callback"]}],
        "connectors": [{"type": "authproxy", "id": "pam", "name": "Linux account", "config": {}}],
    }, mode=0o640, group="rpt-advanced-dex")

    # This table is rendered from a validated hostname and newly generated secrets.
    config = {
        "provider": "oidc",
        "oidc_issuer_url": origin + "/oidc",
        "client_id": "rpt-advanced-console",
        "client_secret": client_secret,
        "redirect_url": origin + "/oauth2/callback",
        # oauth2-proxy treats user_id_claim as the deprecated email-claim option.
        "oidc_email_claim": "email",
        # Dex signs the account identity in its ID token. Roles live in the controller,
        # not in optional UserInfo claims; do not fetch them through the stripped-header route.
        "skip_claims_from_profile_url": True,
        "insecure_oidc_skip_nonce": False,
        "code_challenge_method": "S256",
        "provider_ca_files": [str(CONFIG / "appliance-ca.pem")],
        "email_domains": ["rpt-advanced.invalid"],
        "http_address": "127.0.0.1:4180",
        "reverse_proxy": True,
        "set_xauthrequest": True,
        "upstreams": ["static://404"],
        "cookie_name": "__Host-rpt-advanced-oidc",
        "cookie_secret": secrets.token_urlsafe(32),
        "cookie_secure": True,
        "cookie_httponly": True,
        "cookie_samesite": "lax",
        "skip_provider_button": True,
        # OAuth2 Proxy defaults to force, overriding Dex skipApprovalScreen.
        "approval_prompt": "auto",
        "request_logging": False,
        "auth_logging": False,
        "standard_logging": False,
    }
    toml = "".join(f"{key} = {json.dumps(value)}\n" for key, value in config.items())
    write(CONFIG / "oauth2-proxy.cfg", toml, 0o640, "rpt-advanced-oauth")
    hosts = Path("/etc/hosts")
    content = hosts.read_text(encoding="utf-8")
    if host not in content.split():
        write(hosts, content.rstrip() + f"\n127.0.0.1 {host}\n", 0o644)
    template = Path("/usr/local/share/rpt-advanced-image/https.conf").read_text(encoding="utf-8")
    write(Path("/etc/nginx/sites-enabled/rpt-advanced.conf"), template.replace("@BROWSER_HOST@", host), 0o644)
    run("nginx", "-t")


def main():
    os.umask(0o077)
    # Existing administered installations never go through this image enrolment.
    completed = CONFIG / "image-provisioned"
    if completed.exists() or (SERVICE.exists() and not IDENTITY.exists()):
        return
    try:
        user = pwd.getpwuid(1000)
    except KeyError:
        print("Create the first Linux account with Raspberry Pi Imager or at the local console.")
        return
    owner = user.pw_name
    if Path(user.pw_shell).name in {"nologin", "false"} or subprocess.check_output(
        ["passwd", "-S", owner], text=True
    ).split()[1] != "P":
        print("Choose a Linux user and password in Raspberry Pi Imager before appliance enrollment.")
        return
    hostname = Path("/etc/hostname").read_text(encoding="ascii").strip().lower()
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", owner):
        raise SystemExit("The first Linux username cannot be used for appliance enrolment.")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", hostname):
        raise SystemExit("Set a valid DNS hostname before provisioning the appliance.")
    host = hostname + ".local"
    directory(CONFIG, 0o755)
    if not IDENTITY.exists():
        put_json(IDENTITY, {"id": str(uuid4()), "host": host})
    identity = json.loads(IDENTITY.read_text(encoding="utf-8"))
    if identity["host"] != host:
        raise SystemExit("Finish appliance provisioning with its original configured hostname.")
    # systemd creates these directories in service mode. The store must exist before
    # the guarded controller service starts.
    directory(STORE.parent, 0o700)
    controller = pwd.getpwnam("rpt-advanced")
    os.chown(STORE.parent, controller.pw_uid, controller.pw_gid)
    make_certificates(host)
    enroll_store(identity["id"])
    configure_console(host)
    configure_controller(identity["id"], host, owner)
    run("systemctl", "daemon-reload")
    write(completed, "")


def renew_certificates(force=False):
    os.umask(0o077)
    active = CREDENTIALS / "active"
    if not (CONFIG / "image-provisioned").is_file() or not active.is_symlink():
        return
    if not force and not certificates_due():
        return
    host = json.loads(IDENTITY.read_text(encoding="utf-8"))["host"]
    previous = active.resolve()
    make_certificates(host, renew=True)
    replacement = active.resolve()
    try:
        run("nginx", "-t")
        run("systemctl", "restart", "rpt-advanced.service")
        run("systemctl", "reload", "nginx.service")
    except subprocess.CalledProcessError:
        switch_generation(previous)
        try:
            run("systemctl", "restart", "rpt-advanced.service")
            run("systemctl", "reload", "nginx.service")
        finally:
            shutil.rmtree(replacement)
        raise
    shutil.rmtree(previous)


if __name__ == "__main__":
    if sys.argv[1:] in (["renew"], ["renew", "--force"]):
        renew_certificates(force="--force" in sys.argv[1:])
    elif len(sys.argv) == 1:
        main()
    else:
        raise SystemExit("Usage: provision.py [renew [--force]]")

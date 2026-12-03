#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Enroll a new appliance with the first user created by Raspberry Pi Imager."""

import grp
import json
import os
import pwd
import re
import secrets
import subprocess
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


def make_certificates(host):
    if CREDENTIALS.is_dir():
        return
    with TemporaryDirectory(dir=CONFIG) as temp:
        stage = Path(temp) / "credentials"
        stage.mkdir(mode=0o700)
        def openssl(*args):
            run("openssl", *args, cwd=stage, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-noenc", "-keyout", "ca.key", "-out", "ca.pem", "-days", "3650",
                "-subj", "/CN=RPT Advanced Appliance", "-addext",
                "basicConstraints=critical,CA:TRUE,pathlen:0", "-addext",
                "keyUsage=critical,keyCertSign,cRLSign")
        for name, subject, usage, san in (
            ("frontend", host, "serverAuth", f"DNS:{host}"),
            ("server-leaf", "localhost", "serverAuth", "DNS:localhost,IP:127.0.0.1"),
            ("proxy-leaf", "rpt-advanced-nginx", "clientAuth", ""),
            ("operator-leaf", "rpt-advanced-cli", "clientAuth", ""),
        ):
            extensions = f"basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage={usage}\n"
            if san:
                extensions += f"subjectAltName={san}\n"
            (stage / "extensions").write_text(extensions, encoding="ascii")
            openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-noenc", "-keyout", name + ".key", "-out", name + ".csr", "-subj", "/CN=" + subject)
            openssl("x509", "-req", "-in", name + ".csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                    "-set_serial", str(secrets.randbits(128) | 1), "-days", "825",
                    "-extfile", "extensions", "-out", name + ".pem")
            openssl("x509", "-in", name + ".pem", "-outform", "DER", "-out", name + ".der")
            (stage / (name + ".csr")).unlink()
        openssl("x509", "-in", "ca.pem", "-outform", "DER", "-out", "client-ca.der")
        openssl("pkcs8", "-topk8", "-nocrypt", "-in", "server-leaf.key", "-outform", "DER",
                "-out", "server-key.der")
        for name in ("ca.key", "extensions", "server-leaf.key"):
            (stage / name).unlink()
        (stage / STORE_KEY).write_bytes(secrets.token_bytes(32))
        stage.rename(CREDENTIALS)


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


def configure_controller(identity, host, owner):
    origin = "https://" + host
    document = {
        "store_path": str(STORE),
        "store_uuid": identity,
        "write_key_id": KEY_ID,
        "listen": "127.0.0.1:8443",
        "authorities": ["localhost:8443"],
        "origins": [origin],
        "server_chain": ["server-leaf"],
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
    for source, dest in (("ca.pem", "server-ca.pem"), ("operator-leaf.pem", "client.pem"),
                         ("operator-leaf.key", "client.key")):
        write(CLI / dest, (CREDENTIALS / source).read_bytes())

    dropin = Path("/etc/systemd/system/rpt-advanced.service.d")
    directory(dropin, 0o755)
    imports = [
        f"LoadCredential=rpt-advanced.tls.{name}:{CREDENTIALS / (name + '.der')}"
        for name in ("server-leaf", "server-key", "client-ca", "operator-leaf", "proxy-leaf")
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
    for source, dest in (("frontend.pem", "frontend.pem"), ("frontend.key", "frontend.key"),
                         ("proxy-leaf.pem", "management-client.pem"),
                         ("proxy-leaf.key", "management-client.key"), ("ca.pem", "management-ca.pem")):
        write(NGINX / dest, (CREDENTIALS / source).read_bytes())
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
        "user_id_claim": "sub",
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


if __name__ == "__main__":
    main()

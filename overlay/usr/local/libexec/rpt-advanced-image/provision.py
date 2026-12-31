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
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

CONFIG = Path("/etc/rpt_advanced")
SYSTEMD = Path("/etc/systemd/system")
MANAGEMENT = Path("/etc/rpt-advanced-management")
RECOVERY_HOLD = Path("/boot/firmware/rpt-advanced-recovery")
WATCHDOG = "/usr/libexec/rpt-advanced-watchdog/pki.py"
STORE = Path("/var/lib/rpt-advanced/configuration")
CREDENTIALS = CONFIG / "image-credentials"
SERVICE = CONFIG / "rpt_advanced.service.json"
IDENTITY = CONFIG / "image-identity.json"
KEY_ID = "image-key-1"
CLI = CONFIG / "cli"
BACKUP_KEY = "rpt-advanced.backup-key"
STORE_PREFIX = "rpt-advanced.aead."
PROBE = {"identity": "appliance-management-probe", "leaf_certificate": "probe-leaf"}
CLIENTS = [
    {"identity": "operator-cli", "leaf_certificate": "operator-leaf"},
    PROBE,
    {"identity": "console-proxy", "leaf_certificate": "proxy-leaf",
     "browser_principal_proxy": True},
]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def write(path, data, mode=0o600, group=None, *, create_only=False):
    """Publish a complete configuration file with its intended permissions."""
    with TemporaryDirectory(dir=path.parent) as temp:
        stage = Path(temp) / "new"
        stage.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        stage.chmod(mode)
        if group:
            os.chown(stage, 0, grp.getgrnam(group).gr_gid)
        with stage.open("rb") as stream:
            os.fsync(stream.fileno())
        if create_only:
            os.link(stage, path)
        else:
            stage.replace(path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def put_json(path, value, **kwargs):
    write(path, json.dumps(value, indent=2) + "\n", **kwargs)


def directory(path, mode):
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(mode)


def valid_key_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value)


def recovery():
    """Accept the management helper's completed, authenticated recovery staging area."""
    staged = CONFIG / "recovered-store"
    if not staged.exists():
        return None
    record = json.loads((staged / "store.json").read_text(encoding="utf-8"))
    if not valid_key_id(record["write_key_id"]) or str(UUID(record["store_uuid"])) != record["store_uuid"]:
        raise ValueError("invalid recovery identity")
    return record


def check_key(path):
    info = path.lstat()
    if (path.is_symlink() or not path.is_file() or info.st_size != 32 or
            info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ValueError("invalid appliance key")


def install_keys(recovered):
    """Never replace a recovered or already active key on a provisioning retry."""
    backup = CREDENTIALS / BACKUP_KEY
    if recovered is None:
        if not backup.exists() and not backup.is_symlink():
            write(backup, secrets.token_bytes(32))
        check_key(backup)
        return
    staged = CONFIG / "recovered-store"
    names = {entry.name for entry in staged.iterdir()} - {"store.json"}
    if not {BACKUP_KEY, STORE_PREFIX + recovered["write_key_id"]} <= names:
        raise ValueError("missing recovery key")
    for name in names:
        if name != BACKUP_KEY and not (name.startswith(STORE_PREFIX) and valid_key_id(name[len(STORE_PREFIX):])):
            raise ValueError("invalid recovery key name")
        check_key(staged / name)
        target = CREDENTIALS / name
        if target.exists() or target.is_symlink():
            check_key(target)
            if target.read_bytes() != (staged / name).read_bytes():
                raise ValueError("recovery key conflict")
    for name in names:
        if not (CREDENTIALS / name).exists():
            write(CREDENTIALS / name, (staged / name).read_bytes())


def worker_credentials():
    """Only root jobs receive the independent archive key."""
    for role in ("job@", "offline", "finish"):
        dropin = SYSTEMD / f"rpt-advanced-management-{role}.service.d"
        directory(dropin, 0o755)
        write(dropin / "20-backup-key.conf",
              f"[Service]\nLoadCredential={BACKUP_KEY}:{CREDENTIALS / BACKUP_KEY}\n", 0o644)


def enroll_store(identity, key_id):
    store_key = STORE_PREFIX + key_id
    check_key(CREDENTIALS / store_key)
    if not STORE.exists():
        directory(STORE, 0o700)
    owner = pwd.getpwnam("rpt-advanced")
    os.chown(STORE, owner.pw_uid, owner.pw_gid)
    run("systemd-run", "--quiet", "--wait", "--pipe", "--collect",
        "-p", "User=rpt-advanced", "-p", "UMask=0077",
        "-p", f"LoadCredential={store_key}:{CREDENTIALS / store_key}", "--",
        "/usr/bin/rpt-advanced-store", "init", STORE, identity, key_id)


def management_ip():
    # Query the routing table without contacting a remote host.
    route = subprocess.run(
        ["ip", "-j", "-4", "route", "get", "1.1.1.1"],
        capture_output=True, text=True, check=False,
    )
    return json.loads(route.stdout)[0].get("prefsrc") if route.returncode == 0 else None


def configure_controller(identity, host, owner, key_id):
    origin = "https://" + host
    document = {
        "store_path": str(STORE),
        "store_uuid": identity,
        "write_key_id": key_id,
        "listen": "127.0.0.1:8443",
        "authorities": ["localhost:8443"],
        "origins": [origin],
        "server_chain": ["server-leaf", "issuer"],
        "server_key": "server-key",
        "client_issuers": ["client-ca"],
        "refresh_client_pins": True,
        "clients": CLIENTS,
        "access": {
            "account_socket": "/run/rpt-advanced-accounts/admin.sock",
            "issuer": origin + "/oidc",
        },
    }
    address = management_ip()
    if address:
        document["webrtc_bind_address"] = address
    controller_credentials(sorted(path.name for path in CREDENTIALS.glob(STORE_PREFIX + "*")))
    write(CONFIG / "accounts.env", f"RPT_ADVANCED_ACCOUNT_OWNERS={owner}\n"
          "RPT_ADVANCED_PAM_CALLER=rpt-console-proxy\n"
          f"RPT_ADVANCED_MANAGEMENT_ISSUER={origin}/oidc\n")
    put_json(SERVICE, document, mode=0o640, group="rpt-advanced")


def enable_station_channels():
    """Allow management to probe and recover the station while HTTPS is down."""
    directory(MANAGEMENT, 0o700)
    for marker in ("station-probe", "station-recovery"):
        write(MANAGEMENT / marker, "")


def controller_credentials(keys):
    tls = [
        f"LoadCredential=rpt-advanced.tls.{name}:{CREDENTIALS / 'active' / (name + '.der')}"
        for name in ("client-ca", "operator-leaf", "proxy-leaf", "probe-leaf")
    ]
    api = tls + [
        f"LoadCredential=rpt-advanced.tls.{name}:{CREDENTIALS / 'active' / (name + '.der')}"
        for name in ("server-leaf", "issuer", "server-key")
    ]
    station = tls.copy()
    for name in keys:
        if not name.startswith(STORE_PREFIX) or not valid_key_id(name[len(STORE_PREFIX):]):
            raise ValueError("invalid appliance key name")
        check_key(CREDENTIALS / name)
        station.append(f"LoadCredential={name}:{CREDENTIALS / name}")
    for unit, imports in (("rpt-advanced", station), ("rpt-advanced-api", api)):
        dropin = SYSTEMD / f"{unit}.service.d"
        directory(dropin, 0o755)
        write(dropin / "image-credentials.conf", "[Service]\n" + "\n".join(imports) + "\n", 0o644)


def configure_console(host):
    origin = "https://" + host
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
    # Cloud-init rebuilds /etc/hosts from this template on subsequent boots.
    for hosts in (Path("/etc/cloud/templates/hosts.debian.tmpl"), Path("/etc/hosts")):
        content = hosts.read_text(encoding="utf-8")
        if host not in content.split():
            write(hosts, content.rstrip() + f"\n127.0.0.1 {host}\n", 0o644)
    template = Path("/usr/local/share/rpt-advanced-image/https.conf").read_text(encoding="utf-8")
    write(Path("/etc/nginx/sites-enabled/rpt-advanced.conf"), template.replace("@BROWSER_HOST@", host), 0o644)
    run("nginx", "-t")


def main():
    os.umask(0o077)
    # Only the image builder arms first boot. Installing or upgrading packages
    # on an enrolled appliance cannot authorize an unattended changeover.
    completed = CONFIG / "image-provisioned"
    marker = MANAGEMENT / "first-boot"
    if (not marker.is_file() or completed.exists() or RECOVERY_HOLD.exists() or
            (SERVICE.exists() and not IDENTITY.exists())):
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
    recovered = recovery()
    key_id = recovered["write_key_id"] if recovered else KEY_ID
    if not IDENTITY.exists():
        put_json(IDENTITY, {"id": recovered["store_uuid"] if recovered else str(uuid4()), "host": host})
    identity = json.loads(IDENTITY.read_text(encoding="utf-8"))
    if recovered and identity["id"] != recovered["store_uuid"]:
        raise ValueError("recovered store identity conflict")
    if identity["host"] != host:
        raise SystemExit("Finish appliance provisioning with its original configured hostname.")
    # systemd creates these directories in service mode. The store must exist before
    # the guarded controller service starts.
    directory(STORE.parent, 0o700)
    controller = pwd.getpwnam("rpt-advanced")
    os.chown(STORE.parent, controller.pw_uid, controller.pw_gid)
    enable_station_channels()
    run("/usr/bin/python3", "-I", WATCHDOG, "bootstrap")
    install_keys(recovered)
    worker_credentials()
    enroll_store(identity["id"], key_id)
    configure_console(host)
    configure_controller(identity["id"], host, owner, key_id)
    run("systemctl", "daemon-reload")
    directory(MANAGEMENT, 0o700)
    write(MANAGEMENT / "enabled", "")
    # The early socket and timer targets may have already skipped these units.
    run("systemctl", "--no-block", "start", "rpt-advanced-management-job.socket",
        "rpt-advanced-management-tick.timer")
    write(completed, "")
    marker.unlink()


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit("Usage: provision.py")
    main()

#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Stage the first management install on a clone and verify the preserved original."""

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path
from uuid import UUID

import inputs
from inputs import read_json, require

ROOT = Path(__file__).resolve().parents[1]
PROVISION = ROOT / "overlay/usr/local/libexec/rpt-advanced-image/provision.py"
INSTALLED = Path("/usr/local/libexec/rpt-advanced-image/provision.py")
spec = importlib.util.spec_from_file_location("provision", PROVISION)
image = importlib.util.module_from_spec(spec)
spec.loader.exec_module(image)
run = image.run
CHECKPOINT = Path("/var/lib/rpt-advanced-image-apt/pre-management.json")
NGINX = Path("/etc/nginx/sites-enabled/rpt-advanced.conf")
HTTP = Path("/etc/nginx/conf.d/rpt-advanced-management-http.conf")
WATCHDOG = Path("/etc/rpt-advanced-watchdog/watchdog.json")
SERVICES = ("rpt-advanced.service", "rpt-advanced-accounts.service", "nginx.service")
SIGN_IN = ("rpt-advanced-dex.service", "rpt-advanced-oauth.service")
UNITS = (
    "rpt-advanced-management.service",
    "rpt-advanced-management-job.socket",
    "rpt-advanced-management-tick.timer",
    "rpt-advanced-management-destination.service",
    "rpt-advanced-management-finish.service",
    "rpt-advanced-watchdog-renew.timer",
)
APT = (
    "apt-get",
    "-o",
    "DPkg::Lock::Timeout=60",
    "-o",
    "Dpkg::Options::=--force-confold",
    "--no-remove",
    "--reinstall",
    "--no-install-recommends",
    "-y",
)


def helper(expected=None):
    """A successful handoff has one owner at the original absolute path."""
    binary = "/usr/bin/rpt-advanced-store"
    current = subprocess.check_output(["dpkg-query", "-S", binary], text=True).strip()
    owner = current.partition(": ")[0]
    require(
        owner in ("rpt-advanced", inputs.MANAGEMENT)
        and (expected is None or owner == expected)
        and current == f"{owner}: {binary}"
        and os.access(binary, os.X_OK),
        "unexpected store helper owner",
    )
    return owner


def versions(names):
    installed = subprocess.check_output(
        ["dpkg-query", "-W", "-f=${Package}=${Version}\n", *sorted(names)], text=True
    )
    return installed.splitlines()


def ca_digest():
    return hashlib.sha256((image.CREDENTIALS / "ca.pem").read_bytes()).hexdigest()


def key_digests():
    keys = {}
    for path in sorted(image.CREDENTIALS.glob(image.STORE_PREFIX + "*")):
        image.check_key(path)
        keys[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return keys


def active_revision():
    """Use the existing, authenticated CLI on the original installation."""
    response = run(
        "rpt-advanced-cli",
        "get",
        "rpt:health",
        capture_output=True,
        text=True,
        timeout=5,
    )
    try:
        revision = UUID(str(json.loads(response.stdout)["status"]["active_revision"]))
        if revision.int:
            return str(revision)
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError("cannot verify active revision")


def snapshot():
    """Only non-secret fingerprints go into the original media checkpoint."""
    require(
        CHECKPOINT.with_name("complete").is_file()
        and (image.CONFIG / "image-provisioned").is_file()
        and not (image.MANAGEMENT / "first-boot").exists()
        and not (image.MANAGEMENT / "enabled").exists(),
        "requires an enrolled pre-management image",
    )
    # Existing images can take the paired packages through APT without
    # enrolling management. Record that exact state on the rollback card.
    owner = helper()
    packages = set(inputs.MINIMUM)
    if owner != inputs.MANAGEMENT:
        packages.remove(inputs.MANAGEMENT)
    service = read_json(image.SERVICE)
    identity = read_json(image.IDENTITY)
    require(
        service["store_uuid"] == identity["id"]
        and service["store_path"] == str(image.STORE),
        "unexpected image store",
    )
    require(
        (image.CREDENTIALS / "root.key").is_file(), "explicit CA reenrollment required"
    )
    keys = key_digests()
    require(image.STORE_PREFIX + service["write_key_id"] in keys, "missing store key")
    return {
        "identity": identity,
        "keys": keys,
        "ca": ca_digest(),
        "helper_owner": owner,
        "versions": versions(packages),
    }


def verify_original(previous, *, stopped=False):
    revision = previous["active_revision"] if stopped else active_revision()
    require(
        previous == {**snapshot(), "active_revision": revision},
        "original revision, package, store or trust identity changed",
    )


def configure(identity, service, nginx, accounts, watchdog):
    """Extend image settings without regenerating Dex or changing site identity."""
    issuer = f"https://{identity['host']}/oidc"
    require(
        service["store_uuid"] == identity["id"]
        and service["access"]["issuer"] == issuer,
        "inconsistent image identity",
    )
    clients = service["clients"]
    reserved = [
        row
        for row in clients
        if row.get("identity") == image.PROBE["identity"]
        or row.get("leaf_certificate") == image.PROBE["leaf_certificate"]
    ]
    require(
        not reserved or reserved == [image.PROBE], "probe certificate identity conflict"
    )
    if not reserved:
        service = {**service, "clients": [*clients, image.PROBE]}
    setting = "RPT_ADVANCED_MANAGEMENT_ISSUER="
    current = [
        line for line in accounts.splitlines() if line.strip().startswith(setting)
    ]
    require(not current or current == [setting + issuer], "management issuer conflict")
    if not current:
        accounts = accounts.rstrip("\n") + "\n" + setting + issuer + "\n"
    controller = "include /usr/share/rpt-advanced/nginx/controller-server.conf;"
    management = "include /usr/share/rpt-advanced-management/nginx/server.conf;"
    require(nginx.count(controller) == 1, "unrecognized image nginx route")
    if management not in nginx:
        nginx = nginx.replace(controller, controller + "\n    " + management)
    settings = read_json(ROOT / "inputs/watchdog.json")
    units = {item["unit"]: item for item in watchdog.get("services", [])}
    units.setdefault(
        "rpt-advanced-management.service", {"unit": "rpt-advanced-management.service"}
    )
    certs = {item["name"]: item for item in watchdog.get("certificates", [])}
    for entry in settings["certificates"]:
        name = entry["name"]
        certs[name] = {**certs.get(name, {}), **entry}
    return (
        service,
        nginx,
        accounts,
        {
            **watchdog,
            "services": list(units.values()),
            "certificates": list(certs.values()),
        },
    )


def verify_cache(packages, cache=Path("/var/cache/apt/archives")):
    """Confirm APT downloaded the selected release even with another source enabled."""
    for item in packages:
        name, version = item["package"], item["version"]
        if name not in inputs.MINIMUM:
            continue
        filename = f"{name}_{version.replace(':', '%3a')}_{item['architecture']}.deb"
        path = cache / filename
        require(
            path.is_file() and not path.is_symlink(),
            f"missing cached candidate: {name}",
        )
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        require(digest == item["sha256"], f"wrong cached candidate: {name}")


def stage(manifest):
    """All candidates and downloads must be present before the first service stop."""
    run("apt-get", "-o", "APT::Update::Error-Mode=any", "update")
    pins = inputs.signed_candidates(manifest)
    run(*APT, "--simulate", "install", *pins)
    run(*APT, "--download-only", "install", *pins)
    verify_cache(manifest["packages"])
    return pins


def verify_activation(host, expected):
    """Wait for ready controller state and both management authentication gates."""
    active = image.CREDENTIALS / "active"
    ca = image.CREDENTIALS / "ca.pem"

    def request(*args):
        return run(*args, capture_output=True, text=True, timeout=3).stdout.strip()

    def status(*args):
        return request(
            "curl",
            "--disable",
            "--silent",
            "--noproxy",
            "*",
            "--cacert",
            ca,
            "--output",
            "/dev/null",
            "--write-out",
            "%{http_code}",
            "--header",
            "Accept: application/hal+json",
            *args,
        )

    for _ in range(15):
        try:
            response = request(
                "rpt-advanced-cli",
                "--url",
                "https://localhost:8443/api/v1/",
                "--ca",
                ca,
                "--cert",
                active / "probe-leaf-chain.pem",
                "--key",
                active / "probe-leaf.key",
                "get",
                "/api/v1/health/",
            )
            state = json.loads(response)["status"]
            if state["ready"] is True and state["active_revision"] == expected:
                # A trusted proxy with no principal must be refused. The
                # browser request exercises nginx and its OAuth dependency.
                proxy = status(
                    "--cert",
                    active / "appliance-proxy-leaf-chain.pem",
                    "--key",
                    active / "appliance-proxy-leaf.key",
                    "--resolve",
                    "management.rpt-advanced.invalid:8445:127.0.0.1",
                    "--header",
                    "Host: localhost:8445",
                    "https://management.rpt-advanced.invalid:8445/api/v1/management/",
                )
                browser = status(
                    "--resolve",
                    f"{host}:443:127.0.0.1",
                    f"https://{host}/api/v1/management/",
                )
                if proxy == "403" and browser == "401":
                    return
        except (KeyError, TypeError, ValueError, subprocess.SubprocessError):
            pass
        time.sleep(1)
    raise ValueError("controller, management or browser sign-in is not ready")


def migrate(manifest):
    checkpoint = read_json(CHECKPOINT)
    verify_original(checkpoint)
    accounts = image.CONFIG / "accounts.env"
    service, site, env, watch = configure(
        checkpoint["identity"],
        read_json(image.SERVICE),
        NGINX.read_text(encoding="utf-8"),
        accounts.read_text(encoding="utf-8"),
        read_json(WATCHDOG),
    )
    require(not HTTP.exists() and not HTTP.is_symlink(), "existing management ingress")
    for unit in (*SERVICES, *SIGN_IN):
        run("systemctl", "is-active", "--quiet", unit)
    pins = stage(manifest)
    # APT maintainer scripts must not restart a partially migrated listener.
    run("systemctl", "disable", "--now", "rpt-advanced-image-renew.timer")
    renewal = run(
        "systemctl",
        "show",
        "--property=ActiveState",
        "--value",
        "rpt-advanced-image-renew.service",
        capture_output=True,
        text=True,
    )
    require(renewal.stdout.strip() == "inactive", "old certificate renewal is not idle")
    run(
        "systemctl",
        "stop",
        "rpt-advanced-watchdog.timer",
        "rpt-advanced-watchdog.service",
    )
    run("systemctl", "mask", "--runtime", "--now", *SERVICES)
    verify_original(checkpoint, stopped=True)
    require(inputs.signed_candidates(manifest) == pins, "cohort changed during staging")
    verify_cache(manifest["packages"])
    run(*APT, "--no-download", "install", *pins)
    helper(inputs.MANAGEMENT)
    require(
        sorted(versions(inputs.MINIMUM)) == sorted(pins),
        "installed cohort differs from release",
    )
    run("/usr/bin/python3", "-I", image.WATCHDOG, "bootstrap")
    require(ca_digest() == checkpoint["ca"], "appliance CA changed during migration")
    require(key_digests() == checkpoint["keys"], "store keys changed during migration")
    image.install_keys(None)
    image.worker_credentials()
    image.controller_credentials(sorted(checkpoint["keys"]))
    image.put_json(image.SERVICE, service, mode=0o640, group="rpt-advanced")
    image.write(accounts, env)
    image.write(NGINX, site, 0o644)
    HTTP.symlink_to("/usr/share/rpt-advanced-management/nginx/http.conf")
    image.put_json(WATCHDOG, watch)
    image.write(INSTALLED, PROVISION.read_bytes(), 0o755)
    run("nginx", "-t")
    image.write(image.MANAGEMENT / "enabled", "")
    run("systemctl", "unmask", "--runtime", *SERVICES)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", *UNITS)
    # Stopping nginx stops its OAuth dependent. Starting nginx alone does
    # not recover browser login. Check each unit separately after startup.
    run(
        "systemctl", "start", *SERVICES, *SIGN_IN, *UNITS, "rpt-advanced-watchdog.timer"
    )
    for unit in (
        *SERVICES,
        *SIGN_IN,
        "rpt-advanced-management.service",
        "rpt-advanced-management-job.socket",
        "rpt-advanced-management-tick.timer",
        "rpt-advanced-watchdog.timer",
        "rpt-advanced-watchdog-renew.timer",
    ):
        run("systemctl", "is-active", "--quiet", unit)
    verify_activation(checkpoint["identity"]["host"], checkpoint["active_revision"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("checkpoint")
    upgrade = commands.add_parser("migrate-clone")
    upgrade.add_argument("--original-offline", action="store_true", required=True)
    upgrade.add_argument("manifest", type=Path)
    commands.add_parser("verify-rollback")
    args = parser.parse_args()
    require(os.geteuid() == 0, "local root access required")
    os.umask(0o077)
    os.environ.update(LC_ALL="C", DEBIAN_FRONTEND="noninteractive")
    if args.action == "checkpoint":
        require(not CHECKPOINT.exists(), "original checkpoint already exists")
        image.put_json(CHECKPOINT, {**snapshot(), "active_revision": active_revision()})
        print(
            "Power down and preserve this card offline. Run migrate-clone on a copy only."
        )
    elif args.action == "verify-rollback":
        verify_original(read_json(CHECKPOINT))
        print("Verified the original package, trust, store and active revision.")
    else:
        migrate(inputs.validate_release_manifest(args.manifest))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(
            f"Migration stopped. Retain the clone and boot the preserved original. {error}"
        ) from error

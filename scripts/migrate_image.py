#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Stage API or gateway packages on an enrolled clone and verify the original."""

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import time
from contextlib import ExitStack, contextmanager, nullcontext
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
HTTP_TARGET = Path("/usr/share/rpt-advanced-management/nginx/http.conf")
LEDGER = Path("/var/lib/rpt-advanced-management")
JOBS = Path("/var/lib/rpt-advanced-management-jobs")
TERMINAL = {"succeeded", "failed", "indeterminate"}
ADMISSION = (
    "rpt-advanced-management-tick.timer",
    "rpt-advanced-management.service",
    "rpt-advanced-management-job.socket",
)
WATCHDOG = Path("/etc/rpt-advanced-watchdog/watchdog.json")
SERVICES = ("rpt-advanced.service", "rpt-advanced-accounts.service", "nginx.service")
SIGN_IN = ("rpt-advanced-dex.service", "rpt-advanced-oauth.service")
MEDIA_RUNTIME = Path("/run/systemd/system")
UNITS = (
    "rpt-advanced-api.service",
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


def versions(names, *, optional=()):
    """Include passively installed packages, without requiring them on an older card."""
    installed = subprocess.check_output(
        ["dpkg-query", "-W", "-f=${db:Status-Status} ${Package}=${Version}\n"], text=True
    )
    wanted = set(names).union(optional)
    found = {}
    for line in installed.splitlines():
        status, _, pin = line.partition(" ")
        name, _, version = pin.partition("=")
        if name in wanted and status not in ("config-files", "not-installed"):
            require(status == "installed" and version and name not in found, f"incomplete installation: {name}")
            found[name] = version
    require(set(names) <= found.keys(), "missing installed appliance packages")
    return sorted(f"{name}={version}" for name, version in found.items())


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
        state = json.loads(response.stdout)["status"]
        revision = UUID(str(state["active_revision"]))
        if (revision.int and state["desired_revision"] == str(revision)
                and state["historical_activation"] == "confirmed"):
            return str(revision)
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError("cannot verify active revision")


def checkpoint_path():
    # Successive migrations must not overwrite an earlier rollback record.
    if (image.MANAGEMENT / "enabled").is_file():
        if f"rpt-advanced={inputs.SPLIT_STATION}" in versions(("rpt-advanced",)):
            return CHECKPOINT.with_name("pre-gateways.json")
        return CHECKPOINT.with_name("pre-api.json")
    return CHECKPOINT


@contextmanager
def management_lease():
    """Use the same nonblocking writer locks as the listener and root jobs."""
    with ExitStack() as stack:
        for root in (LEDGER, JOBS):
            fd = os.open(root / "worker.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            require(stat.S_ISREG(os.fstat(fd).st_mode), "invalid management lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("management busy") from error
        yield


def ledger_digest(path):
    """Fingerprint all durable ledger fields across listener restarts."""
    require(stat.S_ISREG(path.lstat().st_mode), "invalid management ledger")
    ledger = read_json(path)
    require(isinstance(ledger, dict), "invalid management ledger")
    # Management alpha1 through alpha4 rotate this invocation UUID on
    # startup. Each entry's own boot is durable and part of its URL.
    boot = ledger.pop("boot", None)
    try:
        invocation = UUID(str(boot))
    except ValueError:
        raise ValueError("invalid management boot") from None
    require(invocation.version == 4 and str(invocation) == boot, "invalid management boot")
    require({"policy", "generation", "claim", "entries"} <= ledger.keys(), "invalid management ledger")
    entries = ledger["entries"]
    # The listener expires drafts and retains at most 256 submitted
    # operations. Fail before cloning if restart would change the history.
    require(isinstance(entries, list) and len(entries) <= 256, "invalid management history")
    require(all(
        row["receipt"]["state"] in TERMINAL and row.get("task") is not None for row in entries
    ), "unfinished management operation")
    durable = json.dumps(ledger, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(durable.encode("utf-8")).hexdigest()


def management_state():
    require(HTTP.is_symlink() and HTTP.readlink() == HTTP_TARGET, "unexpected management ingress")
    require(not (JOBS / "restore.json").exists(), "pending restore recovery")
    job = JOBS / "job.json"
    if job.exists():
        require(read_json(job)["receipt"]["state"] in TERMINAL, "unfinished management job")
    backup = image.CREDENTIALS / image.BACKUP_KEY
    image.check_key(backup)
    return {
        "ledger": ledger_digest(LEDGER / "ledger.json"),
        "backup_key": hashlib.sha256(backup.read_bytes()).hexdigest(),
    }


def snapshot():
    """Only non-secret fingerprints go into the original media checkpoint."""
    require(
        CHECKPOINT.with_name("complete").is_file()
        and (image.CONFIG / "image-provisioned").is_file()
        and not (image.MANAGEMENT / "first-boot").exists(),
        "requires an enrolled image",
    )
    require(not (image.CREDENTIALS / "rotation.json").exists(), "certificate rotation pending")
    # Existing images can take the paired packages through APT without
    # enrolling management. Record that exact state on the rollback card.
    owner = helper()
    extra = {}
    if (image.MANAGEMENT / "enabled").is_file():
        require(owner == inputs.MANAGEMENT, "unexpected management package owner")
        extra["management"] = management_state()
    optional = (*inputs.API_PACKAGES, *inputs.PROVIDERS)
    packages = set(inputs.MINIMUM).difference(optional)
    if owner != inputs.MANAGEMENT:
        packages.remove(inputs.MANAGEMENT)
    pins = versions(packages, optional=optional)
    old = dict(pin.split("=", 1) for pin in pins)
    station = old["rpt-advanced"]
    require(all(old[name] == station for name in inputs.STATION_PACKAGES),
            "original controller packages do not match")
    if station == inputs.SPLIT_STATION:
        require("management" in extra and all((image.MANAGEMENT / name).is_file()
                for name in ("station-probe", "station-recovery")),
                "controller already requires the separate API and must be enrolled before migration")
        require(inputs.MINIMUM.keys() <= old.keys(), "incomplete separate API packages")
        inputs.check_cohort(old, inputs.MINIMUM)
        extra["api_required"] = True
    else:
        require(subprocess.run(["dpkg", "--compare-versions", station, "lt", inputs.SPLIT_STATION]).returncode == 0,
                "unsupported original controller version")
        require(subprocess.run(["dpkg", "--compare-versions", old["rpt-advanced-watchdog"],
                                "lt", "0.1.0~alpha4-1"]).returncode == 0,
                "watchdog requires the separate API")
    # Only the transitional alpha35 image used a selector. Keep it on the
    # rollback card, and quiesce the existing listener on its clone.
    marker = image.CONFIG / "external-api"
    selected = marker.exists()
    require(not marker.is_symlink() and (not selected or (
        station != inputs.SPLIT_STATION and marker.is_file() and inputs.API in old and
        subprocess.run(["dpkg", "--compare-versions", station, "ge", "0.1.0~alpha35-1"]).returncode == 0
    )), "unexpected external API selection")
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
        "versions": [pin for pin in pins if pin.partition("=")[0] not in inputs.PROVIDERS],
        "provider_versions": [pin for pin in pins if pin.partition("=")[0] in inputs.PROVIDERS],
        "external_api": selected,
        **extra,
    }


def verify_original(previous, *, stopped=False, wait=False):
    revision = previous["active_revision"]
    if not stopped:
        # A booting station can answer HTTPS before it has published a revision.
        # Only wait on rollback. Never retry a successfully read, different UUID.
        for remaining in reversed(range(15 if wait else 1)):
            try:
                revision = active_revision()
                break
            except (ValueError, subprocess.SubprocessError):
                if not remaining:
                    raise
                time.sleep(1)
    current = {**snapshot(), "active_revision": revision}
    # Checkpoints made before gateway extraction never recorded these versions.
    if "provider_versions" not in previous and not current.get("api_required"):
        current.pop("provider_versions", None)
    require(
        previous == current,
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
    if image.PROBE not in clients:
        clients = [*clients, image.PROBE]
    require(
        len(clients) == len(image.CLIENTS) and all(row in clients for row in image.CLIENTS),
        "unexpected image client or certificate role",
    )
    service = {**service, "clients": clients, "refresh_client_pins": True}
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
    units.setdefault("rpt-advanced-api.service", {"unit": "rpt-advanced-api.service"})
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
    selected = inputs.selected_versions(packages)
    for item in packages:
        name, version = item["package"], item["version"]
        if name not in selected:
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
        inputs.check_providers(name, path, selected)


def install_plan(manifest, pins, *options):
    plan = run(*APT, "--simulate", *options, "install", *pins, stdout=subprocess.PIPE, text=True,
               env=dict(os.environ, LC_ALL="C")).stdout
    selected = inputs.check_install_plan(manifest["packages"], plan)
    # --reinstall must select every pin, including packages already up to date.
    missing = set(pins) - {f"{name.partition(':')[0]}={version}" for name, version in selected.items()}
    require(not missing, f"missing from migration plan: {', '.join(sorted(missing))}")
    return selected


def stage(manifest):
    """All candidates and downloads must be present before the first service stop."""
    run("apt-get", "-o", "APT::Update::Error-Mode=any", "update")
    pins = inputs.signed_candidates(manifest)
    selected = install_plan(manifest, pins)
    run(*APT, "--download-only", "install", *pins)
    verify_cache(manifest["packages"])
    return pins, selected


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
            if (state["ready"] is True and state["active_revision"] == expected
                    and active_revision() == expected):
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


def require_inactive(unit):
    state = run("systemctl", "show", "--property=ActiveState", "--value", unit,
                capture_output=True, text=True)
    require(state.stdout.strip() == "inactive", f"{unit} is not idle")


def require_media_idle(units, load):
    """Do not mistake a start waiting on dependencies for an idle worker."""
    for unit in units:
        try:
            state = run("systemctl", "show", "--all",
                        "--property=LoadState,ActiveState,MainPID,ControlPID,Result,Job", unit,
                        capture_output=True, text=True).stdout
        except subprocess.CalledProcessError as error:
            if load != "not-found" or error.returncode != 4:
                raise
            state = error.stdout or ""
        # With --all systemd reports the empty Job property explicitly.
        expected = ["ActiveState=inactive", "ControlPID=0", "Job=", f"LoadState={load}",
                    "MainPID=0", "Result=success"]
        require(sorted(state.splitlines()) == expected,
                f"{unit} must be {load} and cleanly inactive with no queued job")


def mask_identity(path):
    link = path.lstat()
    require(stat.S_ISLNK(link.st_mode) and path.readlink() == Path("/dev/null"),
            f"unexpected runtime mask for {path.name}")
    return link.st_dev, link.st_ino, link.st_ctime_ns


def mask_media(units):
    """Create only our own masks, even when neither vendor file exists yet."""
    masks = {}
    for unit in units:
        path = MEDIA_RUNTIME / unit
        path.symlink_to("/dev/null")
        masks[path] = mask_identity(path)
    if masks:
        run("systemctl", "daemon-reload")
        require_media_idle(units, "masked")
    return masks


def release_media(masks):
    """On a failed check keep station admission closed and retain the clone."""
    if not masks:
        return
    units = tuple(path.name for path in masks)
    require_media_idle(units, "masked")
    for path, original in masks.items():
        require(mask_identity(path) == original, f"runtime mask changed for {path.name}")
    for path in masks:
        path.unlink()
    run("systemctl", "daemon-reload")
    require_media_idle(units, "loaded")


def migrate(manifest):
    checkpoint = read_json(checkpoint_path())
    verify_original(checkpoint)
    if checkpoint.get("api_required"):
        target = {item["package"]: item["version"] for item in manifest["packages"]}
        require(inputs.GATEWAY_PACKAGES.keys() <= target.keys() and
                subprocess.run(["dpkg", "--compare-versions", target["rpt-advanced"],
                                "gt", inputs.SPLIT_STATION]).returncode == 0,
                "expected a newer controller with the complete gateway set")
    enrolled = "management" in checkpoint
    accounts = image.CONFIG / "accounts.env"
    service, site, env, watch = configure(
        checkpoint["identity"],
        read_json(image.SERVICE),
        NGINX.read_text(encoding="utf-8"),
        accounts.read_text(encoding="utf-8"),
        read_json(WATCHDOG),
    )
    if not enrolled:
        require(not HTTP.exists() and not HTTP.is_symlink(), "existing management ingress")
    paused = SERVICES + (ADMISSION if enrolled else ())
    if checkpoint["external_api"] or checkpoint.get("api_required"):
        paused += ("rpt-advanced-api.service",)
    elif any(pin.startswith(inputs.API + "=") for pin in checkpoint["versions"]):
        require_inactive("rpt-advanced-api.service")
    for unit in (*paused, *SIGN_IN):
        run("systemctl", "is-active", "--quiet", unit)
    pins, selected = stage(manifest)
    media = inputs.MEDIA_UNITS if inputs.MEDIA in inputs.pinned_packages(manifest["packages"]) else ()
    # Recheck under both leases after downloads. Never interrupt an active job.
    with management_lease() if enrolled else nullcontext():
        verify_original(checkpoint)
        if media:
            installed = any(pin.startswith(inputs.MEDIA + "=") for pin in checkpoint.get("provider_versions", ()))
            require_media_idle(media, "loaded" if installed else "not-found")
            for unit in media:
                path = MEDIA_RUNTIME / unit
                require(not path.exists() and not path.is_symlink(), f"existing runtime unit for {unit}")
        if enrolled:
            renewal = "rpt-advanced-watchdog-renew"
            run("systemctl", "stop", renewal + ".timer")
        else:
            renewal = "rpt-advanced-image-renew"
            run("systemctl", "disable", "--now", renewal + ".timer")
        status = run(
            "systemctl", "show", "--property=ActiveState", "--value",
            renewal + ".service", capture_output=True, text=True,
        )
        require(status.stdout.strip() == "inactive", "certificate renewal is not idle")
        run("systemctl", "stop", "rpt-advanced-watchdog.timer", "rpt-advanced-watchdog.service")
        # APT maintainer scripts must not restart a partially migrated listener.
        run("systemctl", "mask", "--runtime", "--now", *paused)
        verify_original(checkpoint, stopped=True)
        require(inputs.signed_candidates(manifest) == pins, "cohort changed during staging")
        verify_cache(manifest["packages"])
        require(install_plan(manifest, pins, "--no-download") == selected, "APT plan changed during staging")
        masks = mask_media(media)
        run(*APT, "--no-download", "install", *pins)
        require_inactive("rpt-advanced.service")
        require_inactive("rpt-advanced-api.service")
        require_media_idle(media, "masked")
        if enrolled:
            require(management_state() == checkpoint["management"], "management state changed")
    helper(inputs.MANAGEMENT)
    require(
        sorted(versions(inputs.pinned_packages(manifest["packages"]))) == sorted(pins),
        "installed cohort differs from release",
    )
    # Both package accounts now exist. Migration activates without a reboot,
    # so do not wait for the next boot to provision the shared socket directory.
    run("systemd-tmpfiles", "--create", "rpt-advanced-api.conf")
    if checkpoint["external_api"]:
        (image.CONFIG / "external-api").unlink()
    image.enable_station_channels()
    run("/usr/bin/python3", "-I", image.WATCHDOG, "bootstrap")
    require(ca_digest() == checkpoint["ca"], "appliance CA changed during migration")
    require(key_digests() == checkpoint["keys"], "store keys changed during migration")
    if not enrolled:
        image.install_keys(None)
    image.worker_credentials()
    image.controller_credentials(sorted(checkpoint["keys"]))
    for ordering in (
        Path("rpt-advanced-image-control.service"),
        Path("rpt-advanced.service.d/image-order.conf"),
        Path("rpt-advanced-api.service.d/image-order.conf"),
    ):
        image.write(
            image.SYSTEMD / ordering,
            (ROOT / "overlay/etc/systemd/system" / ordering).read_bytes(),
            0o644,
        )
    image.put_json(image.SERVICE, service, mode=0o640, group="rpt-advanced")
    image.write(accounts, env)
    image.write(NGINX, site, 0o644)
    if not enrolled:
        HTTP.symlink_to(HTTP_TARGET)
    image.put_json(WATCHDOG, watch)
    image.write(INSTALLED, PROVISION.read_bytes(), 0o755)
    run("nginx", "-t")
    if enrolled:
        require(management_state() == checkpoint["management"], "management state changed")
    else:
        image.write(image.MANAGEMENT / "enabled", "")
    release_media(masks)
    run("systemctl", "unmask", "--runtime", *paused)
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
        "rpt-advanced-api.service",
        "rpt-advanced-management.service",
        "rpt-advanced-management-job.socket",
        "rpt-advanced-management-tick.timer",
        "rpt-advanced-watchdog.timer",
        "rpt-advanced-watchdog-renew.timer",
    ):
        run("systemctl", "is-active", "--quiet", unit)
    inputs.verify_gateway_sockets(manifest["packages"])
    inputs.verify_media_units(manifest["packages"])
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
    record = checkpoint_path()
    if args.action == "checkpoint":
        require(not record.exists(), "original checkpoint already exists")
        with management_lease() if record != CHECKPOINT else nullcontext():
            state = {**snapshot(), "active_revision": active_revision()}
            require(record == checkpoint_path(), "original package selection changed")
            image.put_json(record, state, create_only=True)
        print(
            "Power down and preserve this card offline. Run migrate-clone on a copy only."
        )
    elif args.action == "verify-rollback":
        verify_original(read_json(record), wait=True)
        print("Verified the original package, trust, store and active revision.")
    else:
        migrate(inputs.validate_release_manifest(args.manifest, migration=True))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(
            f"Migration stopped. Retain the clone and boot the preserved original. {error}"
        ) from error

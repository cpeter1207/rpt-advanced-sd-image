#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Validate the image's binary and corresponding-source inputs."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from email import message_from_string
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlsplit

UPSTREAM = Path(__file__).resolve().parents[1] / "inputs/upstream.json"
MANAGEMENT = "rpt-advanced-management"
API = "rpt-advanced-api"
API_PACKAGES = (API, "librptadvstatus1", "librptadvcontrollerapi1")
# Optional on the original rollback card, pinned together on the new image.
GATEWAY_PACKAGES = {
    "rpt-advanced-asl-gateway": ("rpt-advanced-asl-gateway", "0.1.0~alpha5-1"),
    "rpt-advanced-echolink-gateway": ("rpt-advanced-echolink-gateway", "0.1.0~alpha2-1"),
    "rpt-advanced-phone-gateway": ("rpt-advanced-phone-gateway", "0.1.0~alpha2-1"),
    "rpt-advanced-webrtc-gateway": ("rpt-advanced-webrtc-gateway", "0.1.0~alpha4-1"),
    "librptadv-gateway-pcm1": ("rpt-advanced-asl-gateway", "0.1.0~alpha4-1"),
    "librptadv-sip-adapter2": ("rptadv-sip-adapter", "0.1.0~alpha3-1"),
    "libsofia-sip-ua0": ("rpt_advanced", "1.13.19-0"),
}
CATALOG = "rpt-advanced-lang-en-us"
SOFIA = "libsofia-sip-ua0"
MEDIA = "rpt-advanced-media"
CROSSPOINT = "librptadv-audio-crosspoint1"
FACADE = "librptadvmedia1"
RING = "librate-adjusting-pcm-ring3"
MEDIA_PACKAGES = {MEDIA, CROSSPOINT}
MEDIA_UNITS = ("rpt-advanced-media.service", "rpt-advanced-speech.service")
MEDIA_DEPENDS = {FACADE, RING, "librptadv-file-adapter2", "librptadv-speech-adapter2",
                 "ffmpeg", "libopus0", "libsystemd0"}
PRODUCT_PACKAGES = {
    CATALOG: ("rpt-advanced-language-packs", "1.0.0-1"),
    FACADE: ("librptadvmedia", "0.1.0~alpha2-1"),
}
# The first worker version is selected from an authenticated release, never guessed here.
PROVIDERS = GATEWAY_PACKAGES | PRODUCT_PACKAGES | dict.fromkeys(MEDIA_PACKAGES, (MEDIA, None))
GATEWAY_WORKERS = {name for name in GATEWAY_PACKAGES if name.endswith("-gateway")}
OWNERS = {"rpt-advanced": (GATEWAY_PACKAGES.keys() - {SOFIA}) | {MEDIA},
          "librptadv-product3": PRODUCT_PACKAGES.keys()}
EXTERNAL_PUBLISHERS = {name: f"cpeter1207/{repo}" for name, (repo, _) in PROVIDERS.items() if name != SOFIA}
EXTERNAL_PACKAGES = EXTERNAL_PUBLISHERS.keys()
# The standalone package depends on the same binary version for all of these.
STATION_PACKAGES = (
    "rpt-advanced", "rpt-advanced-cli", "librptadv-product3",
    "librptadv-file-adapter2", "librptadv-speech-adapter2",
    "librptadv-control-standalone-adapter1", "librptadv-resolver-adapter1",
    "librptadv-jitter-adapter1",
)
SPLIT_STATION = "0.1.0~alpha36-1"
MINIMUM = {
    **dict.fromkeys(STATION_PACKAGES, SPLIT_STATION),
    API: "0.1.0~alpha3-1",
    "librptadvstatus1": "0.1.0~alpha1-1",
    "librptadvcontrollerapi1": "0.1.0~alpha2-1",
    "librptadvschedule1": "0.1.0~alpha3-1",
    MANAGEMENT: "0.1.0~alpha4-1",
    "rpt-advanced-watchdog": "0.1.0~alpha4-1",
    "rpt-advanced-console": "0.1.0~alpha7",
}
COHORT = {
    **dict.fromkeys(STATION_PACKAGES, "arm64"),
    MANAGEMENT: "arm64",
    **dict.fromkeys(API_PACKAGES, "arm64"),
    "librptadvschedule1": "arm64",
    "rpt-advanced-console": "all",
    "rpt-advanced-defaults": "all",
    "rpt-advanced-doc": "all",
    "rpt-advanced-watchdog": "all",
}
DSP_COMPONENTS = {
    "librptadvctcss", "librptadvdcs", "librptadvdtmf", "librptadvsquelch",
    "rptadv-ffmpeg-adapter", "rptadv-samplerate-adapter", "rptadv-rnnoise-adapter",
}
GROUPED = {f"cpeter1207/{unit}": f"cpeter1207/rpt-advanced-DSP/{unit}" for unit in DSP_COMPONENTS}
GROUPED.update({
    f"cpeter1207/{unit}": f"cpeter1207/rpt-advanced-network-services/{unit}"
    for unit in ("librptadvecholink", "librptadviax2", "rptadv-sip-adapter",
                 "rpt-advanced-jitter-adapter", "rpt-advanced-resolver-adapter")
})
GROUPED.update({
    f"cpeter1207/rpt-advanced-{unit}-gateway": f"cpeter1207/rpt-advanced-network-services/{unit}"
    for unit in ("asl", "echolink", "phone", "webrtc")
})


API_LIBRARY_PUBLISHERS = {
    "librptadvstatus1": "cpeter1207/librptadvstatus",
    "librptadvcontrollerapi1": "cpeter1207/librptadvcontrollerapi",
}
for group, units in {
    "media": ("librptadvmedia", "librptadvmorse", "librptadvtone"),
    "api": ("librptadvcontrollerapi", "librptadvstatus"),
    "hardware": ("rptadv-gpio-adapter", "rpt-advanced-gpiod-adapter", "rpt-advanced-hwmon-adapter", "rptadv-hamlib-adapter", "rptadv-portaudio-alsa-adapter", "librptadvsignaling", "librptadvradio", "librptadvremote"),
}.items():
    GROUPED.update({f"cpeter1207/{unit}": f"cpeter1207/rpt-advanced-{group}/{unit}" for unit in units})

CONTROLLER_COMPONENTS = {
    API: "api", MANAGEMENT: "management", "rpt-advanced-console": "web-console",
    "rpt-advanced-watchdog": "watchdog", "rpt-advanced-defaults": "rpt-advanced-defaults",
    "rpt-advanced-doc": "rpt-advanced-doc", RING: "rate_adjusting_pcm_ring",
    "librptadvschedule1": "librptadvschedule", "librptadvtemplate1": "librptadvtemplate",
    "librptadvstatus1": "librptadvstatus", "librptadvcontrollerapi1": "librptadvcontrollerapi",
}
CONTROLLER_KEYS = {name: f"cpeter1207/rpt_advanced/{unit}" for name, unit in CONTROLLER_COMPONENTS.items()}


def release_prefix(key):
    owner, repo, *unit = key.split("/")
    prefix = f"https://github.com/{owner}/{repo}/releases/download/"
    return prefix + (unit[0] + "%2F" if unit else "")


PUBLIC_RELEASES = {
    **{name: f"https://github.com/cpeter1207/{repo}/releases/download/"
       for name, (repo, _) in PROVIDERS.items()},
    API: "https://github.com/cpeter1207/rpt-advanced-api/releases/download/",
    "librptadvstatus1": "https://github.com/cpeter1207/librptadvstatus/releases/download/",
    "librptadvcontrollerapi1": "https://github.com/cpeter1207/librptadvcontrollerapi/releases/download/",
    MANAGEMENT: "https://github.com/cpeter1207/rpt-advanced-management-releases/releases/download/",
    "rpt-advanced-console": "https://github.com/cpeter1207/rpt-advanced-web-console/releases/download/",
    "rpt-advanced-defaults": "https://github.com/cpeter1207/rpt-advanced-defaults/releases/download/",
    "rpt-advanced-doc": "https://github.com/cpeter1207/rpt-advanced-doc/releases/download/",
    "rpt-advanced-watchdog": "https://github.com/cpeter1207/rpt-advanced-watchdog/releases/download/",
}
APT_INDEX = "https://cpeter1207.github.io/USBRadioPlus trixie/main arm64 Packages"
PROJECT_SOURCE = "https://cpeter1207.github.io/USBRadioPlus"
PROJECT_KEY_SHA256 = "fff1f25bf2581b260671c38c09907f4a7ad335a7113fc0cadf65ca091d775240"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate manifest member")
    return result


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)


def https(url):
    address = urlsplit(url)
    return address.scheme == "https" and address.hostname and not (
        address.username or address.password or any(char.isspace() for char in url)
    )


def sha_ok(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)


def check_management_publisher(repositories):
    prefix = PUBLIC_RELEASES[MANAGEMENT]
    require(CONTROLLER_KEYS[MANAGEMENT] in repositories or
            prefix in {f"https://github.com/{repo}/releases/download/" for repo in repositories},
            "management public release publisher has not been approved")


def asterisk_package(name):
    return name == "app-rpt-advanced" or name.startswith("librptadv-control-asterisk-adapter")


def required_providers(owner, binary, *, floors=None):
    """Select the providers and optionally collect direct media version requirements."""
    depends = subprocess.check_output(["dpkg-deb", "--field", binary, "Depends"], text=True)
    candidates = MEDIA_DEPENDS if owner == MEDIA else OWNERS[owner]
    declared = set()
    for group in depends.split(","):
        choices = {term.partition("(")[0].strip().split(":")[0] for term in group.split("|") if term.strip()}
        if choices & candidates:
            require(len(choices) == 1 and "|" not in group, "incomplete mandatory provider dependencies")
            if MEDIA in choices or (owner == MEDIA and FACADE in choices):
                # Require the same one direct minimum as the signed package fixture.
                name, = choices
                match = re.fullmatch(rf"{name}\s*\(>=\s*([0-9][\w.+:~\-]*)\s*\)", group.strip(), re.ASCII)
                require(name not in declared and match, f"missing mandatory media version in {owner}")
                if floors is not None:
                    floors[name] = match[1]
            declared.update(choices)
    if owner == "rpt-advanced" and declared & GATEWAY_PACKAGES.keys():
        require(GATEWAY_WORKERS <= declared, "incomplete mandatory gateway dependencies")
        declared.update(GATEWAY_PACKAGES.keys() - {SOFIA})
    return declared


def check_providers(name, binary, versions):
    if name != MEDIA and name not in OWNERS:
        return
    floors = {}
    declared = required_providers(name, binary, floors=floors)
    if name == MEDIA:
        require(declared == MEDIA_DEPENDS, "incomplete media runtime dependencies")
    else:
        expected = OWNERS[name] & versions.keys()
        if name == "librptadv-product3" and MEDIA in versions and FACADE not in declared:
            # A migrated Product may delegate all facade calls to the worker.
            expected.discard(FACADE)
        require(declared == expected, f"provider selection disagrees with {name}")
    check_minimum_versions(versions, floors)


def pinned_packages(packages):
    rows = {item["package"]: item for item in packages}
    selected = rows.keys() & EXTERNAL_PACKAGES
    if selected & GATEWAY_PACKAGES.keys():
        selected.update(GATEWAY_PACKAGES)
    minimum = MINIMUM | {name: PROVIDERS[name][1] for name in sorted(selected)}
    if selected & MEDIA_PACKAGES:
        # The ring already has a publisher. Use its exact signed bytes too.
        for name in (MEDIA, CROSSPOINT, FACADE, RING):
            require(name in rows, f"missing media package: {name}")
        for name in (MEDIA, CROSSPOINT, RING):
            minimum[name] = rows[name]["version"]
        minimum[FACADE] = "0.1.0~alpha3-1"
    return minimum


def selected_versions(packages):
    """Keep the required provider set, but compare Depends with the actual selections."""
    versions = {item["package"]: item["version"] for item in packages}
    return {name: versions.get(name) for name in pinned_packages(packages)}


def verify_media_units(packages):
    """Type=notify readiness is visible without access to either private socket."""
    if MEDIA not in pinned_packages(packages):
        return
    for unit in MEDIA_UNITS:
        state = subprocess.check_output(
            ["systemctl", "show", "--property=ActiveState,SubState,Type,NotifyAccess", unit], text=True
        )
        require(
            sorted(state.splitlines()) == [
                "ActiveState=active", "NotifyAccess=main", "SubState=running", "Type=notify"
            ],
            f"{unit} is not ready",
        )


def verify_gateway_sockets(packages):
    """Check the selected listeners without taking a station connection slot."""
    if GATEWAY_WORKERS.isdisjoint(pinned_packages(packages)):
        return
    # AllStarLink ships its outbound dial and registration sockets separately.
    for name in sorted(GATEWAY_WORKERS | {"rpt-advanced-asl-dial", "rpt-advanced-asl-register"}):
        unit = f"{name}.socket"
        state = subprocess.check_output(
            ["systemctl", "show", "--property=ActiveState,SubState", unit], text=True
        )
        require(set(state.splitlines()) == {"ActiveState=active", "SubState=listening"},
                f"{unit} is not listening")
        path = Path(f"/run/{name}.sock")
        require(path.is_socket(), f"missing gateway socket: {path}")


def check_minimum_versions(versions, minimum):
    for name, floor in minimum.items():
        require(versions.get(name) and
                subprocess.run(["dpkg", "--compare-versions", versions[name], "ge", floor],
                               check=False).returncode == 0,
                f"{name} is below the image minimum {floor}")


def check_cohort(versions, minimum):
    """Only install releases that agree on the sole HTTPS owner."""
    check_minimum_versions(versions, minimum)
    if MEDIA in minimum:
        require(versions[MEDIA] == versions[CROSSPOINT], f"{CROSSPOINT} must match {MEDIA}")
        require(subprocess.run(["dpkg", "--compare-versions", versions["rpt-advanced"], "gt", minimum["rpt-advanced"]],
                               check=False).returncode == 0, "rpt-advanced predates media worker support")
    if CATALOG in minimum:
        require(subprocess.run(["dpkg", "--compare-versions", versions[CATALOG], "lt", "2~"],
                               check=False).returncode == 0, f"incompatible catalog: {CATALOG}")
    for name in STATION_PACKAGES[1:]:
        require(versions[name] == versions["rpt-advanced"], f"{name} must match rpt-advanced")


def validate_release_manifest(path, *, component=None, migration=False):
    manifest = read_json(path)
    members = {"packages", "sources"}
    if component:
        members.update({"repository", "tag"})
    require(
        isinstance(manifest, dict) and set(manifest) == members,
        "manifest has unexpected members",
    )
    sources = manifest["sources"]
    require(isinstance(sources, dict) and sources, "corresponding source inventory is empty")
    release_url = None
    if component:
        repository, tag = component
        require(
            (manifest["repository"], manifest["tag"]) == component,
            "manifest identifies a different release",
        )
        require(set(sources) == {repository}, "release must identify its corresponding source")
        release_url = f"https://github.com/{repository}/releases/download/{quote(tag, safe='')}/"
    for name, item in sources.items():
        if not component:
            require(re.fullmatch(r"[a-z0-9][a-z0-9+_.-]*", name), "invalid source name")
        require(
            isinstance(item, dict)
            and set(item) == {"url", "sha256"}
            and https(item["url"])
            and sha_ok(item["sha256"]),
            f"invalid corresponding source for {name}",
        )
        if release_url:
            require(item["url"].startswith(release_url), "source asset does not belong to the release")
    packages = manifest["packages"]
    require(isinstance(packages, list), "packages must be an array")
    names = {}
    assets = set()
    for item in packages:
        require(
            isinstance(item, dict)
            and set(item) == {"package", "version", "architecture", "sha256", "url", "source"},
            "invalid package manifest entry",
        )
        name = item["package"]
        require(re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", name), "invalid package name")
        require(name not in names, f"duplicate package: {name}")
        if not component:
            require(not asterisk_package(name), f"Asterisk package in Standalone manifest: {name}")
        require(item["architecture"] in {"arm64", "all"}, f"wrong architecture: {name}")
        require(re.fullmatch(r"[A-Za-z0-9+.:~_-]+", item["version"]), f"invalid version: {name}")
        require(item["source"] in sources, f"missing corresponding source: {name}")
        require(https(item["url"]) and sha_ok(item["sha256"]), f"unverified package: {name}")
        if release_url:
            require(item["url"].startswith(release_url), "package asset does not belong to the release")
        if name in PUBLIC_RELEASES:
            prefix = PUBLIC_RELEASES[name]
            require(prefix, f"{name} has no approved public release publisher")
            publisher = EXTERNAL_PUBLISHERS.get(name) or API_LIBRARY_PUBLISHERS.get(name)
            if publisher in GROUPED and item["url"].startswith(release_prefix(GROUPED[publisher])):
                prefix = release_prefix(GROUPED[publisher])
            if name in CONTROLLER_KEYS and item["url"].startswith(release_prefix(CONTROLLER_KEYS[name])):
                prefix = release_prefix(CONTROLLER_KEYS[name])
            if name == CATALOG and item["url"].startswith(prefix + "en-us%2F"):
                prefix += "en-us%2F"
            require(item["url"].startswith(prefix),
                    f"{name} must come from its public release repository")
        if name in (MANAGEMENT, API) or name in PROVIDERS:
            source = sources[item["source"]]["url"]
            base = item["url"].rsplit("/", 1)[0]
            require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.]+)?",
                                 base.removeprefix(prefix)) and
                    source.rsplit("/", 1)[0] == base and
                    re.fullmatch(r"[a-zA-Z0-9+._~-]+\.tar\.(?:gz|xz)", source.rsplit("/", 1)[1]),
                    f"{name} source release must match the public package release")
        asset = Path(urlsplit(item["url"]).path).name
        require(re.fullmatch(r"[A-Za-z0-9+._~-]+\.deb", asset), f"invalid asset name: {name}")
        require(asset not in assets, f"duplicate asset name: {asset}")
        names[name] = item["architecture"]
        assets.add(asset)
    if not component:
        minimum = pinned_packages(packages)
        required = COHORT | {name: "all" if name == CATALOG else "arm64" for name in minimum.keys() & PROVIDERS.keys()}
        if migration:
            required.pop("rpt-advanced-doc")
        if MEDIA in minimum:
            required[RING] = "arm64"
            sources_by_package = {item["package"]: item["source"] for item in packages}
            require(sources_by_package[MEDIA] == sources_by_package[CROSSPOINT],
                    f"{CROSSPOINT} must share the {MEDIA} source release")
        for name, architecture in required.items():
            require(names.get(name) == architecture, f"missing required {architecture} package: {name}")
        check_cohort({item["package"]: item["version"] for item in packages}, minimum)
    return manifest


def verify_archive_versions(packages, listing):
    indexed = {}
    for line in listing.splitlines():
        columns = [column.strip() for column in line.split("|", 2)]
        if len(columns) == 3 and columns[2] == APT_INDEX:
            name, version, _ = columns
            indexed.setdefault(name, []).append(version)
    minimum = pinned_packages(packages)
    missing = []
    for item in packages:
        name, installed = item["package"], item["version"]
        if name in minimum:
            if installed not in indexed.get(name, ()):
                missing.append(f"{name} (= {installed})")
            continue
        if not any(
            subprocess.run(
                ["dpkg", "--compare-versions", version, "ge", installed],
                check=False,
            ).returncode == 0
            for version in indexed.get(name, ())
        ):
            missing.append(f"{name} (at least {installed})")
    require(not missing, "signed project APT archive is missing " + ", ".join(missing))


def verify_signed_selection(packages, index, candidates, holds):
    """Require the exact release bytes in the signed, architecture-specific index."""
    held = {name.partition(":")[0] for name in holds}
    signed = set()
    for record in index.split("\n\n"):
        fields = message_from_string(record)
        signed.add(tuple(fields.get(key) for key in ("Package", "Version", "Architecture", "SHA256")))
    for item in packages:
        name = item["package"]
        require(name not in held, f"held cohort package: {name}")
        require(candidates.get(name) == item["version"], f"wrong or missing candidate: {name}")
        key = (name, item["version"], item["architecture"], item["sha256"])
        require(key in signed, f"wrong signed package identity: {name}")


def signed_candidates(manifest, *, image_packages=()):
    """Use the same read-only preflight for native smoke and the old-image migration."""
    def output(*args):
        return subprocess.check_output(args, text=True, env=dict(os.environ, LC_ALL="C"))

    source = Path("/etc/apt/sources.list.d/usbradioplus.sources")
    key = Path("/usr/share/keyrings/usbradioplus-archive-keyring.asc")
    require(dict(message_from_string(source.read_text(encoding="ascii"))) == {
        "Types": "deb", "URIs": PROJECT_SOURCE, "Suites": "trixie", "Components": "main",
        "Architectures": "arm64", "Signed-By": str(key),
    } and hashlib.sha256(key.read_bytes()).hexdigest() == PROJECT_KEY_SHA256,
            "unexpected project source or signing key")
    uri = PROJECT_SOURCE + "/dists/trixie/main/binary-arm64/Packages"
    listing = output("apt-get", "indextargets", "--format", "$(URI) $(FILENAME) $(TRUSTED)",
                     "Identifier: Packages")
    paths = [fields[1] for line in listing.splitlines() if len(fields := line.split()) == 3
             and fields[0] == uri and fields[2] == "yes"]
    require(len(paths) == 1, "missing or ambiguous signed project index")
    index = output("/usr/lib/apt/apt-helper", "cat-file", paths[0])
    minimum = set(pinned_packages(manifest["packages"])).union(image_packages)
    packages = [item for item in manifest["packages"] if item["package"] in minimum]
    candidates = {}
    for name in minimum:
        policy = output("apt-cache", "policy", name)
        match = re.search(r"^  Candidate: (\S+)$", policy, re.MULTILINE)
        if match:
            candidates[name] = match[1]
    verify_signed_selection(packages, index, candidates, output("apt-mark", "showhold").splitlines())
    return [f"{item['package']}={item['version']}" for item in packages]


def project_runtime(name):
    # Old adapters can otherwise satisfy a dependency missing from a fresh image.
    return name.startswith("librptadv") or name in EXTERNAL_PACKAGES


def check_install_plan(packages, plan, *, clean=False):
    """Check APT's actual selections, including packages added through dependencies."""
    expected = {item["package"]: item["version"] for item in packages}
    minimum = pinned_packages(packages)
    planned = {}
    for line in plan.splitlines():
        require(not line.startswith(("Remv ", "Purg ")), "unexpected package removal")
        if not line.startswith("Inst "):
            continue
        # LC_ALL=C apt-get --simulate emits "Inst name[:arch] [old] (new ...)".
        match = re.match(r"Inst ([^ :]+)(?::\S+)? (?:\[[^]]+\] )?\(([^ )]+)", line)
        require(match, "unrecognized APT install line")
        name, version = match.groups()
        target = line.split()[1]
        require(target not in planned, f"duplicate APT selection: {target}")
        planned[target] = version
        require(not asterisk_package(name), f"Standalone would install Asterisk package: {name}")
        require(name in expected or not project_runtime(name), f"unlisted project runtime: {name}")
        if name in expected:
            floor = expected[name]
            if name in minimum:
                require(version == floor, f"wrong signed selection for {name}")
            else:
                require(subprocess.run(["dpkg", "--compare-versions", version, "ge", floor],
                                       check=False).returncode == 0, f"older selection for {name}")
    if clean:
        missing = sorted(expected.keys() - {target.partition(":")[0] for target in planned})
        require(not missing, f"missing from clean Standalone transaction: {', '.join(missing)}")
    return planned


def verify_clean_install(manifest, pins, status=Path("/var/lib/dpkg/status")):
    """Resolve the signed Standalone cohort without help from installed project packages."""
    project = {item["package"] for item in manifest["packages"]}
    # Keep the upgrade policy for other manifest packages, including shipped defaults.
    targets = [*pins, *sorted(project.difference(pin.partition("=")[0] for pin in pins))]
    with TemporaryDirectory() as directory:
        isolated = Path(directory) / "status"
        with isolated.open("w", encoding="utf-8") as stream:
            for paragraph in status.read_text(encoding="utf-8").strip().split("\n\n"):
                fields = message_from_string(paragraph)
                name = fields["Package"]
                require(name and fields["Status"], "missing package name or status in dpkg database")
                require(not asterisk_package(name) or fields["Status"].endswith((" config-files", " not-installed")),
                        f"Asterisk package installed on Standalone image: {name}")
                if name not in project and not project_runtime(name):
                    stream.write(paragraph + "\n\n")
        plan = subprocess.check_output(
            ["apt-get", "--simulate", "--no-remove", "--no-install-recommends",
             "-o", f"Dir::State::status={isolated}", "-o", "Dir::Cache::pkgcache=", "install", *targets],
            text=True, env=dict(os.environ, LC_ALL="C"),
        )
    check_install_plan(manifest["packages"], plan, clean=True)


def fetch_verified(url, sha256, target):
    with target.with_suffix(target.suffix + ".partial").open("xb") as partial:
        temporary = Path(partial.name)
        try:
            subprocess.run(
                ["curl", "--fail", "--silent", "--show-error", "--location", "--retry", "3",
                 "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2", "--", url],
                stdout=partial,
                check=True,
            )
            partial.flush()
            with temporary.open("rb") as package:
                digest = hashlib.file_digest(package, "sha256").hexdigest()
            require(digest == sha256, f"SHA-256 mismatch: {target.name}")
            partial.close()
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


def fetch_packages(manifest, directory):
    directory.mkdir(exist_ok=False)
    verified_sources = set()
    versions = selected_versions(manifest["packages"])
    for item in manifest["packages"]:
        name = item["package"]
        if (name in (MANAGEMENT, API) or name in PROVIDERS) and item["source"] not in verified_sources:
            # A private or missing source archive must also block distribution.
            source = manifest["sources"][item["source"]]
            with TemporaryDirectory() as work:
                fetch_verified(source["url"], source["sha256"], Path(work) / "source")
            verified_sources.add(item["source"])
        target = directory / Path(urlsplit(item["url"]).path).name
        fetch_verified(item["url"], item["sha256"], target)
        for field in ("package", "version", "architecture"):
            output = subprocess.check_output(
                ["dpkg-deb", "--field", target, field.capitalize()], text=True
            ).strip()
            require(output == item[field], f"package {name} has unexpected {field}")
        check_providers(name, target, versions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["validate", "packages", "package-names", "verify-apt", "verify-plan",
                            "verify-signed", "verify-gateway-sockets", "upstream", "value"]
    )
    parser.add_argument("input")
    parser.add_argument("output", nargs="?")
    args = parser.parse_args()
    if args.command == "validate":
        validate_release_manifest(Path(args.input))
    elif args.command == "packages":
        fetch_packages(validate_release_manifest(Path(args.input)), Path(args.output))
    elif args.command == "package-names":
        manifest = validate_release_manifest(Path(args.input))
        for item in manifest["packages"]:
            print(item["package"])
    elif args.command == "verify-apt":
        manifest = validate_release_manifest(Path(args.input))
        verify_archive_versions(manifest["packages"], Path(args.output).read_text(encoding="utf-8"))
    elif args.command == "verify-plan":
        manifest = validate_release_manifest(Path(args.input))
        check_install_plan(manifest["packages"], Path(args.output).read_text(encoding="utf-8"))
    elif args.command == "verify-signed":
        manifest = validate_release_manifest(Path(args.input))
        verify_clean_install(manifest, signed_candidates(manifest, image_packages=("rpt-advanced-doc",)))
    elif args.command == "verify-gateway-sockets":
        manifest = validate_release_manifest(Path(args.input))
        verify_gateway_sockets(manifest["packages"])
        verify_media_units(manifest["packages"])
    else:
        selected = read_json(UPSTREAM)[args.input]
        if args.command == "upstream":
            fetch_verified(selected["url"], selected["sha256"], Path(args.output))
        else:
            print(selected[args.output])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Image input error: {error}") from error

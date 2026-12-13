#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Validate the image's binary and corresponding-source inputs."""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import quote, urlsplit

UPSTREAM = Path(__file__).resolve().parents[1] / "inputs/upstream.json"
COHORT = {
    "rpt-advanced": "arm64",
    "rpt-advanced-console": "all",
    "rpt-advanced-cli": "arm64",
    "rpt-advanced-defaults": "all",
    "rpt-advanced-watchdog": "all",
}
PUBLIC_RELEASES = {
    "rpt-advanced-console": "https://github.com/cpeter1207/rpt-advanced-web-console/releases/download/",
    "rpt-advanced-defaults": "https://github.com/cpeter1207/rpt-advanced-defaults/releases/download/",
    "rpt-advanced-watchdog": "https://github.com/cpeter1207/rpt-advanced-watchdog/releases/download/",
}
APT_INDEX = "https://cpeter1207.github.io/USBRadioPlus trixie/main arm64 Packages"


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


def validate_release_manifest(path, *, component=None):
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
        require(item["architecture"] in {"arm64", "all"}, f"wrong architecture: {name}")
        require(re.fullmatch(r"[A-Za-z0-9+.:~_-]+", item["version"]), f"invalid version: {name}")
        require(item["source"] in sources, f"missing corresponding source: {name}")
        require(https(item["url"]) and sha_ok(item["sha256"]), f"unverified package: {name}")
        if release_url:
            require(item["url"].startswith(release_url), "package asset does not belong to the release")
        if name in PUBLIC_RELEASES:
            require(item["url"].startswith(PUBLIC_RELEASES[name]),
                    f"{name} must come from its public release repository")
        asset = Path(urlsplit(item["url"]).path).name
        require(re.fullmatch(r"[A-Za-z0-9+._~-]+\.deb", asset), f"invalid asset name: {name}")
        require(asset not in assets, f"duplicate asset name: {asset}")
        names[name] = item["architecture"]
        assets.add(asset)
    if not component:
        for name, architecture in COHORT.items():
            require(names.get(name) == architecture, f"missing required {architecture} package: {name}")
    return manifest


def verify_archive_versions(packages, listing):
    indexed = {}
    for line in listing.splitlines():
        columns = [column.strip() for column in line.split("|", 2)]
        if len(columns) == 3 and columns[2] == APT_INDEX:
            name, version, _ = columns
            indexed.setdefault(name, []).append(version)
    missing = []
    for item in packages:
        name, installed = item["package"], item["version"]
        if not any(
            subprocess.run(
                ["dpkg", "--compare-versions", version, "ge", installed],
                check=False,
            ).returncode == 0
            for version in indexed.get(name, ())
        ):
            missing.append(f"{name} (at least {installed})")
    require(not missing, "signed project APT archive is missing " + ", ".join(missing))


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
    for item in manifest["packages"]:
        name = item["package"]
        target = directory / Path(urlsplit(item["url"]).path).name
        fetch_verified(item["url"], item["sha256"], target)
        for field in ("package", "version", "architecture"):
            output = subprocess.check_output(
                ["dpkg-deb", "--field", target, field.capitalize()], text=True
            ).strip()
            require(output == item[field], f"package {name} has unexpected {field}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["validate", "packages", "package-names", "verify-apt", "upstream", "value"]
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

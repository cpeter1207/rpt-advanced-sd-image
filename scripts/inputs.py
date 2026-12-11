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

DEFAULTS_PACKAGE = "rpt-advanced-defaults"
DEFAULTS_REPOSITORY = f"cpeter1207/{DEFAULTS_PACKAGE}"
DEFAULTS_TAG = r"v1\.[0-9]+\.[0-9]+"
UPSTREAM = Path(__file__).resolve().parents[1] / "inputs/upstream.json"
COHORT = {
    "rpt-advanced": "arm64",
    "rpt-advanced-console": "all",
    "rpt-advanced-cli": "arm64",
    "rpt-advanced-watchdog": "all",
}
PUBLIC_RELEASES = {
    "rpt-advanced-console": "https://github.com/cpeter1207/rpt-advanced-web-console/releases/download/",
    "rpt-advanced-watchdog": "https://github.com/cpeter1207/rpt-advanced-watchdog/releases/download/",
    DEFAULTS_PACKAGE: f"https://github.com/{DEFAULTS_REPOSITORY}/releases/download/",
}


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
        if name == DEFAULTS_PACKAGE:
            prefix = PUBLIC_RELEASES[name]
            tag = item["url"].removeprefix(prefix).partition("/")[0]
            version = item["version"]
            require(
                item["architecture"] == "all"
                and re.fullmatch(DEFAULTS_TAG, tag)
                and re.fullmatch(re.escape(tag[1:]) + r"-[1-9][0-9]*", version)
                and item["url"] == f"{prefix}{tag}/{name}_{version}_all.deb"
                and sources[item["source"]]["url"] == f"{prefix}{tag}/{name}-{tag[1:]}.tar.gz",
                f"{name} must pin matching v1 release, version, all architecture and corresponding source",
            )
        names[name] = item["architecture"]
        assets.add(asset)
    if not component:
        for name, architecture in COHORT.items():
            require(names.get(name) == architecture, f"missing required {architecture} package: {name}")
    return manifest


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
    has_defaults = any(item["package"] == DEFAULTS_PACKAGE for item in manifest["packages"])
    for item in manifest["packages"]:
        name = item["package"]
        target = directory / Path(urlsplit(item["url"]).path).name
        fetch_verified(item["url"], item["sha256"], target)
        # Read metadata and relationships in one invocation per archive.
        fields = ("package", "version", "architecture")
        format_string = "\\n".join("${" + field.capitalize() + "}" for field in fields)
        metadata = subprocess.check_output([
            "dpkg-deb", "--show", "--showformat=" + format_string + "\\n${Depends},${Pre-Depends}", target
        ], text=True)
        package, version, architecture, relationships = metadata.split("\n", maxsplit=3)
        for field, actual in zip(fields, (package, version, architecture)):
            require(actual == item[field], f"package {name} has unexpected {field}")
        # Older saved cohorts omit the package. New split Debian packages
        # must not obtain it implicitly from whichever APT index is current.
        require(
            has_defaults or not re.search(rf"(?:^|[,|])\s*{DEFAULTS_PACKAGE}(?=[:\s,|()]|$)", relationships),
            f"package {name} depends on {DEFAULTS_PACKAGE}, which is missing from the manifest",
        )


def verify_installed(manifest, inventory):
    installed = {}
    for row in inventory.read_text(encoding="utf-8").splitlines():
        name, version, *_ = row.split("\t")
        installed[name.partition(":")[0]] = version
    pinned = {item["package"]: item["version"] for item in manifest["packages"]}
    require(DEFAULTS_PACKAGE not in installed or DEFAULTS_PACKAGE in pinned,
            f"the image installed an unpinned {DEFAULTS_PACKAGE} package")
    for name, version in pinned.items():
        require(installed.get(name) == version, f"the image did not install the pinned version of {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["validate", "packages", "installed", "upstream", "value"])
    parser.add_argument("input")
    parser.add_argument("output", nargs="?")
    args = parser.parse_args()
    if args.command == "validate":
        validate_release_manifest(Path(args.input))
    elif args.command == "packages":
        fetch_packages(validate_release_manifest(Path(args.input)), Path(args.output))
    elif args.command == "installed":
        verify_installed(validate_release_manifest(Path(args.input)), Path(args.output))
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

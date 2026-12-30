#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Resolve public component manifests and preserve the exact triggering release."""

import argparse
import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from inputs import (
    COHORT,
    GROUPED,
    CONTROLLER_KEYS,
    CROSSPOINT,
    EXTERNAL_PACKAGES,
    EXTERNAL_PUBLISHERS,
    FACADE,
    MEDIA,
    OWNERS,
    PROVIDERS,
    asterisk_package,
    check_management_publisher,
    check_minimum_versions,
    fetch_verified,
    read_json,
    require,
    required_providers,
    sha_ok,
    validate_release_manifest,
)

ASSET = "release-manifest.json"
CATALOG_PUBLISHER = "cpeter1207/rpt-advanced-language-packs"
ROOT = Path(__file__).resolve().parents[1]
CONTROLLER = "cpeter1207/rpt_advanced"
EXTERNAL_REPOS = set(EXTERNAL_PUBLISHERS.values())


def api(path):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request("https://api.github.com" + path, headers=headers), timeout=40) as response:
        return json.load(response)


def manifest_asset(release):
    return next((asset for asset in release["assets"] if asset["name"] == ASSET), None)


def publisher_scope(key):
    owner, name, *unit = key.split("/")
    return f"{owner}/{name}", unit[0] if unit else ("en-us" if key == CATALOG_PUBLISHER else "")


def select_release(key, tag):
    repository, scope = publisher_scope(key)
    version = r"v1\.[0-9]+\.[0-9]+" if repository == CATALOG_PUBLISHER else r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.]+)?"
    scoped_tag = re.escape(scope) + "/" + version
    mixed = repository in {CONTROLLER, "cpeter1207/rpt-advanced-media", "cpeter1207/rpt-advanced-api"}
    if tag:
        if mixed and not scope:
            require(re.fullmatch(version, tag), "invalid service tag")
        if scope:
            require(re.fullmatch(scoped_tag, tag), "invalid scoped component tag")
        release = api(f"/repos/{repository}/releases/tags/{urllib.parse.quote(tag, safe='')}")
        require(not release["draft"], f"the requested release is a draft: {repository}")
        return release
    releases = api(f"/repos/{repository}/releases?per_page=100")
    if scope or mixed:
        page = 1
        batch = releases
        while len(batch) == 100:
            page += 1
            batch = api(f"/repos/{repository}/releases?per_page=100&page={page}")
            releases = releases + batch
        releases = [row for row in releases if re.fullmatch(scoped_tag if scope else version, row["tag_name"])]
    published = [
        release for release in releases
        if not release["draft"] and release["published_at"] and manifest_asset(release)
    ]
    require(published, f"no public release with {ASSET} in {repository}")
    return max(published, key=lambda release: release["published_at"])


def combine(partials):
    packages = {}
    sources = {}
    for repository, partial in partials:
        source = repository.lower().replace("/", ".")
        sources[source] = partial["sources"][publisher_scope(repository)[0]]
        for item in partial["packages"]:
            name = item["package"]
            # This image runs the standalone controller, not the Asterisk host.
            if asterisk_package(name):
                continue
            if not (name in COHORT or name in PROVIDERS or (name == "rpt-advanced-doc" and repository == CONTROLLER_KEYS[name])
                    or name.startswith(("lib", "rptadv-")) and not name.endswith(("-dev", "-dbg", "-dbgsym"))):
                continue
            require(name not in packages, f"{name} is published by multiple configured components")
            packages[name] = dict(item, source=source)
    # External SIP builds no longer bundle Sofia. Keep the runtime with the
    # original controller release that shipped its corresponding source.
    if "librptadv-sip-adapter2" in packages and "libsofia-sip-ua0" not in packages:
        sofia = validate_release_manifest(ROOT / "inputs/sofia.json", component=(CONTROLLER, "v0.1.0-alpha36"))
        runtime, = sofia["packages"]
        require(runtime["package"] == "libsofia-sip-ua0", "wrong Sofia runtime")
        sources["sofia"] = sofia["sources"][CONTROLLER]
        packages[runtime["package"]] = dict(runtime, source="sofia")
    used_sources = {item["source"] for item in packages.values()}
    return {"packages": [packages[name] for name in sorted(packages)],
            "sources": {name: sources[name] for name in sorted(used_sources)}}


def resolve(repositories, requested):
    check_management_publisher(repositories)
    requested_repo = requested.get("repository")
    grouped_keys = set(GROUPED.values()) | set(CONTROLLER_KEYS.values())
    if "/" in str(requested.get("tag", "")) and requested_repo in {publisher_scope(key)[0] for key in grouped_keys}:
        requested_repo += "/" + str(requested.get("tag", "")).split("/")[0]
    external_keys = {name: GROUPED.get(repo, repo) if GROUPED.get(repo) in repositories else repo
                     for name, repo in EXTERNAL_PUBLISHERS.items()}
    if requested:
        require(set(requested) == {"repository", "tag", "release_manifest", "manifest_sha256"}, "invalid release event")
        require(requested_repo in repositories, "component is outside the image inventory")
        require(requested["release_manifest"] == ASSET and sha_ok(requested["manifest_sha256"]), "invalid manifest pin")
        tag_pattern = r"en-us/v1\.[0-9]+\.[0-9]+" if requested_repo == CATALOG_PUBLISHER else r"v?[0-9][a-zA-Z0-9.+_~-]*"
        if requested_repo in grouped_keys:
            tag_pattern = re.escape(publisher_scope(requested_repo)[1]) + "/" + tag_pattern
        require(re.fullmatch(tag_pattern, requested["tag"]), "invalid release tag")

    with TemporaryDirectory() as directory:
        partials = []
        cohort = {}
        require(repositories.count(CONTROLLER) == 1, "missing or duplicate controller publisher")
        external = set()
        floors = {}
        active = set()
        for repository in sorted(repositories, key=lambda repo: repo != CONTROLLER):
            if repository in external_keys.values() and repository not in active:
                require(repository != requested_repo, "component is inactive for this controller")
                continue
            required_tag = requested["tag"] if repository == requested_repo else None
            release = select_release(repository, required_tag)
            require(not required_tag or release["tag_name"] == required_tag, "release tag mismatch")
            asset = manifest_asset(release)
            require(asset is not None, f"no manifest asset for {repository} {release['tag_name']}")
            claimed = (asset.get("digest") or "").removeprefix("sha256:")
            if repository == requested_repo:
                require(not claimed or claimed == requested["manifest_sha256"], "manifest event digest mismatch")
                claimed = requested["manifest_sha256"]
            require(sha_ok(claimed), f"missing release-manifest digest for {repository}")
            tag = release["tag_name"]
            publisher, _ = publisher_scope(repository)
            approved_prefix = f"https://github.com/{publisher}/releases/download/{urllib.parse.quote(tag, safe='')}/"
            url = asset["browser_download_url"]
            require(url in {approved_prefix + ASSET, approved_prefix.replace("%2F", "/") + ASSET},
                    f"unexpected release URL: {repository}")
            path = Path(directory) / f"{asset['id']}.json"
            fetch_verified(url, claimed, path)
            partial = validate_release_manifest(path, component=(publisher, tag))
            if repository == CONTROLLER:
                packages = {p["package"]: p for p in partial["packages"]}
                for owner in OWNERS:
                    require(owner in packages, f"missing owner package: {owner}")
                    item = packages[owner]
                    binary = Path(directory) / f"{owner}.deb"
                    fetch_verified(item["url"], item["sha256"], binary)
                    external.update(required_providers(owner, binary, floors=floors))
                if MEDIA in external:
                    external.update({CROSSPOINT, FACADE})
                active = {external_keys[name] for name in external}
                require(active.issubset(repositories), "missing provider publisher")
            partials.append((repository, partial))
            cohort[repository] = {"tag": tag, "manifest_sha256": claimed,
                                  "published_at": release["published_at"]}
    combined = combine(partials)
    selected = {item["package"] for item in combined["packages"]} & EXTERNAL_PACKAGES
    require(selected == external, "incomplete provider selection")
    check_minimum_versions({item["package"]: item["version"] for item in combined["packages"]}, floors)
    return combined, cohort


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cohort", type=Path, required=True)
    args = parser.parse_args()
    repositories = read_json(ROOT / "inputs/components.json")
    require(isinstance(repositories, list) and all(
        (repo in GROUPED.values() or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)) for repo in repositories
    ), "invalid component inventory")
    event = read_json(args.event) if args.event else {}
    manifest, cohort = resolve(repositories, event.get("client_payload", {}))
    for path, value in ((args.output, manifest), (args.cohort, cohort)):
        path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    validate_release_manifest(args.output)


if __name__ == "__main__":
    main()

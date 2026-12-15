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
    check_management_publisher,
    fetch_verified,
    read_json,
    require,
    sha_ok,
    validate_release_manifest,
)

ASSET = "release-manifest.json"
ROOT = Path(__file__).resolve().parents[1]


def api(path):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request("https://api.github.com" + path, headers=headers), timeout=40) as response:
        return json.load(response)


def manifest_asset(release):
    return next((asset for asset in release["assets"] if asset["name"] == ASSET), None)


def select_release(repository, tag):
    if tag:
        release = api(f"/repos/{repository}/releases/tags/{urllib.parse.quote(tag, safe='')}")
        require(not release["draft"], f"the requested release is a draft: {repository}")
        return release
    releases = api(f"/repos/{repository}/releases?per_page=100")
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
        sources[source] = partial["sources"][repository]
        for item in partial["packages"]:
            name = item["package"]
            # This image runs the standalone controller, not the Asterisk host.
            if name.startswith("librptadv-control-asterisk-adapter"):
                continue
            if not (name in COHORT
                    or name.startswith(("lib", "rptadv-")) and not name.endswith(("-dev", "-dbg", "-dbgsym"))):
                continue
            require(name not in packages, f"{name} is published by multiple configured components")
            packages[name] = dict(item, source=source)
    used_sources = {item["source"] for item in packages.values()}
    return {"packages": [packages[name] for name in sorted(packages)],
            "sources": {name: sources[name] for name in sorted(used_sources)}}


def resolve(repositories, requested):
    check_management_publisher(repositories)
    requested_repo = requested.get("repository")
    if requested:
        require(set(requested) == {"repository", "tag", "release_manifest", "manifest_sha256"}, "invalid release event")
        require(requested_repo in repositories, "component is outside the image inventory")
        require(requested["release_manifest"] == ASSET and sha_ok(requested["manifest_sha256"]), "invalid manifest pin")
        require(re.fullmatch(r"v?[0-9][a-zA-Z0-9.+_~-]*", requested["tag"]), "invalid release tag")

    with TemporaryDirectory() as directory:
        partials = []
        cohort = {}
        for repository in repositories:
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
            approved_prefix = f"https://github.com/{repository}/releases/download/{urllib.parse.quote(tag, safe='')}/"
            url = asset["browser_download_url"]
            require(url.startswith(approved_prefix), f"unexpected release URL: {repository}")
            path = Path(directory) / f"{asset['id']}.json"
            fetch_verified(url, claimed, path)
            partial = validate_release_manifest(path, component=(repository, tag))
            partials.append((repository, partial))
            cohort[repository] = {"tag": tag, "manifest_sha256": claimed,
                                  "published_at": release["published_at"]}
    return combine(partials), cohort


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cohort", type=Path, required=True)
    args = parser.parse_args()
    repositories = read_json(ROOT / "inputs/components.json")
    require(isinstance(repositories, list) and all(
        re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) for repo in repositories
    ), "invalid component inventory")
    event = read_json(args.event) if args.event else {}
    manifest, cohort = resolve(repositories, event.get("client_payload", {}))
    for path, value in ((args.output, manifest), (args.cohort, cohort)):
        path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    validate_release_manifest(args.output)


if __name__ == "__main__":
    main()

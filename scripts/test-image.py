#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Test component pins and first-boot credential generation without mounting a disk."""

import base64
import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import inputs
from inputs import validate_release_manifest

ROOT = Path(__file__).resolve().parents[1]
PROVISION = ROOT / "overlay/usr/local/libexec/rpt-advanced-image/provision.py"
spec = importlib.util.spec_from_file_location("image_provision", PROVISION)
provision = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provision)
release_spec = importlib.util.spec_from_file_location("image_release", ROOT / "scripts/resolve-release.py")
release = importlib.util.module_from_spec(release_spec)
release_spec.loader.exec_module(release)


page_spec = importlib.util.spec_from_file_location("download_page", ROOT / "scripts/download-page.py")
page = importlib.util.module_from_spec(page_spec)
page_spec.loader.exec_module(page)


class ImagerCatalog(unittest.TestCase):
    def test_catalog_imports_the_exact_release_image(self):
        tag = "image-73-2"
        raw_hash = "1" * 64
        catalog = page.catalog(tag, "2026-12-10", raw_hash, 2_000_000_000, 460_000_000)
        images = catalog["os_list"]
        self.assertEqual(len(images), 1)
        image = images[0]
        self.assertEqual(image["url"], f"{page.REPO}/releases/download/{tag}/{page.NAME}")
        self.assertEqual(image["extract_sha256"], raw_hash)
        self.assertEqual(image["extract_size"], 2_000_000_000)
        self.assertEqual(image["image_download_size"], 460_000_000)
        self.assertEqual(image["init_format"], "cloudinit-rpi")
        self.assertEqual(image["release_date"], "2026-12-10")
        devices = catalog["imager"]["devices"]
        self.assertEqual({d["name"]: d["tags"] for d in devices}, {
            "Raspberry Pi 5": ["pi5-64bit"],
            "Raspberry Pi 500": ["pi5-64bit"],
            "Raspberry Pi 500+": ["pi5-64bit"],
            "Raspberry Pi Compute Module 5": ["pi5-64bit"],
            "Raspberry Pi 4": ["pi4-64bit"],
            "Raspberry Pi 400": ["pi4-64bit"],
            "Raspberry Pi Compute Module 4": ["pi4-64bit"],
            "Raspberry Pi Compute Module 4S": ["pi4-64bit"],
            "Raspberry Pi 3": ["pi3-64bit"],
            "Raspberry Pi 3 Model A+": ["pi3-64bit"],
            "Raspberry Pi 3 Model B": ["pi3-64bit"],
            "Raspberry Pi 3 Model B+": ["pi3-64bit"],
            "Raspberry Pi Zero 2 W": ["pi3-64bit"],
            "Raspberry Pi Compute Module Zero": ["pi3-64bit"],
            "Raspberry Pi Compute Module 3": ["pi3-64bit"],
            "Raspberry Pi Compute Module 3+": ["pi3-64bit"],
            "Raspberry Pi 2 Model B (rev 1.2 or 1.3 only)": ["pi2-64bit"],
        })
        self.assertEqual(len(devices), 17)
        self.assertEqual(image["devices"], ["pi5-64bit", "pi4-64bit", "pi3-64bit", "pi2-64bit"])
        self.assertEqual({tag for d in devices for tag in d["tags"]}, set(image["devices"]))
        html = page.render(tag, f"{'2' * 64}  {page.NAME}\n")
        self.assertIn("imager.json", html)
        self.assertIn("--repo", html)

    def test_catalog_rejects_invalid_image_metadata(self):
        for tag, digest, raw, packed in (
            ("latest", "a" * 64, 200, 100),
            ("image-1-1", "not a digest", 200, 100),
            ("image-1-1", "a" * 64, 0, 100),
            ("image-1-1", "a" * 64, 200, 0),
        ):
            with self.subTest(tag=tag, digest=digest, raw=raw, packed=packed), self.assertRaises(ValueError):
                page.catalog(tag, "2026-12-10", digest, raw, packed)


class ImageInputs(unittest.TestCase):
    def manifest(self, console="rpt-advanced-web-console", architecture="all"):
        rows = []
        for name, arch, repo in (
            ("rpt-advanced", "arm64", "rpt_advanced"),
            ("rpt-advanced-cli", "arm64", "rpt_advanced"),
            ("rpt-advanced-console", architecture, console),
            ("rpt-advanced-watchdog", "all", "rpt-advanced-watchdog"),
        ):
            rows.append({
                "package": name, "version": "0.1.0~alpha1", "architecture": arch,
                "sha256": "a" * 64, "source": "release",
                "url": f"https://github.com/cpeter1207/{repo}/releases/download/v0.1.0/{name}_{arch}.deb",
            })
        return {"packages": rows, "sources": {
            "release": {"url": "https://example.invalid/source.tar.gz", "sha256": "b" * 64}
        }}

    def test_requires_public_console_release_and_verifies_entire_cohort(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "packages.json"
            for args, failure in (
                ({"console": "rpt-advanced-console"}, "public release repository"),
                ({"architecture": "amd64"}, "wrong architecture"),
                ({}, ""),
            ):
                value = self.manifest(**args)
                manifest.write_text(json.dumps(value), encoding="utf-8")
                if failure:
                    with self.assertRaisesRegex(ValueError, failure):
                        validate_release_manifest(manifest)
                else:
                    self.assertEqual(validate_release_manifest(manifest), value)

    def test_requires_the_released_watchdog_package(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "packages.json"
            value = self.manifest()
            watchdog = value["packages"].pop()
            manifest.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "rpt-advanced-watchdog"):
                validate_release_manifest(manifest)

            value["packages"].append(dict(watchdog, url=watchdog["url"].replace(
                "/cpeter1207/rpt-advanced-watchdog/", "/other/watchdog/")))
            manifest.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "watchdog must come from its public release"):
                validate_release_manifest(manifest)

    def defaults(self, manifest):
        base = "https://github.com/cpeter1207/rpt-advanced-defaults/releases/download/v1.0.0/"
        source = "cpeter1207.rpt-advanced-defaults"
        manifest["sources"][source] = {"url": base + "rpt-advanced-defaults-1.0.0.tar.gz", "sha256": "b" * 64}
        row = {"package": "rpt-advanced-defaults", "version": "1.0.0-1", "architecture": "all",
               "url": base + "rpt-advanced-defaults_1.0.0-1_all.deb", "sha256": "b" * 64,
               "source": source}
        manifest["packages"].append(row)
        return row

    def test_validates_exact_defaults_pins_without_requiring_them_in_historical_manifests(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "packages.json"
            manifest = self.manifest()
            path.write_text(json.dumps(manifest))
            self.assertEqual(validate_release_manifest(path), manifest)
            row = self.defaults(manifest)
            path.write_text(json.dumps(manifest))
            self.assertEqual(validate_release_manifest(path), manifest)
            for field, value in (
                ("version", "1.0.1-1"),
                ("architecture", "arm64"),
                ("url", row["url"].replace("v1.0.0", "v2.0.0")),
                ("url", row["url"].replace("cpeter1207", "other")),
                ("sha256", "not-a-hash"),
                ("source", "release"),
            ):
                with self.subTest(field=field, value=value):
                    original = row[field]
                    row[field] = value
                    path.write_text(json.dumps(manifest))
                    with self.assertRaisesRegex(ValueError, "rpt-advanced-defaults"):
                        validate_release_manifest(path)
                    row[field] = original

    def test_pre_split_deb_may_omit_defaults_but_split_dependency_requires_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            pkg = work / "source/DEBIAN"
            pkg.mkdir(parents=True)
            local_deb = work / "rpt-product.deb"
            control = ("Package: librptadv-product3\nVersion: 0.1.0~alpha1\nArchitecture: arm64\n"
                       "Maintainer: Image Tests <tests@example.invalid>\nDescription: Test fixture\n")
            row = dict(self.manifest()["packages"][0], package="librptadv-product3",
                       url="https://example.invalid/rpt-product.deb")
            manifest = {"packages": [row], "sources": {}}

            def materialize(url, digest, target):
                self.assertEqual(hashlib.sha256(local_deb.read_bytes()).hexdigest(), digest)
                target.write_bytes(local_deb.read_bytes())

            for relationship in ("", "Depends: libc6, rpt-advanced-defaults (>= 1.0.0-1)\n",
                                 "Pre-Depends: rpt-advanced-defaults:any (>= 1.0.0-1)\n"):
                with self.subTest(relationship=relationship):
                    (pkg / "control").write_text(control + relationship)
                    subprocess.run(["dpkg-deb", "--build", work / "source", local_deb],
                                   check=True, capture_output=True)
                    row["sha256"] = hashlib.sha256(local_deb.read_bytes()).hexdigest()
                    with tempfile.TemporaryDirectory() as dest, patch.object(inputs, "fetch_verified", materialize):
                        if relationship:
                            with self.assertRaisesRegex(ValueError, "rpt-advanced-defaults.*manifest"):
                                inputs.fetch_packages(manifest, Path(dest) / "debs")
                        else:
                            inputs.fetch_packages(manifest, Path(dest) / "debs")

    def test_installed_defaults_match_the_manifest_or_are_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.manifest()
            inventory = Path(directory) / "inventory.tsv"
            original = "".join(f"{r['package']}\t{r['version']}\tfixture\t0.1\n"
                               for r in manifest["packages"])
            inventory.write_text(original)
            inputs.verify_installed(manifest, inventory)
            installed_default = "rpt-advanced-defaults\t1.0.0-1\tfixture\t1.0.0-1\n"
            inventory.write_text(original + installed_default)
            with self.assertRaisesRegex(ValueError, "unpinned rpt-advanced-defaults"):
                inputs.verify_installed(manifest, inventory)
            row = self.defaults(manifest)
            inputs.verify_installed(manifest, inventory)
            for replacement in ("", installed_default.replace(row["version"], "1.0.1-1")):
                inventory.write_text(original + replacement)
                with self.assertRaisesRegex(ValueError, "pinned version of rpt-advanced-defaults"):
                    inputs.verify_installed(manifest, inventory)

    def test_defaults_resolver_ignores_newer_incompatible_major(self):
        repository = "cpeter1207/rpt-advanced-defaults"
        def listed(tag, date):
            return {"tag_name": tag, "published_at": date, "draft": False,
                    "assets": [{"name": "release-manifest.json"}]}
        versions = [listed("v1.0.0", "2026-12-01"), listed("v1.0.10", "2026-12-02"),
                    listed("v1.0.9", "2026-12-03"), listed("v2.0.0", "2026-12-04")]
        with patch.object(release, "api", return_value=versions):
            self.assertEqual(release.select_release(repository, None)["tag_name"], "v1.0.10")
        with patch.object(release, "api", return_value=versions[-1]), self.assertRaisesRegex(ValueError, "v1"):
            release.select_release(repository, "v2.0.0")

    def test_signed_archive_requires_exact_defaults_and_trusted_key(self):
        # Public cert and clearsigned metadata from a discarded test-only key.
        fixture = json.loads((ROOT / "scripts/fixtures/signed-defaults-index.json").read_text())
        expected = self.defaults(self.manifest())
        relative = "main/binary-arm64/Packages.gz"
        run = subprocess.run

        def verify_at_fixture_time(command, **options):
            return run([command[0], "--faked-system-time", "20261212T000000!", *command[1:]], **options)

        for row, architecture, signer, error in (
            (expected, "all", fixture["fingerprint"], None),
            (dict(expected, version="1.0.1-1"), "all", fixture["fingerprint"], "not yet in signed ARM64 APT"),
            (dict(expected, sha256="c" * 64), "all", fixture["fingerprint"], "differs from signed ARM64 APT"),
            (expected, "arm64", fixture["fingerprint"], "differs from signed ARM64 APT"),
            (expected, "all", "f" * 40, "trusted archive key"),
        ):
            def archive(url, target):
                data = fixture["keyring"] if url.endswith(".gpg") else fixture[architecture]["release"]
                target.write_bytes(base64.b64decode(data))

            def index(url, digest, target):
                packages = base64.b64decode(fixture[architecture]["packages"])
                self.assertTrue(url.endswith(relative))
                self.assertEqual(digest, hashlib.sha256(packages).hexdigest())
                target.write_bytes(packages)

            with self.subTest(error=error), patch.multiple(
                release, APT_SIGNER=signer, download_archive_file=archive, fetch_verified=index
            ), patch.object(release.subprocess, "run", verify_at_fixture_time):
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        release.verify_signed_defaults(row)
                else:
                    self.assertRegex(release.verify_signed_defaults(row), "^[a-f0-9]{64}$")

    def test_rejects_ambiguity_and_missing_corresponding_source(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "packages.json"
            value = self.manifest()
            value["packages"].append(value["packages"][0])
            manifest.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate package"):
                validate_release_manifest(manifest)
            value["packages"].pop()
            value["packages"][0]["source"] = "missing"
            manifest.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "missing corresponding source"):
                validate_release_manifest(manifest)

    def test_appliance_keys_are_unique_and_restart_keeps_them(self):
        ca_public = []
        auth_keys = []
        previous_mode = os.umask(0o077)
        try:
            for hostname in ("first.local", "second.local"):
                with tempfile.TemporaryDirectory() as directory:
                    cfg = Path(directory)
                    credentials = cfg / "credentials"
                    with patch.multiple(provision, CONFIG=cfg, CREDENTIALS=credentials):
                        provision.make_certificates(hostname)
                        ca = credentials / "ca.pem"
                        store_key = credentials / provision.STORE_KEY
                        ca_public.append(ca.read_bytes())
                        auth_keys.append(store_key.read_bytes())
                        self.assertEqual(len(auth_keys[-1]), 32)
                        self.assertEqual(store_key.stat().st_mode & 0o077, 0)
                        self.assertEqual((credentials / "root.key").stat().st_mode & 0o077, 0)
                        active = credentials / "active"
                        subprocess.run(
                            ["openssl", "verify", "-CAfile", ca, "-untrusted", active / "issuer.pem",
                             "-verify_hostname", hostname, active / "frontend.pem"], check=True, capture_output=True,
                        )
                        subprocess.run(
                            ["openssl", "verify", "-CAfile", ca, "-untrusted", active / "issuer.pem",
                             "-purpose", "sslclient", active / "proxy-leaf.pem", active / "operator-leaf.pem"],
                            check=True, capture_output=True,
                        )
                        provision.make_certificates(hostname)
                        self.assertEqual(store_key.read_bytes(), auth_keys[-1])
                        self.assertEqual(ca.read_bytes(), ca_public[-1])
        finally:
            os.umask(previous_mode)
        self.assertNotEqual(ca_public[0], ca_public[1])
        self.assertNotEqual(auth_keys[0], auth_keys[1])

    def test_first_boot_and_renewal_share_one_trusted_root(self):
        from time import time

        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory)
            credentials = cfg / "credentials"
            with patch.multiple(provision, CONFIG=cfg, CREDENTIALS=credentials):
                provision.make_certificates("radio.local")
                active = credentials / "active"
                self.assertTrue(active.is_symlink(), "renewal needs a replaceable certificate generation")
                ca = credentials / "ca.pem"
                root = ca.read_bytes()
                store_key = (credentials / provision.STORE_KEY).read_bytes()
                first = active.resolve()
                first_cert = (first / "frontend.pem").read_bytes()

                self.assertFalse(provision.certificates_due())
                self.assertFalse(provision.certificates_due(now=time() + 89 * 86400))
                self.assertTrue(provision.certificates_due(now=time() + 90 * 86400))
                provision.make_certificates("radio.local", renew=True)
                self.assertNotEqual(active.resolve(), first)
                self.assertNotEqual((active / "frontend.pem").read_bytes(), first_cert)
                self.assertNotEqual((active / "issuer.pem").read_bytes(), (first / "issuer.pem").read_bytes())
                self.assertEqual(ca.read_bytes(), root)
                self.assertEqual((credentials / provision.STORE_KEY).read_bytes(), store_key)
                for name, identity in (("frontend", "radio.local"), ("server-leaf", "localhost")):
                    subprocess.run([
                        "openssl", "verify", "-CAfile", ca, "-untrusted", active / "issuer.pem",
                        "-verify_hostname", identity, active / (name + ".pem"),
                    ], check=True, capture_output=True)
                for name in ("operator-leaf", "proxy-leaf"):
                    subprocess.run([
                        "openssl", "verify", "-CAfile", ca, "-untrusted", active / "issuer.pem",
                        "-purpose", "sslclient", active / (name + ".pem"),
                    ], check=True, capture_output=True)

    def test_standalone_image_excludes_the_optional_asterisk_adapter(self):
        controller = "cpeter1207/rpt_advanced"
        rows = self.manifest()["packages"][:2]
        rows += [dict(rows[0], package=name) for name in (
            "app-rpt-advanced", "librptadv-control-asterisk-adapter1",
            "librptadv-control-standalone-adapter1",
        )]
        manifest = {"packages": rows, "sources": {controller: {}}}
        combined = release.combine([(controller, manifest)])
        self.assertEqual(
            {row["package"] for row in combined["packages"]},
            {"rpt-advanced", "rpt-advanced-cli", "librptadv-control-standalone-adapter1"},
        )

    def test_release_dispatch_pins_the_requested_component(self):
        controller = "cpeter1207/rpt_advanced"
        console = "cpeter1207/rpt-advanced-web-console"
        watchdog = "cpeter1207/rpt-advanced-watchdog"
        defaults = "cpeter1207/rpt-advanced-defaults"
        pins = {controller: "v0.1.0", console: "v0.2.0", watchdog: "v0.1.0-alpha1",
                defaults: "v1.0.0"}
        manifest = self.manifest()
        expected = self.defaults(manifest)
        requested = {
            "repository": defaults, "tag": pins[defaults],
            "release_manifest": "release-manifest.json", "manifest_sha256": "a" * 64,
        }

        def select(repository, tag):
            self.assertEqual(tag, pins[defaults] if repository == defaults else None)
            return {
                "tag_name": pins[repository],
                "published_at": "2026-12-03T00:00:00Z",
                "assets": [{
                    "id": list(pins).index(repository) + 10,
                    "name": "release-manifest.json", "digest": "sha256:" + "a" * 64,
                    "browser_download_url": f"https://github.com/{repository}/releases/download/{pins[repository]}/release-manifest.json",
                }],
            }

        def fetch(url, digest, target, *, wrong_tag=None, wrong_source=False, omit_default=False):
            self.assertEqual(digest, "a" * 64)
            repository = next(repo for repo in pins if url.startswith(f"https://github.com/{repo}/"))
            base = f"https://github.com/{repository}/releases/download/{pins[repository]}"
            rows = [row for row in manifest["packages"] if row["url"].startswith(f"https://github.com/{repository}/")]
            if omit_default and repository == defaults:
                rows = []
            source_url = manifest["sources"][expected["source"]]["url"] if repository == defaults else f"{base}/source.tar.gz"
            target.write_text(json.dumps({
                "repository": repository,
                "tag": wrong_tag or pins[repository],
                "packages": [
                    dict(row, url=row["url"] if repository == defaults else
                         f"{base}/{row['package']}_{row['architecture']}.deb", source=repository)
                    for row in rows
                ],
                "sources": {
                    repository: {
                        "url": source_url if not wrong_source else "https://example.invalid/source.tar.gz",
                        "sha256": "b" * 64,
                    },
                },
            }), encoding="utf-8")

        with patch.multiple(release, select_release=select, fetch_verified=fetch), patch.object(
            release, "verify_signed_defaults", return_value="c" * 64
        ) as verify:
            packages, cohort = release.resolve(list(pins), requested)
            verify.assert_called_once_with(expected)
            self.assertEqual(cohort[controller]["tag"], "v0.1.0")
            self.assertEqual(cohort[console]["tag"], "v0.2.0")
            self.assertEqual(cohort[watchdog]["tag"], "v0.1.0-alpha1")
            self.assertEqual(cohort[defaults], {"tag": "v1.0.0", "manifest_sha256": "a" * 64,
                                               "published_at": "2026-12-03T00:00:00Z",
                                               "signed_apt_index_sha256": "c" * 64})
            self.assertEqual(next(row for row in packages["packages"] if row["package"] == expected["package"]),
                             expected)
            self.assertEqual({row["package"] for row in packages["packages"]},
                             {"rpt-advanced", "rpt-advanced-cli", "rpt-advanced-console",
                              "rpt-advanced-watchdog", "rpt-advanced-defaults"})
            self.assertEqual(set(packages["sources"]), {
                "cpeter1207.rpt_advanced", "cpeter1207.rpt-advanced-web-console", "cpeter1207.rpt-advanced-watchdog",
                "cpeter1207.rpt-advanced-defaults",
            })
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                release.resolve(list(pins), dict(requested, manifest_sha256="b" * 64))

        with patch.object(release, "select_release", select):
            for overrides, error in (
                ({"wrong_tag": "v9.0.0"}, "manifest identifies a different release"),
                ({"wrong_source": True}, "source asset does not belong to the release"),
                ({"omit_default": True}, "missing required.*rpt-advanced-defaults"),
            ):
                def bad_fetch(url, digest, target):
                    fetch(url, digest, target, **overrides)

                with patch.object(release, "fetch_verified", bad_fetch):
                    with self.assertRaisesRegex(ValueError, error):
                        release.resolve(list(pins), requested)


if __name__ == "__main__":
    unittest.main()

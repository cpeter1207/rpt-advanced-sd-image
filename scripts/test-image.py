#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Test component pins and first-boot credential generation without mounting a disk."""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from email import message_from_string
from pathlib import Path
from unittest.mock import patch

from inputs import validate_release_manifest, verify_archive_versions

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


class FirstBootApt(unittest.TestCase):
    def test_update_and_upgrade_are_retried_then_skipped_after_completion(self):
        update = "-o APT::Update::Error-Mode=any update"
        upgrade = "-o DPkg::Lock::Timeout=60 -o Dpkg::Options::=--force-confold --with-new-pkgs -y upgrade"
        helper = ROOT / "overlay/usr/local/libexec/rpt-advanced-image/first-boot-apt"
        for failed_step, first_calls in (("update", [update]), ("upgrade", [update, upgrade])):
            with self.subTest(failed_step=failed_step), tempfile.TemporaryDirectory() as directory:
                state = Path(directory)
                bin_dir = state / "bin"
                bin_dir.mkdir()
                apt_get = bin_dir / "apt-get"
                shutil.copyfile(ROOT / "scripts/first-boot-apt-stub.sh", apt_get)
                apt_get.chmod(0o755)
                env = dict(os.environ, DEBIAN_FRONTEND="noninteractive",
                           STATE_DIRECTORY=str(state), PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
                (state / f"fail-{failed_step}").touch()
                marker = state / "complete"
                trace = state / "apt-calls"
                attempted = subprocess.run(["sh", helper], env=env, capture_output=True)
                self.assertEqual(attempted.returncode, 100, attempted.stderr)
                self.assertFalse(marker.exists())
                self.assertEqual(trace.read_text().splitlines(), first_calls)

                subprocess.run(["sh", helper], env=env, check=True)
                self.assertTrue(marker.is_file())
                self.assertEqual(trace.read_text().splitlines(), first_calls + [update, upgrade])

                subprocess.run(["sh", helper], env=env, check=True)
                self.assertEqual(trace.read_text().splitlines(), first_calls + [update, upgrade])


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
    def test_archive_must_offer_every_manifest_package_at_its_installed_version_or_newer(self):
        packages = [
            {"package": "rpt-advanced-defaults", "version": "1.0.0-1"},
            {"package": "librptadv-new-component1", "version": "1.0.0~alpha9-1"},
        ]
        source = "https://cpeter1207.github.io/USBRadioPlus trixie/main arm64 Packages"
        defaults = f"rpt-advanced-defaults | 1.0.0-1 | {source}\n"
        old_library = f"librptadv-new-component1 | 1.0.0~alpha8-1 | {source}\n"
        new_library = f"librptadv-new-component1 | 1.0.0~alpha10-1 | {source}\n"
        verify_archive_versions(packages, defaults + old_library + new_library)
        for listing in (defaults, defaults + old_library, defaults + new_library.replace("trixie", "bookworm")):
            with self.subTest(listing=listing), self.assertRaisesRegex(ValueError, "librptadv-new-component1"):
                verify_archive_versions(packages, listing)

    def test_image_apt_source_uses_the_pinned_project_archive_key(self):
        overlay = ROOT / "overlay"
        source = overlay / "etc/apt/sources.list.d/usbradioplus.sources"
        keyring = "/usr/share/keyrings/usbradioplus-archive-keyring.asc"
        self.assertEqual(dict(message_from_string(source.read_text(encoding="ascii"))), {
            "Types": "deb",
            "URIs": "https://cpeter1207.github.io/USBRadioPlus",
            "Suites": "trixie",
            "Components": "main",
            "Architectures": "arm64",
            "Signed-By": keyring,
        })
        key = (overlay / keyring.lstrip("/")).read_text(encoding="ascii")
        self.assertEqual(hashlib.sha256(key.encode("ascii")).hexdigest(),
                         "fff1f25bf2581b260671c38c09907f4a7ad335a7113fc0cadf65ca091d775240")

    def manifest(self, console="rpt-advanced-web-console", architecture="all"):
        rows = []
        for name, arch, repo in (
            ("rpt-advanced", "arm64", "rpt_advanced"),
            ("rpt-advanced-cli", "arm64", "rpt_advanced"),
            ("rpt-advanced-console", architecture, console),
            ("rpt-advanced-defaults", "all", "rpt-advanced-defaults"),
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

    def test_requires_the_released_factory_defaults(self):
        repository = "cpeter1207/rpt-advanced-defaults"
        inventory = json.loads((ROOT / "inputs/components.json").read_text(encoding="utf-8"))
        self.assertIn(repository, inventory)
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "packages.json"
            value = self.manifest()
            defaults = next(row for row in value["packages"] if row["package"] == "rpt-advanced-defaults")
            value["packages"].remove(defaults)
            manifest.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "missing required all package: rpt-advanced-defaults"):
                validate_release_manifest(manifest)

            value["packages"].append(dict(defaults, url=defaults["url"].replace(repository, "other/defaults")))
            manifest.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "defaults must come from its public release"):
                validate_release_manifest(manifest)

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
        defaults = "cpeter1207/rpt-advanced-defaults"
        watchdog = "cpeter1207/rpt-advanced-watchdog"
        pins = {controller: "v0.1.0", console: "v0.2.0", defaults: "v1.0.0", watchdog: "v0.1.0-alpha1"}
        manifest = self.manifest()
        requested = {
            "repository": controller, "tag": pins[controller],
            "release_manifest": "release-manifest.json", "manifest_sha256": "a" * 64,
        }

        def select(repository, tag):
            self.assertEqual(tag, pins[controller] if repository == controller else None)
            return {
                "tag_name": pins[repository],
                "published_at": "2026-12-03T00:00:00Z",
                "assets": [{
                    "id": list(pins).index(repository) + 10,
                    "name": "release-manifest.json", "digest": "sha256:" + "a" * 64,
                    "browser_download_url": f"https://github.com/{repository}/releases/download/{pins[repository]}/release-manifest.json",
                }],
            }

        def fetch(url, digest, target, *, wrong_tag=None, wrong_source=False):
            self.assertEqual(digest, "a" * 64)
            repository = next(repo for repo in pins if url.startswith(f"https://github.com/{repo}/"))
            base = f"https://github.com/{repository}/releases/download/{pins[repository]}"
            rows = [row for row in manifest["packages"] if row["url"].startswith(f"https://github.com/{repository}/")]
            target.write_text(json.dumps({
                "repository": repository,
                "tag": wrong_tag or pins[repository],
                "packages": [
                    dict(row, url=f"{base}/{row['package']}_{row['architecture']}.deb", source=repository)
                    for row in rows
                ],
                "sources": {
                    repository: {
                        "url": f"{base}/source.tar.gz" if not wrong_source else "https://example.invalid/source.tar.gz",
                        "sha256": "b" * 64,
                    },
                },
            }), encoding="utf-8")

        with patch.object(release, "select_release", select), patch.object(release, "fetch_verified", fetch):
            packages, cohort = release.resolve(list(pins), requested)
            self.assertEqual(cohort[controller]["tag"], "v0.1.0")
            self.assertEqual(cohort[console]["tag"], "v0.2.0")
            self.assertEqual(cohort[defaults]["tag"], "v1.0.0")
            self.assertEqual(cohort[watchdog]["tag"], "v0.1.0-alpha1")
            self.assertEqual({row["package"] for row in packages["packages"]},
                             {row["package"] for row in manifest["packages"]})
            self.assertEqual(set(packages["sources"]), {
                "cpeter1207.rpt_advanced", "cpeter1207.rpt-advanced-web-console",
                "cpeter1207.rpt-advanced-defaults", "cpeter1207.rpt-advanced-watchdog",
            })
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                release.resolve(list(pins), dict(requested, manifest_sha256="b" * 64))

        with patch.object(release, "select_release", select):
            for overrides, error in (
                ({"wrong_tag": "v1.0.0"}, "manifest identifies a different release"),
                ({"wrong_source": True}, "source asset does not belong to the release"),
            ):
                def bad_fetch(url, digest, target):
                    fetch(url, digest, target, **overrides)

                with patch.object(release, "fetch_verified", bad_fetch):
                    with self.assertRaisesRegex(ValueError, error):
                        release.resolve(list(pins), requested)


if __name__ == "__main__":
    unittest.main()

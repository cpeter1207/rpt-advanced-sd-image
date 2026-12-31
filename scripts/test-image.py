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
from contextlib import nullcontext
from email import message_from_string
from functools import partial
from io import BytesIO
from itertools import cycle
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

import smoke_status

import inputs
from inputs import validate_release_manifest, verify_archive_versions

ROOT = Path(__file__).resolve().parents[1]
MANAGEMENT = "rpt-advanced-management"
CONTROLLER_DEBS = (
    "rpt-advanced", "rpt-advanced-cli", "librptadv-product3",
    "librptadv-file-adapter2", "librptadv-speech-adapter2",
    "librptadv-control-standalone-adapter1", "librptadv-resolver-adapter1",
    "librptadv-jitter-adapter1",
)
ASL_WORKER = "rpt-advanced-asl-gateway"
ASL_PUBLISHER = "cpeter1207/rpt-advanced-asl-gateway"
PCM_RUNTIME = "librptadv-gateway-pcm1"
GATEWAY_FLOORS = {
    ASL_WORKER: "0.1.0~alpha5-1",
    "rpt-advanced-webrtc-gateway": "0.1.0~alpha4-1",
    PCM_RUNTIME: "0.1.0~alpha4-1",
}
MANAGEMENT_PUBLISHER = "cpeter1207/rpt-advanced-management-releases"
MANAGEMENT_PREFIX = f"https://github.com/{MANAGEMENT_PUBLISHER}/releases/download/"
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


smoke_spec = importlib.util.spec_from_file_location("smoke_login", ROOT / "scripts/smoke-login.py")
smoke = importlib.util.module_from_spec(smoke_spec)
smoke_spec.loader.exec_module(smoke)


recovery_spec = importlib.util.spec_from_file_location("api_recovery", ROOT / "scripts/smoke-api-recovery.py")
recovery = importlib.util.module_from_spec(recovery_spec)
recovery_spec.loader.exec_module(recovery)


class ApiRecovery(unittest.TestCase):
    host_url = "https://fixture.local"

    def test_actual_image_harness_runs_the_disposable_guest_check(self):
        smoke = (ROOT / "scripts/smoke-image.sh").read_text()
        self.assertIn('sudo python3 -EsB /opt/rpt-image-smoke/smoke-api-recovery.py', smoke)
        self.assertIn('scripts/smoke_status.py', smoke)
        stopped = smoke.split("sudo systemctl stop rpt-advanced.service", 1)[1].split(
            "systemctl start rpt-advanced.service", 1)[0]
        self.assertIn("smoke-api-recovery.py --station-offline", stopped)

    def test_stopped_station_refuses_fresh_reads_without_serving_old_state(self):
        with patch.object(recovery, "connect") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 503
            response.read.return_value = b""
            recovery.station_offline()
            paths = [call.args[1] for call in connect.return_value.request.call_args_list]
            self.assertEqual(paths, ["/api/v1/health/", "/api/v1/status/snapshot/?site=true", "/api/v1/operations/"])
            for status, body in [(200, b"{}"), (502, b""), (503, b'{"active_revision":"old"}'),
                                 (503, b'{"snapshot_id":"old"}'), (503, b'{"requests":[]}')]:
                response.status, response.read.return_value = status, body
                with self.subTest(status=status, body=body), self.assertRaises(RuntimeError):
                    recovery.station_offline()

    def test_delegated_subscription_requires_a_close_or_eof_before_the_deadline(self):
        update = b"\x81\x02{}"
        for termination in (b"", b"\x88\x02\x03\xe8"):
            smoke_status.wait_closed(BytesIO(update + termination))
        with self.assertRaises(TimeoutError):
            smoke_status.wait_closed(BytesIO(update + update), seconds=0)
        for invalid in (b"\x81", b"\x81\x02x", b"\x81\x80", b"\x88\x01x"):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                smoke_status.wait_closed(BytesIO(invalid))

    def test_account_loss_retires_the_stream_and_reconnects_to_the_original_boot(self):
        revision = "12222222-1111-4111-8111-111111111111"

        def health():
            return BytesIO(json.dumps({"status": {"active_revision": revision}}).encode())

        for restored in ("first", "other"):
            with (
                self.subTest(restored=restored),
                patch.object(smoke, "browser_status") as status,
                patch.object(smoke.subprocess, "run") as run,
                patch.object(smoke.time, "sleep"),
            ):
                reader = BytesIO(b"\x88\x00")
                status.side_effect = [nullcontext(("first", reader)), nullcontext((restored, BytesIO()))]
                browser = Mock()
                unavailable = HTTPError(self.host_url, 503, "Offline", {}, BytesIO(b"{}"))
                browser.open.side_effect = [health(), unavailable, unavailable, health()]
                if restored == "first":
                    smoke.accounts_interruption(browser, self.host_url, None, None)
                else:
                    with self.assertRaisesRegex(SystemExit, "boot"):
                        smoke.accounts_interruption(browser, self.host_url, None, None)
                self.assertEqual(reader.tell(), 2)
                self.assertEqual([call.args[0][2] for call in run.call_args_list], ["stop", "start"])

    def test_recovery_fails_on_replay_wrong_revision_or_changed_boot(self):
        row = {"request": "original", "phase": "completed"}
        state = {"historical_activation": "confirmed", "active_revision": "new", "desired_revision": "new"}
        recovery.verify([row], "original", "completed", state, "old", "boot", "boot")
        for records, phase, health, boot in [
            ([], "completed", state, "boot"),
            ([row, row], "completed", state, "boot"),
            ([dict(row, request="other")], "completed", state, "boot"),
            ([dict(row, phase="running")], "completed", state, "boot"),
            ([row], "failed", state, "boot"),
            ([row], "completed", dict(state, desired_revision="different"), "boot"),
            ([row], "completed", dict(state, historical_activation="pending"), "boot"),
            ([row], "completed", dict(state, historical_activation="failed"), "boot"),
            ([row], "completed", dict(state, active_revision=None, desired_revision=None), "boot"),
            ([row], "completed", dict(state, active_revision="old", desired_revision="old"), "boot"),
            ([row], "completed", state, "restarted"),
        ]:
            with (
                self.subTest(records=records, phase=phase, health=health, boot=boot),
                self.assertRaises(RuntimeError),
            ):
                recovery.verify(records, "original", phase, health, "old", "boot", boot)

    def test_reconnect_requires_a_first_snapshot_and_bounded_server_frame(self):
        data = json.dumps({"type": "snapshot", "seq": "1", "boot_id": "station"}).encode()
        for width, marker in [(0, len(data)), (2, 126), (8, 127)]:
            payload = bytes([129, marker]) + (len(data).to_bytes(width) if width else b"") + data
            self.assertEqual(smoke_status.snapshot_frame(BytesIO(payload)), "station")
        for payload in [b"", bytes([129, 128]), bytes([1, 0]), bytes([129, 127]) + (8 << 20).to_bytes(8),
                        bytes([129, len(data)]) + data[:-2], bytes([129, len(data)]) + data.replace(b'"1"', b'"2"')]:
            with self.subTest(payload=payload), self.assertRaises(RuntimeError):
                smoke_status.snapshot_frame(BytesIO(payload))


class ManagementSmoke(unittest.TestCase):
    host = "https://fixture.local"
    root = "/api/v1/management/"
    operations = root + "operations/"
    boot = "12222222-1111-4111-8111-111111111111"
    request = "23333333-1111-4111-8111-111111111111"
    path = operations + boot + "/" + request + "/"

    def setUp(self):
        self.config = {"submitted": True, "action": {"action": "create_backup"}}
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(directory)))
        self.enterContext(patch.object(smoke, "uuid4", return_value=self.request))
        self.enterContext(patch.object(smoke.time, "sleep"))
        self.browser = Mock()
        self.cookies = [SimpleNamespace(name="__Host-rpt-csrf", value="a" * 32)]
        self.links = {"_links": {key: {"href": self.root + route} for key, route in (
            ("rpt:health", "health/"), ("describedby", "openapi.json"),
            ("rpt:backup-schedule", "backup-schedule/"), ("rpt:backup-destination", "backup-destination/"),
            ("rpt:operations", "operations/"))}}
        self.schedule = {"configuration": {"enabled": False, "at": ""}, "status": {"generation": "initial"}}
        self.ready = [self.links, {"status": {"worker": True}}, {"paths": {"health": {}}}, self.schedule,
                      {"configuration": {"kind": "local"}, "status": {"ready": True}}]

    def respond(self, *rows):
        def response(row):
            code, document = row if isinstance(row, tuple) else (200, row)
            data = BytesIO(json.dumps(document).encode())
            if code >= 400:
                return HTTPError(self.host, code, "fixture", {}, data)
            data.status = code
            return data
        self.browser.open.side_effect = [response(row) for row in rows]

    def operation(self, state, **fields):
        return {"_links": {"self": {"href": self.path}}, "configuration": self.config,
                "receipt": {"state": state, **fields}}

    def test_authenticated_discovery_waits_for_listener_and_worker_but_rejects_denial(self):
        self.respond((502, {}), self.links, {"status": {"worker": False}}, *self.ready)
        smoke.management(self.browser, self.cookies, self.host, "check")
        self.respond((403, {}), *self.ready)
        with self.assertRaises(HTTPError):
            smoke.management(self.browser, self.cookies, self.host, "check")
        self.respond(*[(502, {})] * 10)
        with self.assertRaisesRegex(SystemExit, "did not become ready"):
            smoke.management(self.browser, self.cookies, self.host, "check")

    def test_busy_retries_same_request_and_stale_schedule_write_changes_nothing(self):
        template = self.operations + self.boot + "/{request}/"
        busy = (409, {"error": {"code": "busy"}})
        self.respond(*self.ready, {"_links": {"rpt:request": {"href": template}}},
                     (403, {}), busy, (202, self.operation("queued")), self.operation("running"),
                     (412, {"error": {"code": "stale"}}), self.schedule)
        smoke.management(self.browser, self.cookies, self.host, "submit")
        writes = [call.args[0] for call in self.browser.open.call_args_list if call.args[0].get_method() == "PUT"]
        self.assertNotIn("X-csrf-token", writes[0].headers)
        self.assertEqual([(w.full_url, json.loads(w.data)) for w in writes[1:4]],
                         [(self.host + self.path, {"configuration": self.config})] * 3)
        self.assertEqual(writes[-1].full_url, self.host + self.root + "backup-schedule/")
        self.assertIn("If-match", writes[-1].headers)
        self.assertNotIn("If-none-match", writes[-1].headers)

    def test_only_busy_conflicts_are_retried_and_retries_are_bounded(self):
        for code, attempts in (("frozen", 1), ("busy", 6)):
            self.browser.reset_mock()
            self.respond(*[(409, {"error": {"code": code}})] * attempts)
            with self.assertRaises(HTTPError):
                smoke.put(self.browser, self.host + self.path, {}, {})
            self.assertEqual(self.browser.open.call_count, attempts)

    def test_offline_retry_must_preserve_successful_receipt_after_new_boot(self):
        (Path.home() / "smoke-backup").write_text(self.path)
        success = self.operation("succeeded", result={"backup_id": "original"})
        history = {"boot_id": self.request}
        self.respond(*self.ready, {"boot_id": self.boot})
        with self.assertRaisesRegex(SystemExit, "did not restart"):
            smoke.management(self.browser, self.cookies, self.host, "receipt")
        self.respond(*self.ready, history, self.operation("running"), success)
        smoke.management(self.browser, self.cookies, self.host, "receipt")
        stale = (412, {"error": {"code": "stale"}})
        self.respond(*self.ready, history, success, stale, success, success)
        smoke.management(self.browser, self.cookies, self.host, "offline")
        self.assertEqual(self.browser.open.call_args.args[0].full_url, self.host + self.path)
        changed = self.operation("succeeded", result={"backup_id": "different"})
        self.respond(*self.ready, history, success, stale, success, changed)
        with self.assertRaisesRegex(SystemExit, "receipt"):
            smoke.management(self.browser, self.cookies, self.host, "offline")
        self.respond(*self.ready, history, changed, stale, changed, changed)
        with self.assertRaisesRegex(SystemExit, "receipt"):
            smoke.management(self.browser, self.cookies, self.host, "offline")


class FirstBootApt(unittest.TestCase):
    @staticmethod
    def install_plan(pins):
        return "".join(f"Inst {name} ({version} project)\n" for name, version in
                       (pin.split("=", 1) for pin in pins))

    def test_checkpoint_publication_cannot_replace_an_existing_record(self):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory) / "pre-gateways.json"
            provision.put_json(record, {"revision": "original"}, create_only=True)
            initial = record.read_bytes()
            with self.assertRaises(FileExistsError):
                provision.put_json(record, {"revision": "later"}, create_only=True)
            self.assertEqual(record.read_bytes(), initial)
            self.assertEqual(record.stat().st_mode & 0o777, 0o600)

    def test_bootstrap_requires_a_new_image_marker_even_with_old_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            (config / "service").touch()
            (config / "identity").touch()
            with patch.multiple(provision, CONFIG=config, MANAGEMENT=config, RECOVERY_HOLD=config / "hold",
                                SERVICE=config / "service", IDENTITY=config / "identity"), \
                    patch.object(provision.pwd, "getpwuid", side_effect=KeyError) as lookup, \
                    patch.object(provision.os, "umask"), patch("builtins.print"), \
                    patch.object(provision, "run") as execute:
                provision.main()
                lookup.assert_not_called()
                (config / "first-boot").touch()
                provision.main()
                lookup.assert_called_once_with(1000)
                (config / "image-provisioned").touch()
                provision.main()
                lookup.assert_called_once()
                execute.assert_not_called()
                self.assertFalse((config / "enabled").exists())
        build = (ROOT / "scripts/build-image.sh").read_text()
        self.assertIn("/etc/rpt-advanced-management/first-boot", build)

    def test_background_apt_waits_for_management_enrolment_and_first_activation(self):
        apt = (ROOT / "overlay/etc/systemd/system/rpt-advanced-image-apt.service").read_text()
        self.assertIn("rpt-advanced-image-activate.service", apt)
        for marker in ("/etc/rpt_advanced/image-provisioned", "/etc/rpt-advanced-management/enabled",
                       "/var/lib/rpt-advanced/image-activated"):
            self.assertIn("ConditionPathExists=" + marker, apt)

    def test_replacement_card_can_defer_enrolment_for_local_key_import(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            hold = config / "rpt-advanced-recovery"
            hold.touch()
            (config / "first-boot").touch()
            with patch.multiple(provision, CONFIG=config, MANAGEMENT=config, RECOVERY_HOLD=hold,
                                SERVICE=config / "service", IDENTITY=config / "identity"), \
                    patch.object(provision.pwd, "getpwuid", side_effect=KeyError) as lookup, \
                    patch.object(provision.os, "umask"), patch("builtins.print"), \
                    patch.object(provision, "run") as execute:
                provision.main()
                lookup.assert_not_called()
                self.assertFalse((config / "enabled").exists())
                self.assertTrue((config / "first-boot").is_file())
                hold.unlink()
                provision.main()
                lookup.assert_called_once_with(1000)
                execute.assert_not_called()
        unit = (ROOT / "overlay/etc/systemd/system/rpt-advanced-image-provision.service").read_text()
        self.assertIn("ConditionPathExists=!/boot/firmware/rpt-advanced-recovery", unit)
        self.assertEqual(provision.RECOVERY_HOLD, Path("/boot/firmware/rpt-advanced-recovery"))

    def test_checkpoint_admits_the_disabled_already_updated_package_pair_only(self):
        import migrate_image as migration

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for filename in ("complete", "image-provisioned", "root.key", "ca.pem"):
                (root / filename).touch()
            provision.put_json(root / "identity", {"id": "test-id", "host": "test.local"})
            provision.put_json(root / "service", {
                "store_uuid": "test-id", "store_path": str(provision.STORE), "write_key_id": "initial"})
            provision.write(root / "rpt-advanced.aead.initial", os.urandom(32))
            with (
                patch.object(migration, "CHECKPOINT", root / "previous"),
                patch.multiple(migration.image, CONFIG=root, MANAGEMENT=root, SERVICE=root / "service",
                               IDENTITY=root / "identity", CREDENTIALS=root),
                patch.object(migration.os, "access", return_value=True),
                patch.object(migration.subprocess, "check_output") as query,
            ):
                def installed(*args, **kwargs):
                    if "-S" in args[0]:
                        return f"{owner}: /usr/bin/rpt-advanced-store\n"
                    return "".join(f"installed {name}={value}\n" for name, value in packages.items())

                query.side_effect = installed
                packages = {**inputs.MINIMUM, **dict.fromkeys(CONTROLLER_DEBS, "0.1.0~alpha35-1"),
                            "rpt-advanced-watchdog": "0.1.0~alpha3-1"}
                del packages[inputs.API], packages[MANAGEMENT]
                for owner in ("rpt-advanced", MANAGEMENT):
                    if owner == MANAGEMENT:
                        packages[owner] = inputs.MINIMUM[owner]
                    record = migration.snapshot()
                    self.assertEqual(record["helper_owner"], owner)
                    self.assertEqual(record["versions"], sorted(f"{p}={v}" for p, v in packages.items()))
                    self.assertFalse(record["external_api"])
                owner = "other"
                with self.assertRaisesRegex(ValueError, "helper owner"):
                    migration.snapshot()
                owner = MANAGEMENT
                old_checkpoint = {**record, "active_revision": "before"}
                del old_checkpoint["provider_versions"]
                packages[inputs.SOFIA] = "1.13.19-0"
                migration.verify_original(old_checkpoint, stopped=True)
                with self.assertRaisesRegex(ValueError, "changed"):
                    migration.verify_original({**record, "active_revision": "before"}, stopped=True)
                del packages[inputs.SOFIA]
                packages[inputs.API] = "0.1.0~alpha1-1"
                staged = migration.snapshot()
                self.assertFalse(staged["external_api"])
                self.assertIn("rpt-advanced-api=0.1.0~alpha1-1", staged["versions"])
                with self.assertRaisesRegex(ValueError, "changed"):
                    migration.verify_original({**record, "active_revision": "old"}, stopped=True)
                for name, changed, message in (
                    ("librptadv-product3", "0.1.0~alpha34-1", "match"),
                    ("rpt-advanced-watchdog", "0.1.0~alpha4-1", "watchdog"),
                ):
                    with patch.dict(packages, {name: changed}), self.assertRaisesRegex(ValueError, message):
                        migration.snapshot()
                with patch.dict(packages, inputs.MINIMUM), self.assertRaisesRegex(ValueError, "already"):
                    migration.snapshot()
                future = dict.fromkeys(CONTROLLER_DEBS, "0.2.0-1")
                with patch.dict(packages, future), self.assertRaisesRegex(ValueError, "unsupported original"):
                    migration.snapshot()
                (root / "enabled").touch()
                with self.assertRaisesRegex(ValueError, "management ingress"):
                    migration.snapshot()

    def test_empty_management_ledger_requires_one_valid_listener_boot(self):
        import migrate_image as migration

        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory) / "ledger.json"
            durable = {
                "generation": str(uuid4()), "policy": {"enabled": False, "at": ""},
                "claim": None, "entries": [],
            }
            boot = str(uuid4())
            provision.put_json(history, {**durable, "boot": boot})
            expected = migration.ledger_digest(history)
            provision.put_json(history, {**durable, "boot": str(uuid4())})
            self.assertEqual(migration.ledger_digest(history), expected)
            for invalid in (None, 1, "invalid", boot.replace("-", ""), "00000000-0000-0000-0000-000000000000"):
                provision.put_json(history, {**durable, "boot": invalid})
                with self.assertRaisesRegex(ValueError, "boot"):
                    migration.ledger_digest(history)
            provision.put_json(history, durable)
            with self.assertRaisesRegex(ValueError, "boot"):
                migration.ledger_digest(history)
            history.write_text(f'{{"boot":"{boot}","boot":"{boot}",' + json.dumps(durable)[1:])
            with self.assertRaisesRegex(ValueError, "duplicate"):
                migration.ledger_digest(history)

    def test_enrolled_checkpoint_protects_history_archive_key_and_recovery(self):
        import fcntl

        import migrate_image as migration

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / "state"
            jobs = root / "jobs"
            for folder in (ledger, jobs):
                folder.mkdir()
                (folder / "worker.lock").touch()
            for marker in ("complete", "enabled", "image-provisioned", "root.key", "ca.pem"):
                (root / marker).touch()
            (root / "http").symlink_to("/usr/share/rpt-advanced-management/nginx/http.conf")
            provision.put_json(root / "identity", {"id": "store", "host": "radio.local"})
            provision.put_json(root / "service", {
                "store_uuid": "store", "store_path": str(provision.STORE), "write_key_id": "current"})
            for name in (provision.BACKUP_KEY, provision.STORE_PREFIX + "current"):
                provision.write(root / name, os.urandom(32))
            history = ledger / "ledger.json"

            def receipt(state):
                return {"receipt": {"state": state}}

            boot, generation = str(uuid4()), str(uuid4())
            row = {
                "boot": boot, "request": str(uuid4()), "id": str(uuid4()),
                "actor": "00000000-0000-0000-0000-000000000000", "identity": None,
                "configuration": {"submitted": True, "action": {"action": "create_backup"}},
                "task": "scheduled", "submitted_from": None, **receipt("succeeded"),
            }
            book = {
                "boot": boot, "policy": {"enabled": True, "at": "every day at 00:00 in UTC"},
                "generation": generation, "claim": [generation, 86400], "entries": [row],
            }
            provision.put_json(history, book)
            with (
                patch.multiple(migration, CHECKPOINT=root / "pre-management.json", HTTP=root / "http",
                               LEDGER=ledger, JOBS=jobs),
                patch.multiple(migration.image, CONFIG=root, MANAGEMENT=root, SERVICE=root / "service",
                               IDENTITY=root / "identity", CREDENTIALS=root),
                patch.object(migration, "helper", return_value=MANAGEMENT),
                patch.object(migration, "versions", return_value=[
                    *(f"{name}=0.1.0~alpha35-1" for name in CONTROLLER_DEBS),
                    "rpt-advanced-watchdog=0.1.0~alpha3-1"
                ]) as versions,
                patch.object(migration, "active_revision", return_value="original"),
            ):
                self.assertEqual(migration.checkpoint_path(), root / "pre-api.json")
                checkpoint = {**migration.snapshot(), "active_revision": "original"}
                migration.verify_original(checkpoint)
                # Listener restarts rotate the top-level boot only. The boot
                # on a submitted operation remains part of its receipt URL.
                restarted = {**book, "boot": str(uuid4())}
                provision.put_json(history, restarted)
                migration.verify_original(checkpoint)
                for change in (
                    {"policy": {"enabled": False, "at": ""}}, {"generation": str(uuid4())},
                    {"claim": [generation, 86401]}, {"entries": []},
                    {"entries": [{**row, "boot": restarted["boot"]}]},
                    {"entries": [{**row, **receipt("failed")}]}, {"extra": True},
                ):
                    with self.subTest(change=next(iter(change))):
                        provision.put_json(history, {**restarted, **change})
                        with self.assertRaisesRegex(ValueError, "changed"):
                            migration.verify_original(checkpoint)
                provision.put_json(history, {**book, "entries": [row] * 257})
                with self.assertRaisesRegex(ValueError, "history"):
                    migration.management_state()
                provision.put_json(history, restarted)
                for folder in (ledger, jobs):
                    with (folder / "worker.lock").open("rb") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        with self.assertRaisesRegex(ValueError, "busy"), migration.management_lease():
                            self.fail("accepted competing lease")
                with migration.management_lease():
                    migration.verify_original(checkpoint)
                (jobs / "restore.json").touch()
                with self.assertRaisesRegex(ValueError, "recovery"):
                    migration.snapshot()
                (jobs / "restore.json").unlink()
                provision.put_json(jobs / "job.json", receipt("running"))
                with self.assertRaisesRegex(ValueError, "job"):
                    migration.snapshot()
                provision.put_json(jobs / "job.json", receipt("succeeded"))
                for state in ("running", "queued", "unknown", "draft"):
                    entry = {**row, **receipt(state)}
                    if state == "draft":
                        entry["task"] = None
                    provision.put_json(history, {**book, "entries": [entry]})
                    with self.assertRaisesRegex(ValueError, "operation"):
                        migration.snapshot()
                provision.put_json(history, restarted)
                provision.write(root / provision.BACKUP_KEY, os.urandom(32))
                with self.assertRaisesRegex(ValueError, "changed"):
                    migration.verify_original(checkpoint)
                (root / "external-api").touch()
                with self.assertRaisesRegex(ValueError, "external API"):
                    migration.snapshot()
                versions.return_value.append("rpt-advanced-api=0.1.0~alpha1-1")
                selected = migration.snapshot()
                self.assertTrue(selected["external_api"])
                (root / "external-api").unlink()
                with self.assertRaisesRegex(ValueError, "changed"):
                    migration.verify_original({**selected, "active_revision": "original"})

                # Keep the alpha35 record when the enrolled API image is cloned again.
                (root / "pre-api.json").write_text("retained")
                versions.return_value = [f"{name}={version}" for name, version in inputs.MINIMUM.items()]
                for name in ("station-probe", "station-recovery"):
                    (root / name).touch()
                self.assertEqual(migration.checkpoint_path(), root / "pre-gateways.json")
                expected = {**migration.snapshot(), "active_revision": "original"}
                self.assertTrue(expected["api_required"])
                self.assertFalse(expected["external_api"])
                migration.verify_original(expected)
                self.assertEqual((root / "pre-api.json").read_text(), "retained")
                self.assertEqual(expected["provider_versions"], [])
                with self.assertRaisesRegex(ValueError, "changed"):
                    migration.verify_original({k: v for k, v in expected.items() if k != "provider_versions"})
                # Older optional providers belong to the original card. Record
                # them exactly without applying the new image's gateway floors.
                pins = versions.return_value
                for original, replacements in (
                    ("0.1.0~alpha3-1", dict.fromkeys(GATEWAY_FLOORS, "0.1.0~alpha4-1")),
                    ("0.1.0~alpha4-1", dict.fromkeys((ASL_WORKER, PCM_RUNTIME), "0.1.0~alpha5-1")),
                ):
                    old = [f"{name}={original}" for name in GATEWAY_FLOORS]
                    versions.return_value = pins + old
                    saved = {**migration.snapshot(), "active_revision": "original"}
                    self.assertEqual(saved["provider_versions"], old)
                    migration.verify_original(saved)
                    for name, version in replacements.items():
                        versions.return_value = pins + [
                            f"{name}={version}" if pin.startswith(name + "=") else pin for pin in old
                        ]
                        with self.subTest(provider=name, original=original):
                            with self.assertRaisesRegex(ValueError, "changed"):
                                migration.verify_original(saved)
                versions.return_value = pins
                versions.return_value.append("rpt-advanced-phone-gateway=0.1.0~alpha2-1")
                with self.assertRaisesRegex(ValueError, "changed"):
                    migration.verify_original(expected)
                (root / "external-api").touch()
                with self.assertRaisesRegex(ValueError, "external API"):
                    migration.snapshot()
                (root / "external-api").unlink()
                for missing in ("station-probe", "station-recovery", "enabled"):
                    (root / missing).unlink()
                    with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "enrolled"):
                        migration.snapshot()
                    (root / missing).touch()
                for missing in inputs.API_PACKAGES:
                    pins = versions.return_value
                    versions.return_value = [pin for pin in pins if not pin.startswith(missing + "=")]
                    with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "API"):
                        migration.snapshot()
                    versions.return_value = pins
                versions.return_value = [
                    "rpt-advanced-watchdog=0.1.0~alpha3-1" if pin.startswith("rpt-advanced-watchdog=")
                    else pin for pin in versions.return_value
                ]
                with self.assertRaisesRegex(ValueError, "watchdog"):
                    migration.snapshot()

    def test_migration_preserves_local_settings_and_rejects_an_identity_mismatch(self):
        import migrate_image

        identity = {"id": "test-uuid", "host": "test.local"}
        clients = [{"identity": "operator-cli", "leaf_certificate": "operator-leaf"},
                   {"identity": "console-proxy", "leaf_certificate": "proxy-leaf",
                    "browser_principal_proxy": True}]
        service = {"store_uuid": identity["id"], "clients": clients,
                   "access": {"issuer": "https://test.local/oidc"}, "extra": "local-setting"}
        nginx = "  include /usr/share/rpt-advanced/nginx/controller-server.conf;\n"
        env = "RPT_ADVANCED_ACCOUNT_OWNERS=first\n"
        old = {"services": [{"unit": "custom.service"}], "wifi": {"recover": False},
               "certificates": [{"name": "controller-api", "path": "/old"}]}
        config = migrate_image.configure(identity, service, nginx, env, old)
        self.assertEqual(config[0]["extra"], "local-setting")
        self.assertTrue(config[0]["refresh_client_pins"])
        self.assertIn({"unit": "rpt-advanced-api.service"}, config[3]["services"])
        self.assertEqual(config[0]["clients"][-1], provision.PROBE)
        self.assertIn("/rpt-advanced-management/nginx/server.conf", config[1])
        self.assertEqual(config[2], env + "RPT_ADVANCED_MANAGEMENT_ISSUER=https://test.local/oidc\n")
        self.assertIn({"unit": "custom.service"}, config[3]["services"])
        self.assertFalse(config[3]["wifi"]["recover"])
        self.assertEqual(config, migrate_image.configure(identity, *config))
        for bad in [{"store_uuid": "different"}, {"access": {"issuer": "https://other.local/oidc"}},
                    {"clients": [*clients, clients[0]]}, {"clients": clients[:1]},
                    {"clients": [*clients, {"identity": "other", "leaf_certificate": "other-leaf"}]},
                    {"clients": [clients[0], {**clients[1], "browser_principal_proxy": False}]},
                    {"clients": [{"identity": provision.PROBE["identity"], "leaf_certificate": "proxy-leaf"}]}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                migrate_image.configure(identity, {**service, **bad}, nginx, env, old)

    def test_migration_stages_exact_versions_before_stopping_services(self):
        import migrate_image

        pins = [f"{name}={version}" for name, version in inputs.MINIMUM.items()]
        manifest = {"packages": [{"package": name, "version": version} for name, version in inputs.MINIMUM.items()]}
        with (patch.object(migrate_image, "run") as run, patch.object(migrate_image, "verify_cache"),
              patch.object(inputs, "signed_candidates", return_value=pins) as check):
            run.return_value.stdout = self.install_plan(pins)
            migrate_image.stage(manifest)
            check.assert_called_once()
            apt = [call.args for call in run.call_args_list]
            self.assertEqual(len(apt), 3)
            self.assertIn("update", apt[0])
            self.assertIn("--simulate", apt[1])
            self.assertIn("--download-only", apt[2])
            for command in apt[1:]:
                self.assertIn("--no-remove", command)
                self.assertIn("--reinstall", command)
                self.assertEqual(command[-len(pins):], tuple(pins))
            run.reset_mock()
            run.return_value.stdout = "Inst app-rpt-advanced (0.1.0~alpha36-1 project [arm64])"
            with self.assertRaisesRegex(ValueError, "app-rpt-advanced"):
                migrate_image.stage(manifest)
            self.assertEqual(run.call_count, 2)
            run.reset_mock()
            run.return_value.stdout = self.install_plan(pins[:-1])
            with self.assertRaisesRegex(ValueError, "missing"):
                migrate_image.stage(manifest)
            self.assertEqual(run.call_count, 2)
            run.reset_mock()
            check.side_effect = ValueError("held")
            with self.assertRaisesRegex(ValueError, "held"):
                migrate_image.stage(manifest)
            self.assertEqual(run.call_count, 1)

    def test_migration_rechecks_cached_debian_bytes_and_old_keys(self):
        import migrate_image

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            deb = cache / "rpt-advanced-management_0.1.0~alpha1-1_arm64.deb"
            item = {"package": MANAGEMENT, "version": "0.1.0~alpha1-1", "architecture": "arm64",
                    "sha256": hashlib.sha256(b"selected").hexdigest()}
            for wrong in (None, b"changed"):
                if wrong is not None:
                    deb.write_bytes(wrong)
                with self.assertRaisesRegex(ValueError, "cached"):
                    migrate_image.verify_cache([item], cache)
            deb.write_bytes(b"selected")
            migrate_image.verify_cache([item], cache)
            station = dict(item, package="rpt-advanced")
            (cache / deb.name.replace(MANAGEMENT, "rpt-advanced")).write_bytes(b"selected")
            lang = dict(item, package=inputs.CATALOG, architecture="all", version="1.0.0-1")
            with patch.object(inputs, "required_providers", return_value=inputs.OWNERS["rpt-advanced"]):
                with self.assertRaisesRegex(ValueError, "provider selection"):
                    migrate_image.verify_cache([station], cache)
            with patch.object(inputs, "required_providers", return_value=set()):
                with self.assertRaisesRegex(ValueError, inputs.CATALOG):
                    migrate_image.verify_cache([station, lang], cache)
                (cache / f"{inputs.CATALOG}_1.0.0-1_all.deb").write_bytes(b"selected")
                migrate_image.verify_cache([station, lang], cache)

    def test_gateway_plan_rejects_extras_and_version_drift(self):
        name = "rpt-advanced-phone-gateway"
        row = {"package": name, "version": "0.1.0~alpha2-1"}
        plan = f"Inst {name}:arm64 (0.1.0~alpha2-1 project [arm64])"
        inputs.check_install_plan([row], plan, clean=True)
        with self.assertRaisesRegex(ValueError, name):
            inputs.check_install_plan([], plan)
        with self.assertRaisesRegex(ValueError, name):
            inputs.check_install_plan([row], plan.replace("alpha2", "alpha3"))

    def test_rollback_requires_original_identity_helper_keys_and_versions(self):
        import migrate_image

        state = {"store_uuid": "retained", "keys": ["old"], "versions": ["old"], "ca": "old"}
        checkpoint = {**state, "active_revision": "expected"}
        with patch.object(migrate_image, "snapshot", return_value=state), \
                patch.object(migrate_image, "active_revision", return_value="expected"):
            migrate_image.verify_original(checkpoint)
            for name in checkpoint:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    migrate_image.verify_original({**checkpoint, name: "changed"})

    def test_rollback_waits_for_the_running_station_and_never_changes_the_checkpoint(self):
        import migrate_image as migration

        state = {"identity": {"id": "original"}, "versions": ["retained"]}
        saved = {**state, "active_revision": "confirmed"}
        with (
            patch.object(migration, "snapshot", return_value=state),
            patch.object(migration, "active_revision") as live,
            patch.object(migration.time, "sleep") as sleep,
        ):
            live.side_effect = [subprocess.CalledProcessError(1, []), ValueError("starting"), "confirmed"]
            migration.verify_original(saved, wait=True)
            self.assertEqual(sleep.call_count, 2)
            live.side_effect = ["different"]
            with self.assertRaisesRegex(ValueError, "changed"):
                migration.verify_original(saved, wait=True)
            live.side_effect = ValueError("starting")
            with self.assertRaisesRegex(ValueError, "starting"):
                migration.verify_original(saved, wait=True)
            self.assertEqual(saved, {**state, "active_revision": "confirmed"})

    def test_activation_checkpoint_refuses_a_missing_or_invalid_revision(self):
        import migrate_image as migration

        revision = "9a7a2fa7-6797-437d-a730-940268356408"
        with patch.object(migration, "run") as run:
            for bad in ("not-json", "{}", '{"status":{"active_revision":null}}',
                        '{"status":{"active_revision":"invalid"}}'):
                run.return_value.stdout = bad
                with self.assertRaisesRegex(ValueError, "active revision"):
                    migration.active_revision()
            settled = {"active_revision": revision, "desired_revision": revision,
                       "historical_activation": "confirmed"}
            for change in ({"desired_revision": "different"}, {"historical_activation": "pending"},
                           {"historical_activation": "failed"}):
                run.return_value.stdout = json.dumps({"status": {**settled, **change}})
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "active revision"):
                    migration.active_revision()
            run.return_value.stdout = json.dumps({"status": settled})
            self.assertEqual(migration.active_revision(), revision)

    def test_media_idle_rejects_queued_starts_and_unclean_inactive_units(self):
        import migrate_image as migration

        worker = inputs.MEDIA_UNITS[0]
        for load in ("not-found", "masked", "loaded"):
            idle = dict(LoadState=load, ActiveState="inactive", MainPID="0", ControlPID="0", Result="success", Job="")
            for change in ({"Job": "37"}, {"MainPID": "18"}, {"ControlPID": "19"}, {"Result": "signal"},
                           {"Job": None}, {"MainPID": None}, {"ControlPID": None}, {"Result": None}):
                def show(*args, **kwargs):
                    fields = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--property="))
                    state = {**idle, **change}
                    output = "".join(f"{k}={state[k]}\n" for k in fields.split(",") if state.get(k) is not None)
                    return SimpleNamespace(stdout=output)

                with self.subTest(load=load, change=change), patch.object(migration, "run", side_effect=show):
                    with self.assertRaisesRegex(ValueError, worker):
                        migration.require_media_idle([worker], load)

    def test_clone_activation_uses_the_existing_ca_and_disables_the_old_timer(self):
        import migrate_image as migration

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            keys = root / "keys"
            runtime = root / "runtime"
            runtime.mkdir()
            keys.mkdir()
            store = provision.STORE_PREFIX + "old"
            provision.write(keys / store, os.urandom(32))
            identity = {"id": "store-id", "host": "radio.local"}
            expected = hashlib.sha256((keys / store).read_bytes()).hexdigest()
            checkpoint = {"identity": identity, "keys": {store: expected}, "ca": "retained", "versions": [],
                          "external_api": False}
            provision.put_json(root / "previous", {**checkpoint, "active_revision": "expected"})
            provision.put_json(root / "service", {
                "store_uuid": identity["id"], "clients": [
                    {"identity": "operator-cli", "leaf_certificate": "operator-leaf"},
                    {"identity": "console-proxy", "leaf_certificate": "proxy-leaf", "browser_principal_proxy": True}
                ], "access": {"issuer": "https://radio.local/oidc"}})
            provision.put_json(root / "watchdog", {})
            provision.write(root / "nginx", "include /usr/share/rpt-advanced/nginx/controller-server.conf;\n")
            provision.write(root / "accounts.env", "RPT_ADVANCED_ACCOUNT_OWNERS=first\n")
            pins = [f"{name}={version}" for name, version in inputs.MINIMUM.items()]
            baseline = {"packages": [{"package": name, "version": version} for name, version in inputs.MINIMUM.items()]}
            with (
                patch.multiple(migration, MEDIA_RUNTIME=runtime, CHECKPOINT=root / "previous", NGINX=root / "nginx",
                               WATCHDOG=root / "watchdog", HTTP=root / "http", INSTALLED=root / "provision.py"),
                patch.multiple(migration.image, CONFIG=root, SERVICE=root / "service",
                               MANAGEMENT=root, SYSTEMD=root / "units", CREDENTIALS=keys),
                patch.object(migration, "snapshot", return_value=checkpoint),
                patch.object(migration, "active_revision", return_value="expected"),
                patch.object(migration, "verify_cache"),
                patch.object(migration, "run") as run,
                patch.object(migration, "verify_activation") as verify,
                patch.object(migration, "versions", side_effect=lambda names:
                             ["rpt-advanced=0.1.0~alpha35-1"] if names == ("rpt-advanced",) else pins),
                patch.object(migration, "helper") as owner,
                patch.object(migration, "ca_digest", return_value="changed") as digest,
                patch.object(inputs, "signed_candidates", return_value=pins),
                patch.object(provision.os, "chown"), patch.object(provision.grp, "getgrnam"),
            ):
                def respond(*args, **kwargs):
                    if "--simulate" in args:
                        return SimpleNamespace(stdout=self.install_plan(args[args.index("install") + 1:]))
                    return run.return_value

                run.side_effect = respond
                run.return_value.stdout = "activating\n"
                with self.assertRaisesRegex(ValueError, "renewal"):
                    migration.migrate(baseline)
                self.assertNotIn("mask", [command.args[1] for command in run.call_args_list])
                run.return_value.stdout = "inactive\n"
                with self.assertRaisesRegex(ValueError, "CA changed"):
                    migration.migrate(baseline)
                self.assertFalse((root / "enabled").exists())
                verify.assert_not_called()
                digest.return_value = "retained"
                with patch.object(migration, "key_digests", return_value={store: "changed"}), \
                        self.assertRaisesRegex(ValueError, "store keys changed"):
                    migration.migrate(baseline)
                self.assertFalse((root / "enabled").exists())
                migration.migrate(baseline)
                owner.assert_called_with(MANAGEMENT)
                verify.assert_called_once_with("radio.local", "expected")
                self.assertTrue((root / "enabled").is_file())
                for marker in ("station-probe", "station-recovery"):
                    self.assertTrue((root / marker).is_file(), marker)
                self.assertFalse((root / "external-api").exists())
                ordering = (root / "units/rpt-advanced.service.d/image-order.conf").read_text()
                self.assertNotIn("rpt-advanced-accounts.service", ordering)
                control = "rpt-advanced-image-control.service"
                self.assertIn(control, ordering)
                self.assertEqual(
                    (root / "units" / control).read_bytes(),
                    (ROOT / "overlay/etc/systemd/system" / control).read_bytes(),
                )
                calls = [call.args for call in run.call_args_list]
                stopped = calls.index(("systemctl", "disable", "--now", "rpt-advanced-image-renew.timer"))
                self.assertLess(calls.index((*migration.APT, "--download-only", "install", *pins)), stopped)
                self.assertLess(stopped, calls.index((*migration.APT, "--no-download", "install", *pins)))
                self.assertIn(("nginx", "-t"), calls)
                started = next(command for command in calls if command[:2] == ("systemctl", "start"))
                create = calls.index(("systemd-tmpfiles", "--create", "rpt-advanced-api.conf"))
                self.assertLess(calls.index((*migration.APT, "--no-download", "install", *pins)), create)
                self.assertLess(create, calls.index(started))
                for unit in ("rpt-advanced-oauth.service", "rpt-advanced-dex.service", "nginx.service",
                             "rpt-advanced-accounts.service", "rpt-advanced.service", "rpt-advanced-api.service",
                             "rpt-advanced-management.service", "rpt-advanced-management-job.socket"):
                    self.assertIn(unit, started)
                    self.assertIn(("systemctl", "is-active", "--quiet", unit), calls)
                pair = ("rpt-advanced-media.service", "rpt-advanced-speech.service")
                self.assertFalse(any(worker in cmd for cmd in calls for worker in pair))

                # Exercise the same deployment transaction with management already enrolled.
                run.reset_mock()
                verify.reset_mock()
                checkpoint["management"] = {"ledger": "old", "backup_key": "retained"}
                provision.put_json(root / "pre-api.json", {**checkpoint, "active_revision": "expected"})
                with (
                    patch.object(migration, "management_lease") as lease,
                    patch.object(migration, "management_state", return_value=checkpoint["management"]),
                    patch.object(migration.image, "install_keys") as install,
                ):
                    migration.migrate(baseline)
                    lease.return_value.__enter__.assert_called_once()
                    install.assert_not_called()
                verify.assert_called_once_with("radio.local", "expected")
                calls = [call.args for call in run.call_args_list]
                paused = (*migration.SERVICES, *migration.ADMISSION)
                pause = calls.index(("systemctl", "mask", "--runtime", "--now", *paused))
                install = calls.index((*migration.APT, "--no-download", "install", *pins))
                resume = calls.index(("systemctl", "unmask", "--runtime", *paused))
                self.assertLess(pause, install)
                self.assertLess(install, resume)
                self.assertIn(("systemctl", "stop", "rpt-advanced-watchdog-renew.timer"), calls[:pause])
                self.assertFalse(any("rpt-advanced-image-renew.timer" in args for args in calls))
                self.assertEqual((root / "http").readlink(), migration.HTTP_TARGET)

                # A previously selected alpha35 listener must stop before package replacement.
                run.reset_mock()
                checkpoint["external_api"] = True
                checkpoint["versions"] = ["rpt-advanced-api=0.1.0~alpha1-1"]
                provision.put_json(root / "pre-api.json", {**checkpoint, "active_revision": "expected"})
                marker = root / "external-api"
                marker.touch()
                with (
                    patch.object(migration, "management_lease"),
                    patch.object(migration, "management_state", return_value=checkpoint["management"]),
                ):
                    def assert_passive(*args, **kwargs):
                        if args[0] == "apt-get" and "--no-download" in args:
                            self.assertTrue(marker.exists())
                        if args[:2] == ("systemctl", "start"):
                            self.assertFalse(marker.exists())
                        return respond(*args, **kwargs)

                    run.side_effect = assert_passive
                    migration.migrate(baseline)
                calls = [call.args for call in run.call_args_list]
                stop = next(i for i, args in enumerate(calls) if args[1] == "mask")
                self.assertIn("rpt-advanced-api.service", calls[stop])
                install = calls.index((*migration.APT, "--no-download", "install", *pins))
                unmask = next(i for i, args in enumerate(calls) if args[1] == "unmask")
                self.assertIn("rpt-advanced-api.service", calls[unmask])
                self.assertLess(stop, install)
                self.assertLess(install, unmask)
                for unit in ("rpt-advanced", "rpt-advanced-api"):
                    self.assertIn(("systemctl", "show", "--property=ActiveState", "--value", unit + ".service"),
                                  calls[install:unmask])
                self.assertFalse(marker.exists())

                # The alpha36 API is active without the retired selector. Pause
                # it during the package handoff and retain the older checkpoint.
                previous = (root / "pre-api.json").read_bytes()
                checkpoint.update(external_api=False, api_required=True, versions=pins.copy(), provider_versions=[])
                provision.put_json(root / "pre-gateways.json", {**checkpoint, "active_revision": "expected"})
                target = {**inputs.MINIMUM,
                          **dict.fromkeys((inputs.MEDIA, inputs.CROSSPOINT, inputs.FACADE), "1.0.0-1"),
                          inputs.RING: "3.0.0-1",
                          **{name: floor for name, (_, floor) in inputs.GATEWAY_PACKAGES.items()}}
                target.update(dict.fromkeys(inputs.STATION_PACKAGES, "0.1.0~alpha37-1"))
                manifest = {"packages": [{"package": name, "version": version} for name, version in target.items()]}
                updated = [f"{name}={version}" for name, version in target.items()]
                run.reset_mock()
                run.side_effect = None
                verify.reset_mock()
                with (
                    patch.object(migration, "management_lease"),
                    patch.object(migration, "management_state", return_value=checkpoint["management"]),
                    patch.object(migration, "versions", side_effect=lambda names:
                                 pins if names == ("rpt-advanced",) else updated),
                    patch.object(inputs, "signed_candidates", return_value=updated),
                ):
                    for invalid in (manifest["packages"][:-1], [
                        {**item, "version": inputs.SPLIT_STATION} if item["package"] == "rpt-advanced"
                        else item for item in manifest["packages"]
                    ]):
                        with self.assertRaisesRegex(ValueError, "gateway"):
                            migration.migrate({"packages": invalid})
                    run.assert_not_called()
                    run.return_value.stdout = "inactive\n"

                    handoff = (*migration.APT, "--no-download", "install", *updated)
                    retained = (root / "pre-gateways.json").read_bytes()
                    query = ("systemctl", "show", "--all",
                             "--property=LoadState,ActiveState,MainPID,ControlPID,Result,Job")
                    masked = set()
                    owned = {}

                    def services(*args, fault=None, **kwargs):
                        # PID 1 observes runtime links only at daemon-reload.
                        runtime = migration.MEDIA_RUNTIME
                        if args == ("systemctl", "daemon-reload"):
                            masked.clear()
                            masked.update(name for name in pair if (runtime / name).is_symlink())
                        if args == handoff or args == ("nginx", "-t"):
                            self.assertEqual(masked, set(pair))
                            for name in pair:
                                self.assertEqual((runtime / name).readlink(), Path("/dev/null"))
                            if args == handoff and fault and fault[0] == "replaced":
                                link = runtime / fault[1]
                                replacement = runtime / "operator"
                                replacement.symlink_to("/dev/null")
                                replacement.replace(link)
                                owned[link] = link.lstat().st_ino
                        if args[:2] in (("systemctl", "unmask"), ("systemctl", "start")):
                            self.assertFalse(masked)
                            self.assertFalse(any((runtime / name).is_symlink() for name in pair))
                        if args[:4] == query:
                            name = args[-1]
                            installed = handoff in [item.args for item in run.call_args_list]
                            load = "masked" if name in masked else "loaded" if installed else "not-found"
                            active = "inactive"
                            if fault == ("prior", name):
                                load = "masked"
                            if fault == ("ambiguous", name):
                                load = "error"
                            if fault == ("early", name) and installed:
                                active = "active"
                            if fault == ("missing", name) and installed and not masked:
                                load = "not-found"
                            state = (f"LoadState={load}\nActiveState={active}\n"
                                     "MainPID=0\nControlPID=0\nResult=success\nJob=\n")
                            if load == "not-found" and not installed and name == pair[1]:
                                raise subprocess.CalledProcessError(4, args, output=state)
                            return SimpleNamespace(stdout=state)
                        return respond(*args, **kwargs)

                    def changed_plan(*args, **kwargs):
                        result = services(*args, **kwargs)
                        if "--simulate" in args and "--no-download" in args:
                            result.stdout += "Inst libexample1 (1.0 Debian)\n"
                        return result

                    run.side_effect = changed_plan
                    with self.assertRaisesRegex(ValueError, "plan changed"):
                        migration.migrate(manifest)
                    self.assertNotIn((*migration.APT, "--no-download", "install", *updated),
                                     [c.args for c in run.call_args_list])

                    # The original need not have either worker. Never claim an
                    # existing mask or activate a partially migrated station.
                    def check_blocked(reason, worker):
                        with self.subTest(reason=reason, worker=worker), tempfile.TemporaryDirectory() as scratch:
                            runtime = Path(scratch)
                            masked.clear()
                            owned.clear()
                            if reason in ("prior", "stale"):
                                link = runtime / worker
                                link.symlink_to("/dev/null")
                                owned[link] = link.lstat().st_ino
                            run.reset_mock()
                            verify.reset_mock()
                            run.side_effect = partial(services, fault=(reason, worker))
                            with (
                                patch.object(migration, "MEDIA_RUNTIME", runtime),
                                patch.object(inputs, "verify_gateway_sockets"),
                                patch.object(inputs, "verify_media_units"),
                                self.assertRaisesRegex(ValueError, worker),
                            ):
                                migration.migrate(manifest)
                            calls = [item.args for item in run.call_args_list]
                            if reason in ("prior", "stale", "ambiguous"):
                                self.assertNotIn(handoff, calls)
                                self.assertFalse(any(cmd[:2] == ("systemctl", "stop") for cmd in calls))
                            else:
                                self.assertIn(handoff, calls)
                            self.assertFalse(any(cmd[0] == "systemctl" and cmd[1] in ("unmask", "start")
                                                 for cmd in calls))
                            if reason in ("early", "replaced"):
                                for name in pair:
                                    self.assertEqual((runtime / name).readlink(), Path("/dev/null"))
                            for link, inode in owned.items():
                                self.assertEqual(link.lstat().st_ino, inode)
                            verify.assert_not_called()
                            self.assertEqual((root / "pre-gateways.json").read_bytes(), retained)
                            self.assertEqual((root / "pre-api.json").read_bytes(), previous)

                    for reason, worker in (("prior", pair[1]), ("stale", pair[0]), ("ambiguous", pair[0]),
                                           ("early", pair[0]), ("early", pair[1]),
                                           ("replaced", pair[1]), ("missing", pair[0])):
                        check_blocked(reason, worker)

                    masked.clear()
                    verify.reset_mock()
                    run.reset_mock()
                    run.side_effect = services
                    with (
                        patch.object(inputs.subprocess, "check_output",
                                     side_effect=lambda cmd, **kw: "ActiveState=active\nSubState=" +
                                     ("running\nType=notify\nNotifyAccess=main"
                                      if cmd[-1].endswith(".service") else "listening")) as show,
                        patch.object(Path, "is_socket", return_value=True),
                    ):
                        migration.migrate(manifest)
                    self.assertCountEqual(
                        [call.args[0] for call in show.call_args_list],
                        [["systemctl", "show", "--property=ActiveState,SubState", f"rpt-advanced-{name}.socket"]
                         for name in ("asl-gateway", "asl-dial", "asl-register", "echolink-gateway",
                                      "phone-gateway", "webrtc-gateway")] +
                        [["systemctl", "show", "--property=ActiveState,SubState,Type,NotifyAccess",
                          f"rpt-advanced-{name}.service"]
                         for name in ("media", "speech")],
                    )
                calls = [call.args for call in run.call_args_list]
                unit = "rpt-advanced-api.service"
                stop = calls.index(("systemctl", "mask", "--runtime", "--now", *paused, unit))
                install = calls.index((*migration.APT, "--no-download", "install", *updated))
                resume = calls.index(("systemctl", "unmask", "--runtime", *paused, unit))
                self.assertIn(("systemctl", "is-active", "--quiet", unit), calls[:stop])
                self.assertLess(stop, install)
                self.assertLess(install, resume)
                download = calls.index((*migration.APT, "--download-only", "install", *updated))
                reload = ("systemctl", "daemon-reload")
                inhibit = calls.index(reload, download, install)
                release = calls.index(reload, calls.index(("nginx", "-t")), resume)
                for worker in pair:
                    with self.subTest(worker=worker):
                        self.assertNotIn(("systemctl", "is-active", "--quiet", worker), calls[:install])
                        for window in (calls[download:stop], calls[inhibit:install],
                                       calls[install:release], calls[release:resume]):
                            self.assertIn((*query, worker), window)
                        self.assertFalse(any(cmd[0] == "systemctl" and cmd[1] in ("enable", "start", "unmask")
                                             and worker in cmd for cmd in calls))
                self.assertEqual((root / "pre-gateways.json").read_bytes(), retained)
                self.assertFalse(marker.exists())
                self.assertEqual((root / "pre-api.json").read_bytes(), previous)
                verify.assert_called_once_with("radio.local", "expected")

    def test_partially_activated_api_stops_migration(self):
        import migrate_image as migration

        with patch.object(migration, "run") as run:
            for state in ("active", "activating", "failed", "unknown", ""):
                run.return_value.stdout = state + "\n"
                with self.subTest(state=state), self.assertRaisesRegex(ValueError, "rpt-advanced-api.service"):
                    migration.require_inactive("rpt-advanced-api.service")

    def test_activation_waits_for_the_probe_proxy_and_browser_boundary(self):
        import migrate_image as migration

        def result(text):
            return subprocess.CompletedProcess([], 0, stdout=text)

        def health(ready):
            return result(json.dumps({"status": {"ready": ready,
                          "active_revision": "9a7a2fa7-6797-437d-a730-940268356408"}}))

        revision = "9a7a2fa7-6797-437d-a730-940268356408"
        with (patch.object(migration, "run") as run, patch("time.sleep"),
              patch.object(migration, "active_revision", return_value=revision) as operator):
            run.side_effect = [subprocess.CalledProcessError(1, []), health(False), health(True),
                               result("403"), result("401")]
            migration.verify_activation("radio.local", revision)
            operator.assert_called_once_with()
            probe, proxy, browser = [call.args for call in run.call_args_list[-3:]]
            self.assertIn("/api/v1/health/", probe)
            self.assertIn("probe-leaf-chain.pem", str(probe))
            self.assertIn("appliance-proxy-leaf-chain.pem", str(proxy))
            self.assertIn("management.rpt-advanced.invalid:8445:127.0.0.1", proxy)
            self.assertIn("radio.local:443:127.0.0.1", browser)
            self.assertNotIn("--cert", browser)
            run.side_effect = cycle((health(True),))
            with self.assertRaisesRegex(ValueError, "ready"):
                migration.verify_activation("radio.local", "changed")
            for upstream, gate in (("200", "401"), ("403", "502")):
                run.side_effect = cycle((health(True), result(upstream), result(gate)))
                with self.subTest(upstream=upstream, gate=gate), self.assertRaisesRegex(ValueError, "ready"):
                    migration.verify_activation("radio.local", revision)
            operator.return_value = "different"
            run.side_effect = cycle((health(True), result("403"), result("401")))
            with self.assertRaisesRegex(ValueError, "ready"):
                migration.verify_activation("radio.local", revision)

    def test_update_and_upgrade_are_retried_then_skipped_after_completion(self):
        update = "-o APT::Update::Error-Mode=any update"
        upgrade = "-o DPkg::Lock::Timeout=60 -o Dpkg::Options::=--force-confold --with-new-pkgs -y upgrade"
        smoke = (ROOT / "scripts/smoke-image.sh").read_text()
        self.assertIn(f"apt-get --simulate {upgrade}", smoke)
        self.assertIn('verify-plan "$manifest" "$work/first-boot-plan"', smoke)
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
                attempted = subprocess.run(["sh", helper], env=env, capture_output=True, check=False)
                self.assertEqual(attempted.returncode, 100, attempted.stderr)
                self.assertFalse(marker.exists())
                self.assertEqual(trace.read_text().splitlines(), first_calls)

                subprocess.run(["sh", helper], env=env, check=True)
                self.assertTrue(marker.is_file())
                self.assertEqual(trace.read_text().splitlines(), first_calls + [update, upgrade])

                subprocess.run(["sh", helper], env=env, check=True)
                self.assertEqual(trace.read_text().splitlines(), first_calls + [update, upgrade])


class ImagerCatalog(unittest.TestCase):
    def test_image_caller_preserves_manual_publication_inputs(self):
        workflow = (ROOT / ".github/workflows/image.yml").read_text()
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("rptadv-shared-library-workflows/.github/workflows/pi-image.yml@", workflow)
        for name in ("publish", "refresh_page", "manifest_path"):
            self.assertIn(f"inputs.{name}", workflow)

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
    def test_resolver_accepts_actual_grouped_inventory(self):
        inventory = inputs.read_json(ROOT / "inputs/components.json")
        release.check_inventory(inventory)
        for unit in ("rpt-advanced-jitter-adapter", "rpt-advanced-resolver-adapter",
                     "rpt-advanced-gpiod-adapter", "rpt-advanced-hwmon-adapter"):
            self.assertIn(inputs.GROUPED["cpeter1207/" + unit], inventory)
        with self.assertRaisesRegex(ValueError, "invalid component inventory"):
            release.check_inventory(inventory + ["cpeter1207/rpt_advanced/unknown"])

    def test_inventory_uses_the_public_management_release_repository(self):
        inventory = inputs.read_json(ROOT / "inputs/components.json")
        self.assertEqual(inventory.count("cpeter1207/rpt_advanced/management"), 1)
        self.assertNotIn(MANAGEMENT_PUBLISHER.removesuffix("-releases"), inventory)
        self.assertEqual(inputs.PUBLIC_RELEASES[MANAGEMENT], MANAGEMENT_PREFIX)
        inputs.check_management_publisher(inventory)

    def test_api_and_its_signed_providers_are_one_image_cohort(self):
        inventory = inputs.read_json(ROOT / "inputs/components.json")
        for name in ("rpt_advanced/api", "rpt_advanced/librptadvstatus", "rpt_advanced/librptadvcontrollerapi"):
            self.assertEqual(inventory.count("cpeter1207/" + name), 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            for key, replacement in (("url", "https://example.invalid/wrong.deb"), ("source", "release")):
                manifest = self.manifest()
                api = next(row for row in manifest["packages"] if row["package"] == "rpt-advanced-api")
                api[key] = replacement
                path.write_text(json.dumps(manifest))
                with self.assertRaises(ValueError):
                    validate_release_manifest(path)

    def test_management_requires_an_approved_publisher_and_bound_source(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "packages.json"
            private = MANAGEMENT_PUBLISHER.removesuffix("-releases")
            for publisher in (private, "other/rpt-advanced-management-releases"):
                manifest = self.manifest()
                package = next(row for row in manifest["packages"] if row["package"] == MANAGEMENT)
                package["url"] = package["url"].replace(MANAGEMENT_PUBLISHER, publisher)
                path.write_text(json.dumps(manifest))
                with self.subTest(publisher=publisher), self.assertRaisesRegex(ValueError, "public release repository"):
                    validate_release_manifest(path)
            for url in (MANAGEMENT_PREFIX + "v0.0.0/source.tar.gz",
                        f"https://github.com/{private}/releases/download/v0.1.0-alpha1/source.tar.gz"):
                manifest = self.manifest()
                manifest["sources"]["management"]["url"] = url
                path.write_text(json.dumps(manifest))
                with self.subTest(url=url), self.assertRaisesRegex(ValueError, "source release"):
                    validate_release_manifest(path)

    def test_requires_compatible_management_controller_and_runtime_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "packages.json"
            for package, version in (
                (MANAGEMENT, None), (MANAGEMENT, "0.1.0~alpha0-1"),
                (MANAGEMENT, "0.1.0~alpha3-1"),
                ("rpt-advanced-api", None), ("rpt-advanced-api", "0.1.0~alpha0-1"),
                ("rpt-advanced-api", "0.1.0~alpha2-1"),
                ("librptadvstatus1", None), ("librptadvcontrollerapi1", "0.1.0~alpha1-1"),
                ("rpt-advanced-watchdog", "0.1.0~alpha3-1"),
                ("rpt-advanced-watchdog", "0.1.0~alpha2-1"),
                ("rpt-advanced", "0.1.0~alpha34-1"),
                ("rpt-advanced", "0.1.0~alpha29-1"),
                ("rpt-advanced-cli", "0.1.0~alpha31-1"),
                ("librptadv-product3", "0.1.0~alpha29-1"),
                ("librptadvschedule1", "0.1.0~alpha2-1"),
                ("rpt-advanced-watchdog", "0.1.0~alpha1-1"),
                ("rpt-advanced-console", "0.1.0~alpha6"),
            ):
                manifest = self.manifest()
                rows = manifest["packages"]
                entry = next(row for row in rows if row["package"] == package)
                if version is None:
                    rows.remove(entry)
                else:
                    entry["version"] = version
                path.write_text(json.dumps(manifest))
                with self.subTest(package=package, version=version), self.assertRaisesRegex(ValueError, package):
                    validate_release_manifest(path)

    def test_requires_the_split_station_and_its_exact_runtime_set(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "packages.json"
            manifest = self.manifest()
            for row in manifest["packages"]:
                if row["package"] in CONTROLLER_DEBS:
                    row["version"] = "0.1.0~alpha35-1"
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "rpt-advanced"):
                validate_release_manifest(path)
            for name in CONTROLLER_DEBS[1:]:
                for version in (None, "0.1.0~alpha37-1"):
                    manifest = self.manifest()
                    rows = manifest["packages"]
                    row = next(item for item in rows if item["package"] == name)
                    if version is None:
                        rows.remove(row)
                    else:
                        row["version"] = version
                    path.write_text(json.dumps(manifest))
                    with self.subTest(name=name, version=version), self.assertRaisesRegex(ValueError, name):
                        validate_release_manifest(path)

    def test_api_download_checks_corresponding_source_before_install(self):
        manifest = self.manifest()
        manifest["packages"] = [item for item in manifest["packages"] if item["package"] == inputs.API]
        source = manifest["sources"]["api"]
        with tempfile.TemporaryDirectory() as directory, patch.object(
            inputs, "fetch_verified", side_effect=ValueError("wrong digest")
        ) as fetch:
            with self.assertRaisesRegex(ValueError, "wrong digest"):
                inputs.fetch_packages(manifest, Path(directory) / "packages")
            self.assertEqual(fetch.call_args.args[:2], (source["url"], source["sha256"]))

    def test_management_archive_must_have_exact_version(self):
        row = next(item for item in self.manifest()["packages"] if item["package"] == MANAGEMENT)
        with self.assertRaisesRegex(ValueError, MANAGEMENT):
            verify_archive_versions([row], f"{MANAGEMENT} | 0.1.0~alpha2-1 | {inputs.APT_INDEX}")

    def test_signed_preflight_fails_closed_before_install(self):
        rows = [item for item in self.manifest()["packages"] if item["package"] in inputs.MINIMUM]
        row = next(item for item in rows if item["package"] == MANAGEMENT)
        version = row["version"]
        policy = {item["package"]: item["version"] for item in rows}
        index = "".join(
            f"Package: {item['package']}\nVersion: {item['version']}\nArchitecture: {item['architecture']}\n"
            f"SHA256: {item['sha256']}\n\n" for item in rows)
        inputs.verify_signed_selection(rows, index, policy, [])
        for held, candidate, records in (
            (["rpt-advanced:arm64"], policy, index),
            ([MANAGEMENT], policy, index),
            ([], {**policy, MANAGEMENT: "(none)"}, index),
            ([], {**policy, MANAGEMENT: "0.1.0~alpha2-1"}, index),
            ([], policy, index.replace(version, "0.1.0~alpha0-1")),
            ([], policy, index.replace("a" * 64, "b" * 64)),
            ([], policy, index.replace("arm64", "amd64")),
        ):
            with self.subTest(held=held, candidate=candidate), self.assertRaises(ValueError):
                inputs.verify_signed_selection(rows, records, candidate, held)

    def test_management_cannot_be_resolved_without_an_approved_publisher(self):
        with patch.object(release, "select_release") as fetch:
            for repo in ("cpeter1207/rpt_advanced", MANAGEMENT_PUBLISHER.removesuffix("-releases"),
                         "other/rpt-advanced-management-releases"):
                with self.subTest(repo=repo), self.assertRaisesRegex(ValueError, "publisher"):
                    release.resolve([repo], {})
            fetch.assert_not_called()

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
            *((package, "arm64", "rpt_advanced") for package in CONTROLLER_DEBS),
            ("librptadvschedule1", "arm64", "librptadvschedule"),
            ("librptadvstatus1", "arm64", "librptadvstatus"),
            ("librptadvcontrollerapi1", "arm64", "librptadvcontrollerapi"),
            ("rpt-advanced-api", "arm64", "rpt-advanced-api"),
            (MANAGEMENT, "arm64", MANAGEMENT_PUBLISHER.split("/")[1]),
            ("rpt-advanced-console", architecture, console),
            ("rpt-advanced-defaults", "all", "rpt-advanced-defaults"),
            ("rpt-advanced-doc", "all", "rpt-advanced-doc"),
            ("rpt-advanced-watchdog", "all", "rpt-advanced-watchdog"),
        ):
            rows.append({
                "package": name, "version": "0.1.0~alpha36-1", "architecture": arch,
                "sha256": "a" * 64, "source": "release",
                "url": f"https://github.com/cpeter1207/{repo}/releases/download/v0.1.0/{name}_{arch}.deb",
            })
        management = next(row for row in rows if row["package"] == MANAGEMENT)
        management.update(source="management", version="0.1.0~alpha4-1",
                          url=MANAGEMENT_PREFIX + "v0.1.0-alpha4/rpt-advanced-management_0.1.0.alpha4-1_arm64.deb")
        api = next(row for row in rows if row["package"] == "rpt-advanced-api")
        api.update(source="api", version="0.1.0~alpha3-1",
                   url=inputs.PUBLIC_RELEASES[inputs.API] + "v0.1.0-alpha3/rpt-advanced-api_arm64.deb")
        next(row for row in rows if row["package"] == "rpt-advanced-watchdog")["version"] = "0.1.0~alpha4-1"
        return {"packages": rows, "sources": {
            "api": {"url": api["url"].rsplit("/", 1)[0] + "/api.tar.gz", "sha256": "d" * 64},
            "management": {"url": MANAGEMENT_PREFIX + "v0.1.0-alpha4/rpt-advanced-management-0.1.0-alpha4.tar.gz",
                           "sha256": "c" * 64},
            "release": {"url": "https://example.invalid/source.tar.gz", "sha256": "b" * 64}
        }}

    def test_new_images_require_docs_and_previous_migration_manifests_remain_valid(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "packages.json"
            previous = self.manifest()
            previous["packages"] = [p for p in previous["packages"] if p["package"] != "rpt-advanced-doc"]
            path.write_text(json.dumps(previous), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "missing required all package: rpt-advanced-doc"):
                validate_release_manifest(path)
            validate_release_manifest(path, migration=True)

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
        self.assertIn(inputs.CONTROLLER_KEYS["rpt-advanced-defaults"], inventory)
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

    def test_provisioning_preserves_only_valid_recovered_keys_and_uuid(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            credentials = config / "image-credentials"
            credentials.mkdir()
            staged = config / "recovered-store"
            with patch.multiple(provision, CONFIG=config, CREDENTIALS=credentials):
                self.assertIsNone(provision.recovery())
                provision.install_keys(None)
                key = credentials / "rpt-advanced.backup-key"
                original = key.read_bytes()
                self.assertEqual(len(original), 32)
                self.assertEqual(key.stat().st_mode & 0o777, 0o600)
                provision.install_keys(None)
                self.assertEqual(key.read_bytes(), original)
                staged.mkdir()
                identity = {"store_uuid": "271bee83-e1fa-4464-9742-6470b58aee28",
                            "write_key_id": "previous"}
                provision.put_json(staged / "store.json", identity)
                self.assertEqual(provision.recovery(), identity)
                with self.assertRaisesRegex(ValueError, "missing"):
                    provision.install_keys(identity)
                for name in (key.name, "rpt-advanced.aead.previous", "rpt-advanced.aead.older"):
                    provision.write(staged / name, os.urandom(32))
                with self.assertRaisesRegex(ValueError, "conflict"):
                    provision.install_keys(identity)
                self.assertEqual(key.read_bytes(), original)
                key.unlink()
                for _ in range(2):
                    provision.install_keys(identity)
                    for name in (key.name, "rpt-advanced.aead.previous", "rpt-advanced.aead.older"):
                        self.assertEqual((credentials / name).read_bytes(), (staged / name).read_bytes())
                provision.write(staged / "rpt-advanced.aead.bad", b"short")
                with self.assertRaisesRegex(ValueError, "invalid"):
                    provision.install_keys(identity)
                provision.put_json(staged / "store.json", dict(identity, write_key_id="../invalid"))
                with self.assertRaisesRegex(ValueError, "invalid"):
                    provision.recovery()

    def test_first_boot_uses_watchdog_credentials_and_worker_only_backup_key(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            dropins = config / "systemd"
            with patch.multiple(provision, CONFIG=config, SYSTEMD=dropins, SERVICE=config / "service.json",
                                CREDENTIALS=config / "credentials", management_ip=lambda: None), \
                    patch.object(provision.os, "chown"), patch.object(provision.grp, "getgrnam"):
                provision.CREDENTIALS.mkdir()
                for key in ("recovered", "older"):
                    provision.write(provision.CREDENTIALS / (provision.STORE_PREFIX + key), os.urandom(32))
                provision.configure_controller("store-id", "radio.local", "owner", "recovered")
                document = json.loads(provision.SERVICE.read_text())
                self.assertEqual(document["write_key_id"], "recovered")
                self.assertTrue(document["refresh_client_pins"])
                self.assertIn({"identity": "appliance-management-probe", "leaf_certificate": "probe-leaf"},
                              document["clients"])
                self.assertIn("RPT_ADVANCED_MANAGEMENT_ISSUER=https://radio.local/oidc\n",
                              (config / "accounts.env").read_text())
                environment = (dropins / "rpt-advanced.service.d/image-credentials.conf").read_text()
                self.assertIn("rpt-advanced.tls.probe-leaf:", environment)
                self.assertNotIn("server-key", environment)
                self.assertNotIn("client-key", environment)
                api = (dropins / "rpt-advanced-api.service.d/image-credentials.conf").read_text()
                self.assertIn("rpt-advanced.tls.server-key:", api)
                self.assertIn("rpt-advanced.tls.proxy-leaf:", api)
                self.assertNotIn("rpt-advanced.aead", api)
                self.assertNotIn("backup-key", api)
                self.assertNotIn("client-key", api)
                self.assertIn("rpt-advanced.aead.recovered:", environment)
                self.assertIn("rpt-advanced.aead.older:", environment)
                self.assertNotIn("backup-key", environment)
                provision.worker_credentials()
                self.assertEqual({p.parent.name for p in dropins.rglob("*.conf")
                                  if "rpt-advanced.backup-key" in p.read_text()},
                                 {"rpt-advanced-management-job@.service.d",
                                  "rpt-advanced-management-offline.service.d",
                                  "rpt-advanced-management-finish.service.d"})

    def test_image_contract_requires_watchdog_and_management_before_first_boot(self):
        units = ROOT / "overlay/etc/systemd/system"
        station = (units / "rpt-advanced.service.d/image-order.conf").read_text()
        self.assertIn("Requires=rpt-advanced-image-provision.service", station)
        self.assertNotIn("rpt-advanced-accounts.service", station)
        self.assertNotIn("RPT_ADVANCED_EXTERNAL_API", station)
        self.assertIn("ExecStopPost=/usr/bin/rm -f /run/rpt-advanced-control/api.sock", station)
        self.assertNotIn("ReadWritePaths=", station)
        for selector in ("STATION_PROBE", "STATION_RECOVERY"):
            self.assertIn("RPT_ADVANCED_" + selector + "=1", station)
        api = (units / "rpt-advanced-api.service.d/image-order.conf").read_text()
        self.assertIn("Wants=rpt-advanced-accounts.service", api)
        self.assertIn("Requires=rpt-advanced-image-provision.service", api)
        self.assertNotIn("Requires=rpt-advanced.service", api)
        self.assertEqual(list(units.glob("rpt-advanced-image-renew.*")), [])
        build = (ROOT / "scripts/build-image.sh").read_text()
        before, enabled = build.split('sudo systemctl --root="$target" enable ', 1)
        self.assertIn('is-enabled rpt-advanced-api.service) == disabled', before)
        self.assertIn("rpt-advanced-api.service", enabled.split("\n\n", 1)[0])
        for item in ("nfs-common", "cifs-utils", "rclone", "fuse3", "rpt-advanced-management.service",
                     "rpt-advanced-management-job.socket", "rpt-advanced-management-destination.service",
                     "rpt-advanced-management-tick.timer", "rpt-advanced-management-finish.service",
                     "rpt-advanced-watchdog-renew.timer", "/usr/share/rpt-advanced-management/nginx/http.conf"):
            self.assertIn(item, build)
        template = (ROOT / "overlay/usr/local/share/rpt-advanced-image/https.conf").read_text()
        self.assertIn("/usr/share/rpt-advanced-management/nginx/server.conf", template)
        watchdog = json.loads((ROOT / "inputs/watchdog.json").read_text())
        self.assertIn({"unit": "rpt-advanced-management.service"}, watchdog["services"])
        self.assertIn({"unit": "rpt-advanced-api.service"}, watchdog["services"])
        leaves = {Path(item["path"]).name for item in watchdog["certificates"]
                  if "/image-credentials/active/" in item["path"]}
        self.assertTrue({"probe-leaf.pem", "server-leaf.pem", "appliance-leaf.pem",
                         "appliance-proxy-leaf.pem"} <= leaves)

    def test_disposable_guest_exercises_management_across_independent_restarts(self):
        smoke = (ROOT / "scripts/smoke-image.sh").read_text()
        for step in (
            "sudo test ! -e /etc/rpt_advanced/external-api",
            "sudo test -f \"$listener/rpt-advanced.tls.api-profile\"",
            "verify-signed", "verify-plan", "rpt-advanced-watchdog-renew.timer",
            "python3 -I /opt/rpt-image-smoke/inputs.py verify-gateway-sockets "
            "/usr/local/share/doc/rpt-advanced-image/packages.json",
            "/usr/libexec/rpt-advanced-watchdog/pki.py renew --force",
            '/proc/$pid/root/run/credentials/$1', 'rpt-advanced.aead.image-key-1',
            'test "$(invocation rpt-advanced)" = "$station"',
            'test "$(invocation rpt-advanced-api)" != "$listener"',
            'test "$(revision)" = "$before"', '--cert /proc/self/fd/3',
            'test "$old_status" = 403', 'test "$old_status" = 401',
            "browser_sign_in submit", "systemctl restart rpt-advanced-management.service",
            "browser_sign_in receipt", "systemctl stop rpt-advanced.service",
            "browser_sign_in offline", "systemctl stop rpt-advanced-management.service",
            "systemctl stop rpt-advanced-api.service", "systemctl start rpt-advanced-api.service",
            "systemctl reload rpt-advanced.service", "browser_sign_in accounts",
            "systemctl is-active --quiet rpt-advanced-management.service",
            "sudo mountpoint --quiet /mnt/rpt-advanced-backups &&",
            'test "$proxy_status" = 403',
            "probe-leaf-chain.pem", "appliance-proxy-leaf-chain.pem", "/api/v1/health/",
        ):
            self.assertIn(step, smoke)
        self.assertNotIn("provision.py renew", smoke)
        unavailable = smoke.split("systemctl stop rpt-advanced-api.service", 1)[1].split(
            "systemctl start rpt-advanced-api.service", 1)[0]
        self.assertIn("browser_sign_in offline", unavailable)
        self.assertIn("systemctl reload rpt-advanced.service", unavailable)
        self.assertIn("/run/rpt-advanced-control/api.sock", unavailable)
        self.assertIn("errno.ECONNREFUSED", unavailable)
        crash = smoke.split("systemctl kill --kill-whom=main --signal=SIGKILL rpt-advanced.service", 1)
        self.assertEqual(len(crash), 2)
        restarted = crash[1].split("PASS: station restarted", 1)[0]
        for step in ('test "$after" != "$before"', 'test "$recovered" = "$saved"',
                     'test -S /run/rpt-advanced-control/api.sock',
                     'test "$(invocation rpt-advanced-api)" = "$listener"'):
            self.assertIn(step, restarted)
        self.assertIn('state["active_revision"] != state["desired_revision"]', smoke)
        self.assertIn('state["historical_activation"] != "confirmed"', smoke)
        self.assertNotIn('state["ready"]', smoke)
        login = (ROOT / "scripts/smoke-login.py").read_text()
        for step in ('"stop", "rpt-advanced-accounts.service"', '"start", "rpt-advanced-accounts.service"',
                     "error.code not in (401, 403, 503)"):
            self.assertIn(step, login)
        for step in ("/api/v1/management/", "rpt:operations", "create_backup", "X-CSRF-Token"):
            self.assertIn(step, login)

    def test_only_a_mandatory_standalone_dependency_selects_the_worker(self):
        worker = "rpt-advanced-media"
        with patch.object(inputs.subprocess, "check_output") as query:
            query.return_value = "librptadvmedia1 (>= 1.0.0-1)"
            self.assertFalse(inputs.required_providers("rpt-advanced", "controller.deb"))
            query.return_value = worker + " (>= 1.0.0-1)"
            self.assertEqual(inputs.required_providers("rpt-advanced", "controller.deb"), {worker})
            with self.assertRaisesRegex(ValueError, "provider selection"):
                inputs.check_providers("rpt-advanced", "controller.deb", inputs.MINIMUM)
            for dep in (worker, worker + " | other", worker + " (>= 1) | " + worker,
                        worker + " (= 1)", worker + " (>= 1), " + worker + " (>= 2)"):
                query.return_value = dep
                with self.subTest(dep=dep), self.assertRaisesRegex(ValueError, "mandatory"):
                    inputs.required_providers("rpt-advanced", "controller.deb")

    def test_selected_worker_must_meet_the_controller_dependency(self):
        with patch.object(inputs.subprocess, "check_output", return_value="rpt-advanced-media (>= 0.1.2)"):
            for version in ("0.1.2", "0.1.2-1", "0.1.10"):
                inputs.check_providers("rpt-advanced", "controller.deb", {inputs.MEDIA: version})
            for version in ("0.1.1", "0.1.2~rc1"):
                with self.subTest(version=version), self.assertRaisesRegex(ValueError, inputs.MEDIA):
                    inputs.check_providers("rpt-advanced", "controller.deb", {inputs.MEDIA: version})

    def test_worker_requires_real_dependencies_even_without_a_direct_product_facade(self):
        dependencies = {
            "librptadvmedia1 (>= 1.0.0-1)", "librate-adjusting-pcm-ring3 (>= 3.0.0~alpha6)",
            "librptadv-file-adapter2", "librptadv-speech-adapter2", "libopus0", "ffmpeg", "libsystemd0",
        }
        minimum = inputs.MINIMUM | {inputs.MEDIA: "1.0.0-1", inputs.FACADE: "1.0.0-1"}
        with patch.object(inputs.subprocess, "check_output") as query:
            query.return_value = "libc6"
            inputs.check_providers("librptadv-product3", "product.deb", minimum)
            with self.assertRaisesRegex(ValueError, "provider selection"):
                inputs.check_providers("librptadv-product3", "product.deb", {inputs.FACADE: "1.0.0-1"})
            query.return_value = ", ".join(dependencies)
            inputs.check_providers(inputs.MEDIA, "worker.deb", minimum)
            with self.assertRaisesRegex(ValueError, inputs.FACADE):
                inputs.check_providers(inputs.MEDIA, "worker.deb", minimum | {inputs.FACADE: "1.0.0~rc1"})
            for missing in dependencies:
                query.return_value = ", ".join(dependencies - {missing})
                with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "media"):
                    inputs.check_providers(inputs.MEDIA, "worker.deb", minimum)
            query.return_value = ", ".join(dependencies).replace("ffmpeg", "ffmpeg | other")
            with self.assertRaisesRegex(ValueError, "mandatory"):
                inputs.check_providers(inputs.MEDIA, "worker.deb", minimum)

    def test_media_running_does_not_establish_readiness_without_main_notification(self):
        packages = [{"package": name, "version": "1.0.0-1"} for name in
                    (inputs.MEDIA, inputs.CROSSPOINT, inputs.FACADE, inputs.RING)]
        for worker in inputs.MEDIA_UNITS:
            for service_type, access in (("simple", "main"), ("notify", "all"), ("notify", "none")):
                def show(cmd, **kwargs):
                    values = dict(ActiveState="active", SubState="running", Type="notify", NotifyAccess="main")
                    if cmd[-1] == worker:
                        values.update(Type=service_type, NotifyAccess=access)
                    fields = cmd[-2].split("=", 1)[1].split(",")
                    return "".join(f"{k}={values[k]}\n" for k in fields)

                with (self.subTest(unit=worker, kind=service_type, access=access),
                      patch.object(inputs.subprocess, "check_output", side_effect=show),
                      self.assertRaisesRegex(ValueError, worker)):
                    inputs.verify_media_units(packages)

    def test_media_verification_requires_both_notify_units_without_opening_private_sockets(self):
        units = ["rpt-advanced-media.service", "rpt-advanced-speech.service"]
        packages = [{"package": name, "version": "1.0.0-1"} for name in
                    (inputs.MEDIA, inputs.CROSSPOINT, inputs.FACADE, inputs.RING)]
        running = "SubState=running\nActiveState=active\nType=notify\nNotifyAccess=main\n"
        with patch.object(inputs.subprocess, "check_output", return_value=running) as show:
            inputs.verify_media_units(packages)
            self.assertEqual([call.args[0] for call in show.call_args_list],
                             [["systemctl", "show", "--property=ActiveState,SubState,Type,NotifyAccess", unit]
                              for unit in units])
            for unit in units:
                show.side_effect = lambda cmd, **kw: (
                    "ActiveState=activating\nSubState=start\n" if cmd[-1] == unit else running
                )
                with self.subTest(unit=unit), self.assertRaisesRegex(ValueError, unit):
                    inputs.verify_media_units(packages)

    def test_gateway_sockets_skip_an_image_without_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "packages.json"
            path.write_text(json.dumps(self.manifest()))
            with (
                patch("sys.argv", ["inputs.py", "verify-gateway-sockets", str(path)]),
                patch.object(inputs.subprocess, "check_output") as show,
                patch.object(Path, "is_socket") as socket,
            ):
                inputs.main()
                show.assert_not_called()
                socket.assert_not_called()

    def test_gateway_sockets_require_listening_units_and_socket_files(self):
        packages = [{"package": name} for name in inputs.GATEWAY_PACKAGES]
        worker = "rpt-advanced-asl-register"
        listening = "ActiveState=active\nSubState=listening\n"
        for state, present in (
            ("ActiveState=active\nSubState=running\n", True),
            ("ActiveState=inactive\nSubState=dead\n", True),
            (listening, False),
        ):
            with (
                self.subTest(state=state, present=present),
                patch.object(inputs.subprocess, "check_output",
                             side_effect=lambda cmd, **kw: state if cmd[-1] == worker + ".socket" else listening),
                patch.object(Path, "is_socket", autospec=True,
                             side_effect=lambda path: present or path != Path(f"/run/{worker}.sock")),
                self.assertRaisesRegex(ValueError, worker),
            ):
                inputs.verify_gateway_sockets(packages)

    def test_only_an_explicit_complete_gateway_dependency_set_enables_the_new_image(self):
        workers = ["rpt-advanced-" + name + "-gateway" for name in ("asl", "echolink", "phone", "webrtc")]
        deps = ", ".join(name + " (>= 0.1.0~alpha1-1)" for name in workers)
        with patch.object(inputs.subprocess, "check_output") as query:
            query.return_value = "libsofia-sip-ua0, librptadv-product3 (= 0.1.0~alpha36-1)"
            self.assertFalse(inputs.required_providers("rpt-advanced", "controller.deb"))
            query.return_value = deps
            self.assertEqual(inputs.required_providers("rpt-advanced", "controller.deb"),
                             inputs.OWNERS["rpt-advanced"] - {inputs.MEDIA})
            for partial in (workers[0], deps + " | alternative"):
                query.return_value = partial
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    inputs.required_providers("rpt-advanced", "controller.deb")

    def test_product_selects_media_and_catalog_only_when_required(self):
        with patch.object(inputs.subprocess, "check_output") as query:
            query.return_value = "rpt-advanced-defaults (>= 1.0.0-1), libopus0"
            self.assertEqual(inputs.required_providers("librptadv-product3", "product.deb"), set())
            query.return_value += ", rpt-advanced-lang-en-us (>= 1.0.0-1), rpt-advanced-lang-en-us (<< 2~)"
            self.assertEqual(inputs.required_providers("librptadv-product3", "product.deb"), {inputs.CATALOG})
            query.return_value += ", librptadvmedia1 (>= 0.1.0~alpha2-1)"
            self.assertEqual(inputs.required_providers("librptadv-product3", "product.deb"),
                             {inputs.CATALOG, "librptadvmedia1"})
            self.assertIn("cpeter1207/rpt-advanced-media/librptadvmedia", inputs.read_json(ROOT / "inputs/components.json"))

    def test_gateway_runtimes_and_catalog_keep_their_own_sources(self):
        publishers = {
            "rpt-advanced-asl-gateway": ["rpt-advanced-asl-gateway", "librptadv-gateway-pcm1"],
            "rpt-advanced-echolink-gateway": ["rpt-advanced-echolink-gateway"],
            "rpt-advanced-phone-gateway": ["rpt-advanced-phone-gateway"],
            "rpt-advanced-webrtc-gateway": ["rpt-advanced-webrtc-gateway"],
            "rptadv-sip-adapter": ["librptadv-sip-adapter2"],
            "rpt-advanced-language-packs": ["rpt-advanced-lang-en-us"],
            "rpt-advanced-media": ["rpt-advanced-media", "librptadv-audio-crosspoint1"],
            "librptadvmedia": ["librptadvmedia1"],
        }
        partials = []
        for name, packages in publishers.items():
            repo = "cpeter1207/" + name
            partials.append((inputs.GROUPED.get(repo, repo), {"packages": [{"package": p} for p in packages + [packages[0] + "-dbgsym"]],
                                    "sources": {release.publisher_scope(inputs.GROUPED.get(repo, repo))[0]: {"url": repo}}}))
        inventory = inputs.read_json(ROOT / "inputs/components.json")
        for repo, _ in partials:
            self.assertEqual(inventory.count(repo), 1)
        result = release.combine(partials)
        selected = {row["package"]: result["sources"][row["source"]]["url"] for row in result["packages"]}
        for name, packages in publishers.items():
            for package in packages:
                self.assertEqual(selected.get(package), "cpeter1207/" + name)
            self.assertNotIn(packages[0] + "-dbgsym", selected)
        self.assertEqual(selected["libsofia-sip-ua0"].split("/")[-1], "rpt_advanced-0.1.0-alpha36.tar.gz")
        self.assertFalse(any(inputs.asterisk_package(name) for name in selected))

    def test_service_tag_remains_independent_of_a_newer_library_tag(self):
        repo = "cpeter1207/rpt-advanced-media"
        tags = ("v0.1.3", "librptadvmedia/v0.1.0-alpha3")
        rows = [{"tag_name": tag, "published_at": date, "draft": False,
                 "assets": [{"name": release.ASSET}]} for date, tag in enumerate(tags, 1)]
        with patch.object(release, "api", return_value=rows):
            self.assertEqual(release.select_release(repo, "")["tag_name"], tags[0])
            self.assertEqual(release.select_release(repo + "/librptadvmedia", "")["tag_name"], tags[1])

    def test_controller_release_selection_separates_the_appliance_and_api(self):
        repo = "cpeter1207/rpt_advanced"
        rows = [{"tag_name": tag, "published_at": date, "draft": False,
                 "assets": [{"name": release.ASSET}]}
                for tag, date in (("v0.1.0-alpha39", "2026-12-20"), ("api/v0.1.0-alpha3", "2026-12-21"))]
        with patch.object(release, "api", return_value=rows):
            self.assertEqual(release.select_release(repo, None)["tag_name"], "v0.1.0-alpha39")
            self.assertEqual(release.select_release(repo + "/api", None)["tag_name"], "api/v0.1.0-alpha3")
            with self.assertRaisesRegex(ValueError, "invalid service tag"):
                release.select_release(repo, "api/v0.1.0-alpha3")

    def test_grouped_release_selection_keeps_components_independent(self):
        key = inputs.GROUPED[ASL_PUBLISHER]
        group, unit = release.publisher_scope(key)
        rows = [
            {"tag_name": tag, "published_at": date, "draft": False,
             "assets": [{"name": release.ASSET}]}
            for tag, date in (("asl/v0.1.0-alpha7", "2026-12-23"), ("phone/v0.1.0-alpha3", "2026-12-24"))
        ]
        with patch.object(release, "api", return_value=rows) as api:
            self.assertEqual(release.select_release(key, None)["tag_name"], unit + "/v0.1.0-alpha7")
            api.assert_called_once_with("/repos/" + group + "/releases?per_page=100")
            with self.assertRaisesRegex(ValueError, "scoped"):
                release.select_release(key, rows[1]["tag_name"])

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

    def test_upgrade_rejects_asterisk_and_checks_what_apt_selected(self):
        packages = self.manifest()["packages"]
        for name, version in (
            ("rpt-advanced", "0.1.0~alpha37-1"),
            ("rpt-advanced-defaults", "0.0.1-1"),
            ("app-rpt-advanced", "0.1.0~alpha36-1"),
            ("librptadv-control-asterisk-adapter1", "0.1.0~alpha36-1"),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                inputs.check_install_plan(packages, f"Inst {name}:arm64 [0] ({version} project [arm64])")
        inputs.check_install_plan(packages, "Inst rpt-advanced-defaults [0.1] (1.0.1-1 project [all])")
        inputs.check_install_plan(packages, "0 upgraded, 0 newly installed.")

    def test_unlisted_runtime_cannot_supply_a_standalone_dependency(self):
        packages = self.manifest()["packages"]
        for name in ("librptadv-example-adapter1", "librptadv-speech-adapter1"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                inputs.check_install_plan(packages, f"Inst {name}:arm64 (1 project [arm64])")

    def test_manual_standalone_manifest_rejects_asterisk_even_with_a_complete_station(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "packages.json"
            for name in ("app-rpt-advanced", "librptadv-control-asterisk-adapter1"):
                manifest = self.manifest()
                manifest["packages"].append(dict(
                    manifest["packages"][0], package=name, version="0.1.0~alpha35-1",
                    url=f"https://example.invalid/{name}_arm64.deb",
                ))
                path.write_text(json.dumps(manifest))
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                    validate_release_manifest(path)

    def test_clean_install_checks_signed_pins_without_installed_project_packages(self):
        manifest = self.manifest()
        pins = [f"{p['package']}={p['version']}" for p in manifest["packages"]
                if p["package"] in inputs.MINIMUM or p["package"] == "rpt-advanced-doc"]
        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / "status"
            base = "Package: base-files\nStatus: install ok installed\nVersion: 13\n\n"
            original = base + "".join(
                f"Package: {name}\nStatus: install ok installed\nVersion: 1\n\n"
                for name in ("rpt-advanced", "librptadv-example-adapter1",
                             "librptadv-speech-adapter1", "rpt-advanced-phone-gateway")
            )
            status.write_text(original)

            def solve(command, **kwargs):
                self.assertIn("--simulate", command)
                self.assertIn("--no-remove", command)
                self.assertIn("--no-install-recommends", command)
                self.assertEqual(set(command[command.index("install") + 1:]), set(pins) | {"rpt-advanced-defaults"})
                self.assertNotIn("rpt-advanced-doc", inputs.MINIMUM)
                isolated = next(arg.split("=", 1)[1] for arg in command
                                if arg.startswith("Dir::State::status="))
                self.assertEqual(Path(isolated).read_text().strip(), base.strip())
                return plan

            with patch.object(inputs.subprocess, "check_output", side_effect=solve):
                plan = "".join(f"Inst {p['package']} ({p['version']} project)\n" for p in manifest["packages"])
                inputs.verify_clean_install(manifest, pins, status)
                plan = ""
                with self.assertRaisesRegex(ValueError, "missing"):
                    inputs.verify_clean_install(manifest, pins, status)
                for name in ("app-rpt-advanced", "librptadv-control-asterisk-adapter1"):
                    plan = f"Inst {name}:arm64 (0.1.0~alpha36-1 project [arm64])\n"
                    with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                        inputs.verify_clean_install(manifest, pins, status)
                self.assertEqual(status.read_text(), original)
                status.write_text(original + "Package: app-rpt-advanced\nStatus: install ok installed\n")
                with self.assertRaisesRegex(ValueError, "app-rpt-advanced"):
                    inputs.verify_clean_install(manifest, pins, status)

    def test_release_dispatch_pins_the_requested_component(self):
        controller = "cpeter1207/rpt_advanced"
        console = "cpeter1207/rpt-advanced-web-console"
        defaults = "cpeter1207/rpt-advanced-defaults"
        watchdog = "cpeter1207/rpt-advanced-watchdog"
        pins = {controller: "v0.1.0", console: "v0.2.0", defaults: "v1.0.0", watchdog: "v0.1.0-alpha1"}
        pins["cpeter1207/rpt-advanced-doc"] = "v1.0.0"
        pins.update({MANAGEMENT_PUBLISHER: "v0.1.0-alpha4", "cpeter1207/librptadvschedule": "v0.1.0-alpha3",
                     "cpeter1207/librptadvstatus": "v0.1.0-alpha1",
                     "cpeter1207/librptadvcontrollerapi": "v0.1.0-alpha2",
                     "cpeter1207/rpt-advanced-api": "v0.1.0-alpha1"})
        manifest = self.manifest()
        requested = {
            "repository": controller, "tag": pins[controller],
            "release_manifest": "release-manifest.json", "manifest_sha256": "a" * 64,
        }

        def select(repository, tag):
            self.assertEqual(tag, requested["tag"] if repository == requested["repository"] else None)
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
            if url.endswith(".deb"):
                self.assertIn(url, {item["url"] for item in manifest["packages"] if item["package"] in inputs.OWNERS})
                target.write_bytes(b"controller")
                return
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

        with (patch.object(release, "select_release", select), patch.object(release, "fetch_verified", fetch),
              patch.object(release, "required_providers", return_value=set()) as external):
            publishers = [*sorted(release.EXTERNAL_REPOS), *pins]
            packages, cohort = release.resolve(publishers, requested)
            self.assertEqual(external.call_count, 2)
            self.assertFalse(release.EXTERNAL_REPOS.intersection(cohort))
            self.assertTrue(set(inputs.PROVIDERS).isdisjoint(inputs.pinned_packages(packages["packages"])))
            self.assertEqual(cohort[controller]["tag"], "v0.1.0")
            self.assertEqual(cohort[console]["tag"], "v0.2.0")
            self.assertEqual(cohort[defaults]["tag"], "v1.0.0")
            self.assertEqual(cohort[watchdog]["tag"], "v0.1.0-alpha1")
            self.assertEqual(cohort[MANAGEMENT_PUBLISHER]["tag"], "v0.1.0-alpha4")
            self.assertEqual(cohort["cpeter1207/rpt-advanced-api"]["tag"], "v0.1.0-alpha1")
            self.assertEqual({row["package"] for row in packages["packages"]},
                             {row["package"] for row in manifest["packages"]})
            self.assertEqual(set(packages["sources"]), {
                "cpeter1207.rpt_advanced", "cpeter1207.rpt-advanced-web-console",
                "cpeter1207.rpt-advanced-defaults", "cpeter1207.rpt-advanced-watchdog",
                "cpeter1207.rpt-advanced-doc",
                "cpeter1207.rpt-advanced-management-releases", "cpeter1207.librptadvschedule",
                "cpeter1207.rpt-advanced-api", "cpeter1207.librptadvstatus", "cpeter1207.librptadvcontrollerapi",
            })
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                release.resolve(list(pins), dict(requested, manifest_sha256="b" * 64))
            with patch.dict(requested, repository=publishers[0]), self.assertRaisesRegex(ValueError, "inactive"):
                release.resolve(publishers, requested)
            external.side_effect = lambda name, binary, **_: inputs.OWNERS[name]
            with self.assertRaisesRegex(ValueError, "missing provider publisher"):
                release.resolve(list(pins), requested)
            pins.update(dict.fromkeys(release.EXTERNAL_REPOS, "v1.0.0"))
            with self.assertRaisesRegex(ValueError, "incomplete provider selection"):
                release.resolve(publishers, requested)
            # One ASL release supplies the supervised worker and its shared PCM library.
            pins[ASL_PUBLISHER] = "v0.1.0-alpha5"
            pins["cpeter1207/rpt-advanced-webrtc-gateway"] = "v0.1.0-alpha4"
            published = {**GATEWAY_FLOORS, PCM_RUNTIME: "0.1.0~alpha5-1"}
            for name in sorted(inputs.EXTERNAL_PACKAGES):
                version = published.get(name, inputs.PROVIDERS[name][1])
                if name in (inputs.MEDIA, inputs.CROSSPOINT, inputs.FACADE):
                    version = "1.0.0-1"
                tag = pins[inputs.EXTERNAL_PUBLISHERS[name]]
                manifest["packages"].append({
                    "package": name, "version": version,
                    "architecture": "all" if name == inputs.CATALOG else "arm64", "sha256": "b" * 64,
                    "url": inputs.PUBLIC_RELEASES[name] + tag + "/" + name + ".deb",
                })
            external.side_effect = lambda name, binary, **_: (
                inputs.OWNERS[name] - {inputs.MEDIA} if name == "rpt-advanced" else set()
            )
            gateways, selected = release.resolve(publishers, requested)
            external.side_effect = lambda name, binary, **_: inputs.OWNERS[name]
            self.assertEqual(selected[ASL_PUBLISHER]["tag"], "v0.1.0-alpha5")
            rows = {row["package"]: row for row in gateways["packages"]}
            self.assertTrue({inputs.CATALOG, inputs.FACADE, inputs.MEDIA, inputs.CROSSPOINT}.isdisjoint(rows))
            self.assertEqual({name: rows[name]["version"] for name in published}, published)
            self.assertEqual(rows[ASL_WORKER]["source"], rows[PCM_RUNTIME]["source"])
            source = gateways["sources"][rows[ASL_WORKER]["source"]]
            self.assertEqual(source["url"], inputs.PUBLIC_RELEASES[ASL_WORKER] + "v0.1.0-alpha5/source.tar.gz")
            # A compatible installed PCM runtime may predate the worker's release.
            minimum = inputs.pinned_packages(gateways["packages"])
            installed = {name: row["version"] for name, row in rows.items()}
            inputs.check_cohort(installed | GATEWAY_FLOORS, minimum)
            # The worker brings its crosspoint and separate facade even if Product
            # no longer imports that facade directly. The ring already has a publisher.
            ring = "cpeter1207/rate_adjusting_pcm_ring"
            pins[ring] = "v3.0.0"
            publishers.append(ring)
            manifest["packages"].append({
                "package": inputs.RING, "version": "3.0.0-1", "architecture": "arm64", "sha256": "b" * 64,
                "url": f"https://github.com/{ring}/releases/download/{pins[ring]}/ring.deb",
            })
            for row in manifest["packages"]:
                if row["package"] in inputs.STATION_PACKAGES:
                    row["version"] = "1.0.0-1"
            external.side_effect = lambda name, binary, **_: inputs.OWNERS[name] - {inputs.FACADE}

            # Parse the real dependency fields before writing the combined manifest.
            def depends(command, *, text):
                owner = command[2].stem
                self.assertEqual(command[3], "Depends")
                names = inputs.OWNERS[owner] - {inputs.FACADE}
                return ", ".join(worker_dep if name == inputs.MEDIA else name for name in sorted(names))

            with (patch.object(release, "required_providers", inputs.required_providers),
                  patch.object(inputs.subprocess, "check_output", side_effect=depends)):
                worker_dep = "rpt-advanced-media (>= 1.0.0-2)"
                with self.assertRaisesRegex(ValueError, inputs.MEDIA):
                    release.resolve(publishers, requested)
                worker_dep = "rpt-advanced-media (>= 1.0.0-1)"
                combined, cohort = release.resolve(publishers, requested)
            self.assertEqual(set(cohort), set(publishers))
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "packages.json"
                path.write_text(json.dumps(combined))
                validate_release_manifest(path)
                self.assertEqual(set(inputs.pinned_packages(combined["packages"])) - set(inputs.MINIMUM),
                                 set(inputs.PROVIDERS) | {inputs.RING})
                resolved = {item["package"]: item for item in combined["packages"]}
                self.assertEqual(resolved[inputs.MEDIA]["source"], resolved[inputs.CROSSPOINT]["source"])
                self.assertNotEqual(resolved[inputs.MEDIA]["source"], resolved[inputs.FACADE]["source"])
                # A packaging revision of alpha2 still lacks the FD entry point.
                versions = {name: item["version"] for name, item in resolved.items()}
                minimum = inputs.pinned_packages(combined["packages"])
                inputs.check_cohort(versions | {inputs.FACADE: "0.1.0~alpha3-1"}, minimum)
                with self.assertRaisesRegex(ValueError, inputs.FACADE):
                    inputs.check_cohort(versions | {inputs.FACADE: "0.1.0~alpha2-2"}, minimum)
                for missing in (inputs.MEDIA, inputs.CROSSPOINT, inputs.FACADE, inputs.RING):
                    incomplete = [item for item in combined["packages"] if item["package"] != missing]
                    path.write_text(json.dumps(dict(combined, packages=incomplete)))
                    with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, missing):
                        validate_release_manifest(path)
                    with self.assertRaisesRegex(ValueError, missing):
                        inputs.check_install_plan(combined["packages"], f"Inst {missing} (0.0.1 repo)\n")
                # Roll both packages and their matching source back to the last unsupervised release.
                original = {row["package"]: row for row in manifest["packages"]}
                with (
                    self.subTest(name=ASL_WORKER, key="version", value="0.1.0~alpha4-1"),
                    patch.dict(pins, {ASL_PUBLISHER: "v0.1.0-alpha4"}),
                    patch.dict(original[ASL_WORKER], version="0.1.0~alpha4-1"),
                    patch.dict(original[PCM_RUNTIME], version="0.1.0~alpha4-1"),
                ):
                    previous, _ = release.resolve(publishers, requested)
                    path.write_text(json.dumps(previous))
                    with self.assertRaisesRegex(ValueError, f"{ASL_WORKER} is below the image minimum"):
                        validate_release_manifest(path)
                # Independently reject changes to individual manifest entries.
                for name, key, value in (
                    *((name, "version", "0.1.0~alpha3-1") for name in GATEWAY_FLOORS),
                    ("rpt-advanced-webrtc-gateway", "version", "0.1.0~alpha2-1"),
                    ("librptadv-sip-adapter2", "version", "0.1.0~alpha1-1"),
                    (inputs.CATALOG, "version", "2.0.0-1"),
                    (inputs.CROSSPOINT, "version", "0.0.1-1"),
                    (inputs.FACADE, "version", "0.1.0~alpha2-1"),
                    (inputs.MEDIA, "source", "sofia"),
                    (inputs.RING, "architecture", "all"),
                    (inputs.CATALOG, "architecture", "arm64"),
                    ("rpt-advanced-phone-gateway", "source", "sofia"),
                ):
                    row = next(item for item in combined["packages"] if item["package"] == name)
                    with self.subTest(name=name, key=key, value=value), patch.dict(row, {key: value}):
                        path.write_text(json.dumps(combined))
                        with self.assertRaisesRegex(ValueError, name):
                            validate_release_manifest(path)

        with patch.object(release, "select_release", select):
            for overrides, error in (
                ({"wrong_tag": "v1.0.0"}, "manifest identifies a different release"),
                ({"wrong_source": True}, "source asset does not belong to the release"),
            ):
                def bad_fetch(url, digest, target, overrides=overrides):
                    fetch(url, digest, target, **overrides)

                with patch.object(release, "fetch_verified", bad_fetch), self.assertRaisesRegex(ValueError, error):
                    release.resolve(list(pins), requested)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Run inside the disposable image guest. Interrupt a submitted reload before reading its reply."""

import http.client
import json
import ssl
import subprocess
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

API = "rpt-advanced-api.service"
STATION = "rpt-advanced.service"
LEDGER = Path("/var/lib/rpt-advanced/configuration/operations.json")


def cli(*args):
    return json.loads(subprocess.check_output(["rpt-advanced-cli", *args], timeout=45))


def invocation(unit):
    return subprocess.check_output(
        ["systemctl", "show", unit, "-p", "InvocationID", "--value"], text=True, timeout=10
    ).strip()


def wait_for(probe):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if value := probe():
            return value
        time.sleep(0.2)
    raise RuntimeError("Timed out waiting for the original receipt or replacement API")


def connect():
    directory = Path("/etc/rpt_advanced/cli")
    tls = ssl.create_default_context(cafile=directory / "server-ca.pem")
    tls.load_cert_chain(directory / "client.pem", directory / "client.key")
    return http.client.HTTPSConnection("localhost", 8443, context=tls, timeout=15)


def get(path):
    with closing(connect()) as conn:
        conn.request("GET", path, headers={"Accept": "application/hal+json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Discovery failed with HTTP {response.status}")
        return json.load(response), response.headers


def snapshot_frame(reader):
    def read(size):
        data = reader.read(size)
        if len(data) != size:
            raise RuntimeError("Incomplete status frame")
        return data

    opcode, length = read(2)
    if opcode != 0x81 or length >= 128:
        raise RuntimeError("Expected a complete server text frame")
    if length in (126, 127):
        length = int.from_bytes(read(2 if length == 126 else 8))
    if not 0 < length <= 4 * 1024 * 1024 + 4096:
        raise RuntimeError("Invalid status frame length")
    data = json.loads(read(length))
    if data["type"] != "snapshot" or data["seq"] != "1" or not data["boot_id"]:
        raise RuntimeError("Status did not start with a fresh snapshot")
    return data["boot_id"]


def snapshot(conn):
    conn.connect()
    conn.sock.sendall(
        b"GET /api/v1/status/stream/?site=true HTTP/1.1\r\nHost: localhost:8443\r\n"
        b"Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
        b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Protocol: rptadv.status.v1\r\n\r\n"
    )
    with conn.sock.makefile("rb") as reader:
        if b" 101 " not in reader.readline(8192):
            raise RuntimeError("Status subscription refused")
        if http.client.parse_headers(reader).get("Sec-WebSocket-Protocol") != "rptadv.status.v1":
            raise RuntimeError("Status protocol not negotiated")
        return snapshot_frame(reader)


def records():
    return json.loads(LEDGER.read_text())["requests"]


def verify(rows, request, phase, health, before, boot, resumed):
    matching = [row["phase"] for row in rows if row["request"] == request]
    if phase != "completed" or matching != ["completed"]:
        raise RuntimeError("Expected one completed operation for the original request")
    if (health["historical_activation"] != "confirmed" or not health["active_revision"]
            or health["active_revision"] == before
            or health["active_revision"] != health["desired_revision"]):
        raise RuntimeError("The recovered operation did not activate a fresh desired revision")
    if boot != resumed:
        raise RuntimeError("Station boot changed during API recovery")


def recovered():
    try:
        return cli("get", "rpt:health")["status"]["active_revision"]
    except subprocess.CalledProcessError:
        return False


def main():
    station = invocation(STATION)
    api = invocation(API)
    if not station or not api:
        raise RuntimeError("The station and API must both be running")
    before = cli("get", "rpt:health")["status"]["active_revision"]
    links = cli("get", "rpt:status")["_links"]
    etag = get(links["rpt:desired"]["href"])[1]["ETag"]
    storage = get(links["rpt:storage"]["href"])[0]
    request = str(uuid4())
    template = get("/api/v1/operations/")[0]["_links"]["rpt:request"]["href"]
    href = template.replace("{request}", request)
    body = {"configuration": {
        "submitted": True, "action": {"action": "reload_configuration"},
        "desired_etag": etag, "working_fingerprint": storage["working_fingerprint"],
    }}
    with closing(connect()) as subscriber, closing(connect()) as submit:
        boot = snapshot(subscriber)
        submit.request("PUT", href, body=json.dumps(body), headers={
            "If-None-Match": "*", "Content-Type": "application/hal+json", "Accept": "application/hal+json",
        })
        # The ledger proves admission without consuming the submit response.
        wait_for(lambda: any(row["request"] == request for row in records()))
        subprocess.run(["systemctl", "kill", "--kill-whom=main", "--signal=KILL", API], check=True, timeout=10)
    wait_for(lambda: invocation(API) not in ("", api))
    wait_for(recovered)
    receipt = cli("operation", "wait", href)["receipt"]
    with closing(connect()) as subscriber:
        resumed = snapshot(subscriber)
    verify(records(), request, receipt["state"], cli("get", "rpt:health")["status"], before, boot, resumed)
    if invocation(STATION) != station:
        raise RuntimeError("Station invocation changed during API recovery")
    print("Recovered one original receipt and a fresh status snapshot on the same station")


if __name__ == "__main__":
    main()

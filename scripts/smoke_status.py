# SPDX-License-Identifier: GPL-2.0-or-later
"""Bounded status checks shared by the disposable guest's browser and CLI probes."""

import base64
import http.client
import json
import os
import time
from contextlib import closing, contextmanager

STREAM = "/api/v1/status/stream/?site=true"


def read_frame(reader):
    def read(size):
        data = reader.read(size)
        if len(data) != size:
            raise RuntimeError("Incomplete status frame")
        return data

    opcode = reader.read(1)
    if not opcode:
        return None, b""
    length = read(1)[0]
    if opcode not in (b"\x81", b"\x88", b"\x89", b"\x8a") or length >= 128:
        raise RuntimeError("Expected a complete server frame")
    if opcode != b"\x81" and (length > 125 or (opcode == b"\x88" and length == 1)):
        raise RuntimeError("Invalid status control frame")
    if length in (126, 127):
        length = int.from_bytes(read(2 if length == 126 else 8))
    if length > 4 * 1024 * 1024 + 4096:
        raise RuntimeError("Invalid status frame length")
    return opcode, read(length)


def snapshot_frame(reader):
    opcode, data = read_frame(reader)
    if opcode != b"\x81":
        raise RuntimeError("Expected a snapshot text frame")
    data = json.loads(data)
    if data["type"] != "snapshot" or data["seq"] != "1" or not data["boot_id"]:
        raise RuntimeError("Status did not start with a fresh snapshot")
    return data["boot_id"]


@contextmanager
def snapshot(conn, headers=None):
    with closing(conn):
        conn.request("GET", STREAM, headers={
            "Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode("ascii"),
            "Sec-WebSocket-Protocol": "rptadv.status.v1", **(headers or {}),
        })
        with conn.sock.makefile("rb") as reader:
            if b" 101 " not in reader.readline(8192):
                raise RuntimeError("Status subscription refused")
            if http.client.parse_headers(reader).get("Sec-WebSocket-Protocol") != "rptadv.status.v1":
                raise RuntimeError("Status protocol not negotiated")
            yield snapshot_frame(reader), reader


def wait_closed(reader, seconds=15):
    """Allow in-flight updates until the publisher closes the delegated stream."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if read_frame(reader)[0] in (None, b"\x88"):
            return
    raise TimeoutError("Delegated status stream survived account loss")

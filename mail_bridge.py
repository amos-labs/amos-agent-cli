#!/usr/bin/env python3
"""Private Unix-socket client and Thunderbird native messaging host."""
import json
import os
from pathlib import Path
import queue
import socket
import struct
import sys
from threading import Event, Thread
from uuid import uuid4

LIMIT = 128 * 1024


def socket_path():
    runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return Path(runtime) / "coding-harness-mail" / "thunderbird.sock"


def call(method, **args):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(95)
            conn.connect(str(socket_path()))
            conn.sendall(json.dumps({"method": method, "args": args}).encode() + b"\n")
            with conn.makefile("rb") as incoming:
                line = incoming.readline(LIMIT + 1)
    except (FileNotFoundError, ConnectionRefusedError):
        raise ValueError("Thunderbird mail bridge is offline. Open Thunderbird and enable Local Agent Mail Bridge.") from None
    if not line or len(line) > LIMIT:
        raise ValueError("Thunderbird did not return a complete bridge reply.")
    reply = json.loads(line)
    if reply.get("error"):
        raise ValueError(reply["error"])
    return reply["result"]


def host():
    path = socket_path()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.is_symlink() or path.parent.stat().st_uid != os.getuid() or path.parent.stat().st_mode & 0o077:
        raise SystemExit("Unsafe native bridge socket directory.")
    replies = queue.Queue()
    stopped = Event()

    def read_native():
        try:
            while size := sys.stdin.buffer.read(4):
                length = struct.unpack("=I", size)[0]
                if length > LIMIT:
                    return
                replies.put(json.loads(sys.stdin.buffer.read(length)))
        finally:
            stopped.set()
            replies.put(None)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        if path.exists():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as existing:
                existing.settimeout(0.5)
                try:
                    existing.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise SystemExit("Thunderbird mail bridge is already running.")
        server.bind(str(path))
        path.chmod(0o600)
        server.listen()
        server.settimeout(0.5)
        Thread(target=read_native, daemon=True).start()
        try:
            while not stopped.is_set():
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                with conn:
                    conn.settimeout(3)
                    try:
                        with conn.makefile("rb") as incoming:
                            line = incoming.readline(LIMIT + 1)
                        if not line or len(line) > LIMIT:
                            continue
                        request = json.loads(line)
                        identifier = uuid4().hex
                        payload = json.dumps({**request, "id": identifier}).encode()
                        sys.stdout.buffer.write(struct.pack("=I", len(payload)) + payload)
                        sys.stdout.buffer.flush()
                        answer = replies.get(timeout=90)
                        while answer is not None and answer.get("id") != identifier:
                            answer = replies.get(timeout=90)
                        if answer is None:
                            return
                        conn.sendall(json.dumps(answer).encode() + b"\n")
                    except (OSError, ValueError, TypeError, queue.Empty):
                        continue
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    host()

#!/usr/bin/env python3
"""A member's end of the model service: a local port whose every connection is one ssh session.

Usage: ``python3 model-tunnel.py --port N -- COMMAND...``; in real use the command is
``ssh -T <tunnel host alias>``, whose key can run nothing but the node's ``model-relay.py``. The
tunnel listens on ``127.0.0.1:N`` only and says so on stderr (``model-tunnel: listening on
127.0.0.1:N``), so programs on this machine see an ordinary ``http://127.0.0.1:N/v1``. The port is
open to every user of this machine: run it on a machine only you use.

For each connection it starts COMMAND with its stdin and stdout piped (stderr passes through, so
ssh's own messages reach the terminal) and copies bytes both ways, a thread per direction. When the
client ends its side, the command's stdin is closed and the reply still flows; when the command's
stdout ends (the server answered and closed, or ssh exited on a dropped link), the client's
connection is closed at once, so a client waiting for a reply fails rather than hangs. A command
that has not exited 5 s after its stdout ended is killed. TERM or INT stops the tunnel and every
command it started (TERM, then KILL after 5 s), and the tunnel exits 128 + the signal's number.

A command line it cannot serve is refused before it listens (exit 2): no COMMAND after ``--``, a
port outside 1-65535, a command not found on PATH. A port it cannot listen on exits 1.

It needs Python 3.9 or newer and nothing beyond the standard library.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import IO

CHUNK = 65536
GRACE_SECONDS = 5.0


def say(text: str) -> None:
    sys.stderr.write(f"model-tunnel: {text}\n")
    sys.stderr.flush()


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def client_to_command(client: socket.socket, stdin: IO[bytes]) -> None:
    """Copy the client's bytes to the command; at the client's end, close the command's stdin."""
    try:
        while True:
            data = client.recv(CHUNK)
            if not data:
                break
            write_all(stdin.fileno(), data)
    except OSError:
        pass  # the client reset, or the command stopped reading; the other direction ends it
    finally:
        stdin.close()


class Tunnel:
    def __init__(self, command: list[str]) -> None:
        self.command = command
        self.lock = threading.Lock()
        self.children: set[subprocess.Popen[bytes]] = set()
        self.stopping = False

    def serve(self, client: socket.socket) -> None:
        """One connection: one command, bytes both ways until the command's stdout ends."""
        with self.lock:
            if self.stopping:
                client.close()
                return
            try:
                proc = subprocess.Popen(
                    self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
                )
            except OSError as exc:
                say(f"cannot run {self.command[0]} ({exc.strerror or exc})")
                client.close()
                return
            self.children.add(proc)
        if proc.stdin is None or proc.stdout is None:
            raise RuntimeError("the command's pipes were not opened")
        upstream = threading.Thread(
            target=client_to_command, args=(client, proc.stdin), daemon=True
        )
        upstream.start()
        try:
            while True:
                data = os.read(proc.stdout.fileno(), CHUNK)
                if not data:
                    break
                client.sendall(data)
        except OSError:
            pass  # the client went away; stop the command below
        finally:
            with contextlib.suppress(OSError):
                client.shutdown(socket.SHUT_RDWR)  # wakes the upstream thread's recv
            proc.stdout.close()
            stop(proc, GRACE_SECONDS)  # first: a command not reading holds upstream in its write
            upstream.join(GRACE_SECONDS)
            client.close()
            with self.lock:
                self.children.discard(proc)

    def stop_all(self) -> None:
        """Stop every command still running (TERM, then KILL after the grace); start no more."""
        with self.lock:
            self.stopping = True
            children = list(self.children)
        for proc in children:
            if proc.poll() is None:
                proc.terminate()
        deadline = time.monotonic() + GRACE_SECONDS
        for proc in children:
            stop(proc, max(0.0, deadline - time.monotonic()))


def stop(proc: subprocess.Popen[bytes], grace: float) -> None:
    try:
        proc.wait(grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def parse(argv: list[str]) -> tuple[int, list[str]]:
    parser = argparse.ArgumentParser(
        prog="model-tunnel.py",
        usage="%(prog)s --port N -- COMMAND...",
        description="Listen on 127.0.0.1:N; each connection runs COMMAND, bytes copied both ways.",
    )
    parser.add_argument("--port", type=int, required=True, help="the local port (1-65535)")
    cut = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:cut])
    command = argv[cut + 1 :]
    if not command:
        parser.error("a COMMAND after -- is required")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be from 1 to 65535")
    if shutil.which(command[0]) is None:
        parser.error(f"cannot run {command[0]}: not found")
    return args.port, command


def on_signal(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def main(argv: list[str]) -> int:
    port, command = parse(argv)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "posix":  # a restart may bind at once; on Windows the option would share the port
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(("127.0.0.1", port))
        server.listen(16)
    except OSError as exc:
        say(f"cannot listen on 127.0.0.1:{port} ({exc.strerror or exc})")
        return 1
    tunnel = Tunnel(command)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    host, bound = server.getsockname()[:2]
    say(f"listening on {host}:{bound}")
    try:
        while True:
            client, _ = server.accept()
            threading.Thread(target=tunnel.serve, args=(client,), daemon=True).start()
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second signal must not cut the cleanup
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        server.close()
        tunnel.stop_all()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""The node end of a member's model-service key: stdin and stdout, joined to the model's socket.

Usage: ``/usr/bin/python3 model-relay.py SOCKET``. It is never run by hand. The service account's
``authorized_keys`` gives each member's key the line ``restrict,command="/usr/bin/python3
<home>/model-service/model-relay.py <socket>"``, naming the interpreter by its absolute path so
neither ``PATH`` nor a module system chooses it: ``restrict`` with no ``port-forwarding`` leaves the
key no forward of any kind (local, reverse or to a socket), no terminal and no agent or X11, and
``command=`` makes this relay the only thing the key can run whatever the member asks for, so no
shell and no file transfer (sshd(8), ``authorized_keys`` options; not measured on the node). ssh's
own channel carries the bytes; the member's ``model-tunnel.py`` is the other end.

The relay connects to the server's Unix socket and copies stdin to the socket and the socket to
stdout, a thread per direction. When stdin ends it shuts the socket's sending side, so a server that
reads to the end still gets its end of stream; when the server's side ends, the relay exits. It does
not wait for stdin as well: an HTTP server that closes its side has finished with the connection,
and an ssh session ends only when its command exits, so waiting would hold the member's connection
open until they hung up.

A socket that cannot be opened (no server; a file left by a crash) is refused before anything is
read: one line on stderr, ``model-relay: the model server is not running (<reason>)``, and exit 1.
A connection that breaks mid-reply ends with exit 1 and a line naming the cause.

It runs under the node's system Python, 3.9, with the standard library only.
"""

from __future__ import annotations

import contextlib
import os
import socket
import sys
import threading

CHUNK = 65536


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def stdin_to_socket(sock: socket.socket) -> None:
    """Copy stdin to the socket; at its end (or when the server has gone), shut the sending side."""
    try:
        while True:
            data = os.read(0, CHUNK)
            if not data:
                break
            sock.sendall(data)
    except OSError:
        pass  # the server closed; the other direction ends the relay
    finally:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_WR)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        sys.stderr.write("usage: model-relay.py SOCKET\n")
        return 2
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(argv[0])
    except OSError as exc:
        sock.close()
        sys.stderr.write(f"model-relay: the model server is not running ({exc.strerror or exc})\n")
        return 1
    threading.Thread(target=stdin_to_socket, args=(sock,), daemon=True).start()
    try:
        while True:
            data = sock.recv(CHUNK)
            if not data:
                return 0
            write_all(1, data)
    except OSError as exc:
        sys.stderr.write(f"model-relay: the connection ended early ({exc.strerror or exc})\n")
        return 1
    finally:
        sock.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

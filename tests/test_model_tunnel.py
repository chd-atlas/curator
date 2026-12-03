"""The model service's two transport scripts, run for real: ``model-relay.py`` (the node end, the
forced command of a group member's key) and ``model-tunnel.py`` (the member's end).

The stub ``llama-server`` listens on a Unix socket in a mode-700 folder, as the service's server
does, and the tunnel's COMMAND is the relay itself, standing in for ``ssh -T <tunnel host alias>``
(whose forced command is the relay): no ssh, no network beyond loopback. Every test that touches the
relay opens a Unix socket, which some sandboxes refuse. The scripts run under
``MODEL_SERVICE_PYTHON`` when it is set (a Python 3.9, say), else under the test interpreter.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import http.client
import json
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from chd_curator.jobs import JOB_SCRIPTS, free_port

HERE = Path(__file__).resolve().parent
JOBS = HERE.parent / "src" / "chd_curator" / "workflow" / "jobs"
RELAY = str(JOBS / "model-relay.py")
TUNNEL = str(JOBS / "model-tunnel.py")
STUB = str(HERE / "fakes" / "llama_server.py")
PY = os.environ.get("MODEL_SERVICE_PYTHON") or sys.executable
ALIAS = "openai_compat:stub-model@0123456789ab"
REQUEST = b"GET /props HTTP/1.1\r\nHost: model\r\nConnection: close\r\n\r\n"


@pytest.fixture
def sock(tmp_path: Path) -> Path:
    """Where the server listens: a socket in a folder only its owner can enter."""
    folder = tmp_path / "s"
    folder.mkdir(mode=0o700)
    return folder / "model.sock"


@contextlib.contextmanager
def stub(path: Path, **env: str) -> Iterator[None]:
    """The stub server on ``path``, once it accepts; killed by its own pid afterwards."""
    proc = subprocess.Popen(
        [sys.executable, STUB, "--host", str(path), "--alias", ALIAS, "-np", "4", "-c", "32768"],
        env={**os.environ, "STUB_LIFETIME": "60", **env}, stdout=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 20
        while True:
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.connect(str(path))
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    assert proc.poll() is None and time.monotonic() < deadline, "no stub listened"
            time.sleep(0.05)
        yield
    finally:
        proc.kill()
        proc.wait()


@contextlib.contextmanager
def tunnel(*command: str) -> Iterator[tuple[int, str, subprocess.Popen[bytes]]]:
    """The tunnel on a free port, once it has said where it listens: (port, that line, process).
    Afterwards it is sent TERM (it stops the commands it started) and, if still there, killed."""
    port = free_port()
    proc = subprocess.Popen(
        [PY, TUNNEL, "--port", str(port), "--", *command], stderr=subprocess.PIPE
    )
    try:
        assert proc.stderr is not None
        assert select.select([proc.stderr], [], [], 20)[0], "the tunnel said nothing"
        line = proc.stderr.readline().decode()
        threading.Thread(target=proc.stderr.read, daemon=True).start()  # drain what follows
        yield port, line, proc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def _read_to_end(conn: socket.socket) -> bytes:
    got = b""
    while chunk := conn.recv(65536):
        got += chunk
    return got


def _gone(pid: int) -> bool:
    """True when no live process has this pid (a zombie counts as gone)."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return True
    return state == "Z"


def _non_loopback_ipv4() -> str | None:
    """The address this machine would send from to a TEST-NET-1 host (a UDP connect sends no
    packet), or None when there is no route or only loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            return None
        address = str(probe.getsockname()[0])
    return None if address.startswith("127.") else address


def test_the_relay_carries_a_request_and_its_reply(sock: Path) -> None:
    """The request on stdin reaches the socket, the reply comes back on stdout, and the relay exits
    0 once the server has closed, with its stdin still open: an ssh session ends only when its
    command does, so a relay that also waited for stdin would hold the member's connection."""
    with stub(sock):
        proc = subprocess.Popen(
            [PY, RELAY, str(sock)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )  # fmt: skip
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        try:
            proc.stdin.write(REQUEST)
            proc.stdin.flush()
            code = proc.wait(10)
            out, err = proc.stdout.read(), proc.stderr.read()
        finally:
            proc.kill()
            proc.wait()
            proc.stdin.close()
    head, _, body = out.partition(b"\r\n\r\n")
    assert (code, err) == (0, b"")
    assert head.split(b"\r\n")[0] == b"HTTP/1.0 200 OK"
    assert json.loads(body)["model_alias"] == ALIAS


@pytest.mark.parametrize("state", ["missing", "stale"])
def test_the_relay_says_the_server_is_not_running(sock: Path, state: str) -> None:
    """No socket, or the file a crashed server left (nobody listens on it): exit 1, nothing on
    stdout, one line naming the cause."""
    if state == "stale":
        with socket.socket(socket.AF_UNIX) as dead:
            dead.bind(str(sock))
    done = subprocess.run([PY, RELAY, str(sock)], input=REQUEST, capture_output=True, timeout=20)
    reason = os.strerror(errno.ENOENT if state == "missing" else errno.ECONNREFUSED)
    assert (done.returncode, done.stdout) == (1, b"")
    assert done.stderr.decode() == f"model-relay: the model server is not running ({reason})\n"


def test_props_through_the_tunnel(sock: Path) -> None:
    """An ordinary HTTP client on the member's loopback reaches the server, and the tunnel serves a
    second connection after the first has ended."""
    with stub(sock), tunnel(PY, RELAY, str(sock)) as (port, _, _):
        for _ in range(2):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/props")
            reply = conn.getresponse()
            assert (reply.status, json.loads(reply.read())["model_alias"]) == (200, ALIAS)
            conn.close()


def test_four_requests_pass_the_tunnel_at_once(sock: Path) -> None:
    """Each connection gets its own session: four chat requests, each held 1 s by the server,
    finish together (one after another they would take 4 s)."""
    keys = [f"PMID:9100000{i}" for i in range(4)]
    with stub(sock, STUB_DELAY="1"), tunnel(PY, RELAY, str(sock)) as (port, _, _):

        def post(key: str) -> tuple[int, str]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            body = json.dumps({"messages": [{"role": "user", "content": key}]})
            conn.request("POST", "/v1/chat/completions", body, {"Connection": "close"})
            reply = conn.getresponse()
            content = json.loads(reply.read())["choices"][0]["message"]["content"]
            conn.close()
            return reply.status, json.loads(content)["pmid"]

        start = time.monotonic()
        with ThreadPoolExecutor(4) as pool:
            replies = list(pool.map(post, keys))
        elapsed = time.monotonic() - start
    assert replies == [(200, key) for key in keys]
    assert elapsed < 3, elapsed


def test_end_of_stream_crosses_the_tunnel_and_the_relay(sock: Path) -> None:
    """A client that half-closes is answered by a server that reads to the end (an echo): the
    tunnel closes the command's stdin, the relay shuts the socket's sending side. An HTTP server
    answers once it has read the request, so the tests above pass without either half-close."""

    def echo_once(listener: socket.socket) -> None:
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(20)
            conn.sendall(_read_to_end(conn))

    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(sock))
        listener.listen(1)
        listener.settimeout(20)
        threading.Thread(target=echo_once, args=(listener,), daemon=True).start()
        with (
            tunnel(PY, RELAY, str(sock)) as (port, _, _),
            socket.create_connection(("127.0.0.1", port), timeout=5) as client,
        ):
            client.sendall(b"ping")
            client.shutdown(socket.SHUT_WR)
            assert _read_to_end(client) == b"ping"


def test_a_dropped_link_closes_the_client_connection() -> None:
    """When the link ends (ssh exits: it gave up on the node, or the key was refused) the member's
    connection is closed at once, so a client waiting for a reply fails instead of hanging; a read
    still open after 5 s raises."""
    with (
        tunnel(sys.executable, "-c", "import sys; sys.stdin.readline()") as (port, _, _),
        socket.create_connection(("127.0.0.1", port), timeout=5) as client,
    ):
        client.sendall(REQUEST)
        assert client.recv(1024) == b""


def test_the_tunnel_listens_on_loopback_only() -> None:
    """The line names the bound address. On Linux every 127/8 address reaches the loopback
    interface, so a listener on 0.0.0.0 would accept 127.0.0.2; the machine's own network address
    is tried as well when it has one."""
    with tunnel(sys.executable, "-c", "pass") as (port, line, _):
        assert line == f"model-tunnel: listening on 127.0.0.1:{port}\n"
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.2", port), timeout=2).close()
        other = _non_loopback_ipv4()
        if other is None:
            pytest.skip("no non-loopback IPv4 address; the loopback checks above ran")
        with pytest.raises(OSError):
            socket.create_connection((other, port), timeout=2).close()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_stops_the_tunnel_and_the_commands_it_started(tmp_path: Path, sig: int) -> None:
    """TERM or INT (Ctrl-C) stops the tunnel with exit 128 + the signal, and the command serving an
    open connection is stopped with it rather than left running."""
    pidfile = tmp_path / "command.pid"
    code = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
    pid = 0
    try:
        with (
            tunnel(sys.executable, "-c", code, str(pidfile)) as (port, _, proc),
            socket.create_connection(("127.0.0.1", port), timeout=5),
        ):
            deadline = time.monotonic() + 10
            while not (pidfile.exists() and pidfile.read_text()):
                assert time.monotonic() < deadline, "the command never started"
                time.sleep(0.05)
            pid = int(pidfile.read_text())
            proc.send_signal(sig)
            assert proc.wait(10) == 128 + sig
            deadline = time.monotonic() + 5
            while not _gone(pid):
                assert time.monotonic() < deadline, "the command outlived the tunnel"
                time.sleep(0.05)
    finally:
        if pid:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (["--port", "8090"], "a COMMAND after -- is required"),
        (["--port", "8090", "--"], "a COMMAND after -- is required"),
        (["--", "true"], "the following arguments are required: --port"),
        (["--port", "0", "--", "true"], "--port must be from 1 to 65535"),
        (
            ["--port", "8090", "--", "no-such-command-zq7"],
            "cannot run no-such-command-zq7: not found",
        ),
    ],
)
def test_the_tunnel_refuses_a_command_line_it_cannot_serve(args: list[str], error: str) -> None:
    """Exit 2 before listening, with the reason as the last line."""
    done = subprocess.run([PY, TUNNEL, *args], capture_output=True, text=True, timeout=20)
    assert done.returncode == 2
    assert done.stderr.splitlines()[-1] == f"model-tunnel.py: error: {error}"


def test_both_scripts_are_python_3_9() -> None:
    """The node runs the relay under its system Python 3.9, and a member's machine may have nothing
    newer: both scripts parse as 3.9 and import only the standard library. The grammar check does
    not see a newer library call; ``MODEL_SERVICE_PYTHON`` runs the tests above under a real 3.9."""
    scripts = [name for name in JOB_SCRIPTS if name.endswith(".py")]
    assert scripts == ["model-relay.py", "model-tunnel.py"]
    for name in scripts:
        tree = ast.parse((JOBS / name).read_text(), feature_version=(3, 9))
        roots = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        assert roots and roots <= sys.stdlib_module_names, (name, roots - sys.stdlib_module_names)

"""``serve-model.sh`` and ``model-service.service``: one register entry's server, run as a service.

The launcher is run for real (bash, its own shebang) with a fake ``singularity`` first on PATH. The
fake appends its argv to a log as one JSON line, drops ``exec``, its options (``--cleanenv``,
``--bind DIR``) and the image, and runs the rest here: ``python`` as the test interpreter and
``llama-server`` as the stub (tests/fakes/llama_server.py). Each step replaces the process (the
launcher's ``exec``, the fake's ``os.execv``), so the launcher's pid becomes the stub's. The
register is a temp copy of run 3's entry whose two weight files are small temp files (its
``model_key`` recomputed: the key covers the pinned weights), passed as ``MODEL_REGISTER``.

Tests that start a server or leave a socket file open a Unix socket, which some sandboxes refuse;
the refusals that stop before any socket (a setting, the image, the weights, the folder) do not.
"""

from __future__ import annotations

import configparser
import contextlib
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from chd_curator.jobs import JOB_SCRIPTS
from chd_curator.register import REGISTER_PATH, Entry, find_entry, load_register
from chd_curator.service import service_flags
from chd_curator.site import BackendSpec, model_key

HERE = Path(__file__).resolve().parent
JOBS = HERE.parent / "src" / "chd_curator" / "workflow" / "jobs"
SERVE = JOBS / "serve-model.sh"
UNIT = JOBS / "model-service.service"
DOC = HERE.parent / "docs" / "model-service.md"
STUB = HERE / "fakes" / "llama_server.py"
ROLE = "triage-screen"
NAME = "deepseek-v4-flash-cpu-think"
REQUIRED = ("MODEL_ROLE", "MODEL_ENTRY", "WEIGHTS_DIR", "IMAGE", "IMAGE_SHA256", "SOCKET")

FAKE_SINGULARITY = """\
import json, os, sys

args = sys.argv[1:]
with open(os.environ["FAKE_SINGULARITY_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if args[:1] != ["exec"]:
    sys.exit("fake singularity: only exec")
i = 1
while args[i].startswith("-"):
    if args[i] == "--bind":
        i += 2
    elif args[i] == "--cleanenv":
        i += 1
    else:
        sys.exit("fake singularity: unknown option " + args[i])
command = args[i + 1 :]
run = {{"python": [{py!r}], "llama-server": [{py!r}, {stub!r}]}}[command[0]] + command[1:]
step = os.environ.get("FAKE_FLAGS_STEP")
if command[0] == "python" and step:
    import subprocess

    printed = subprocess.run(run, stdout=subprocess.PIPE, check=False).stdout
    if step == "prints-then-fails":
        sys.stdout.buffer.write(printed)
        sys.exit(255)
    sys.exit(0)  # "prints-nothing"
os.execv(run[0], run)
"""


@dataclass
class Kit:
    tmp: Path
    env: dict[str, str]
    settings: dict[str, str]
    env_file: Path
    sock: Path
    weights: Path
    files: list[Path]
    image: Path
    register: Path
    entry: Entry
    log: Path
    pidfile: Path
    procs: list[subprocess.Popen[bytes]] = field(default_factory=list)


def _register(tmp: Path, weights: Path) -> tuple[Path, list[Path]]:
    """Run 3's entry with its weight pins replaced by two small files written into ``weights``."""
    data = YAML(typ="safe").load(REGISTER_PATH.read_text(encoding="utf-8"))
    raw = next(e for e in data["entries"] if (e["role"], e["name"]) == (ROLE, NAME))
    settings = raw["backend"]["settings"]
    files = []
    for i, pin in enumerate(settings["weights"]["files"], start=1):
        body = f"weights, part {i}".encode()
        path = weights / ("DeepSeek-V4-Flash-0731" + pin["name"].removeprefix("…"))
        path.write_bytes(body)
        pin.update(bytes=len(body), sha256=hashlib.sha256(body).hexdigest())
        files.append(path)
    spec = BackendSpec(
        id="t", kind=raw["backend"]["kind"], model=raw["backend"]["model"], settings=settings,
        context_tokens=1, concurrency=1, key_env=None,
    )  # fmt: skip
    raw["model_key"] = model_key(spec)
    path = tmp / "register.yaml"
    with path.open("w", encoding="utf-8") as out:
        YAML(typ="safe").dump({"entries": [raw]}, out)
    return path, files


@pytest.fixture
def kit(tmp_path: Path) -> Iterator[Kit]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "fake_singularity.py"
    fake.write_text(FAKE_SINGULARITY.format(py=sys.executable, stub=str(STUB)))
    wrapper = bindir / "singularity"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
    wrapper.chmod(0o755)
    weights = tmp_path / "weights"
    weights.mkdir()
    register, files = _register(tmp_path, weights)
    image = tmp_path / "curator-llama.sif"
    image.write_bytes(b"not really an image")
    run = Path(tempfile.mkdtemp(prefix="sm-"))  # mode 700; short: a socket path holds 107 bytes
    sock = run / "model.sock"
    settings = {
        "MODEL_ROLE": ROLE,
        "MODEL_ENTRY": NAME,
        "WEIGHTS_DIR": str(weights),
        "IMAGE": str(image),
        "IMAGE_SHA256": hashlib.sha256(image.read_bytes()).hexdigest(),
        "SOCKET": str(sock),
        "MODEL_REGISTER": str(register),
    }
    env = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_SINGULARITY_LOG": str(tmp_path / "singularity.log"),
        "STUB_PIDFILE": str(tmp_path / "stub.pid"),
        "STUB_LIFETIME": "60",
        "HOME": str(tmp_path / "home"),  # the launcher looks in it: never the real one
    }
    env.pop("XDG_CONFIG_HOME", None)
    for name in (*settings, "CPUS", "NUMACTL"):
        env.pop(name, None)
    entry = find_entry(ROLE, NAME, load_register(register))
    k = Kit(
        tmp_path, env, settings, tmp_path / "service.env", sock, weights, files, image, register,
        entry, tmp_path / "singularity.log", tmp_path / "stub.pid",
    )  # fmt: skip
    _write_env(k)
    try:
        yield k
    finally:
        for proc in k.procs:
            proc.kill()
            proc.wait()
        if k.pidfile.exists():
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(k.pidfile.read_text()), signal.SIGKILL)
        with contextlib.suppress(FileNotFoundError):
            run.chmod(0o700)
        shutil.rmtree(run, ignore_errors=True)


def _write_env(kit: Kit, **changes: str | None) -> None:
    """The settings file: the kit's settings with ``changes`` (``None`` leaves a name out)."""
    values = {**kit.settings, **changes}
    kit.env_file.write_text(
        "".join(f"{k}={shlex.quote(v)}\n" for k, v in values.items() if v is not None)
    )


def _run(kit: Kit, argv: list[str] | None = None) -> subprocess.CompletedProcess[str]:
    """The launcher run to its end (a refusal); one that starts a server instead times out."""
    args = [str(kit.env_file)] if argv is None else argv
    return subprocess.run(
        [str(SERVE), *args], env=kit.env, capture_output=True, text=True, timeout=30
    )


def _start(kit: Kit) -> subprocess.Popen[bytes]:
    with (kit.tmp / "launcher.err").open("wb") as err:
        proc = subprocess.Popen(
            [str(SERVE), str(kit.env_file)], env=kit.env, stdout=subprocess.DEVNULL, stderr=err
        )
    kit.procs.append(proc)
    return proc


def _calls(kit: Kit) -> list[list[str]]:
    return [json.loads(line) for line in kit.log.read_text().splitlines()]


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: Path) -> None:
        super().__init__("localhost", timeout=10)
        self._path = str(path)

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(self._path)
        self.sock = sock


def _get(path: Path, url: str) -> tuple[int, Any]:
    conn = _UnixConnection(path)
    try:
        conn.request("GET", url)
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read())
    finally:
        conn.close()


def _props(kit: Kit, proc: subprocess.Popen[bytes]) -> dict[str, Any]:
    """``/props`` from the launcher's server, once it answers; fails if the launcher has exited."""
    deadline = time.monotonic() + 30
    while True:
        try:
            status, body = _get(kit.sock, "/props")
        except (FileNotFoundError, ConnectionRefusedError):
            assert proc.poll() is None, (kit.tmp / "launcher.err").read_text()
            assert time.monotonic() < deadline, "no server answered"
            time.sleep(0.05)
            continue
        assert status == 200, body
        return dict(body)


def test_the_launcher_starts_the_entrys_server_on_the_socket(kit: Kit) -> None:
    proc = _start(kit)
    props = _props(kit, proc)
    assert props["model_alias"] == kit.entry.model_key
    assert props["total_slots"] == 4 and props["default_generation_settings"]["n_ctx"] == 8192
    assert props["model_path"] == str(kit.files[0])
    assert int(kit.pidfile.read_text()) == proc.pid  # exec throughout (the fake singularity too)
    image = ["exec", "--cleanenv", "--bind", str(kit.weights), str(kit.image)]
    flags = service_flags(kit.entry, kit.files[0], kit.sock)
    assert flags[-1] == "--no-slots"  # the last flag has no NUL after it, and still arrives
    assert _calls(kit) == [
        [*image, "python", "-m", "chd_curator.service", "flags", ROLE, NAME, str(kit.weights),
         str(kit.sock), str(kit.register)],
        [*image, "llama-server", *flags],
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("name", "value"), [*((name, None) for name in REQUIRED), ("IMAGE_SHA256", "")]
)
def test_a_missing_setting_starts_nothing(kit: Kit, name: str, value: str | None) -> None:
    """Only the settings file counts: the launcher's own environment holds a good value of every
    setting, and the one left out of the file is still refused."""
    kit.env.update(kit.settings)
    _write_env(kit, **{name: value})
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert f"does not set {name}" in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


@pytest.mark.parametrize("compgen", ["with compgen", "without compgen"])
@pytest.mark.parametrize("prefix", ["SINGULARITYENV_", "APPTAINERENV_"])
def test_a_variable_cleanenv_would_still_pass_starts_nothing(
    kit: Kit, prefix: str, compgen: str
) -> None:
    """``--cleanenv`` still hands the container every ``SINGULARITYENV_X`` as ``X`` (apptainer
    reads ``APPTAINERENV_`` too), so ``LLAMA_ARG_CTX_SIZE`` could reach the server that way. A
    bash built without programmable completion has no ``compgen`` (played here by disabling it
    through ``BASH_ENV``), so the guard must not rely on it: a failed ``$(compgen -e)`` in a
    ``for`` list is an empty list, not an error, even under ``set -e``."""
    if compgen == "without compgen":
        (kit.tmp / "no-compgen.sh").write_text("enable -n compgen\n")
        kit.env["BASH_ENV"] = str(kit.tmp / "no-compgen.sh")
    kit.env[prefix + "LLAMA_ARG_CTX_SIZE"] = "999"
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert f"{prefix}LLAMA_ARG_CTX_SIZE" in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


@pytest.mark.parametrize("where", ["home", "xdg", "home dangling symlink"])
def test_a_llama_cpp_config_file_is_refused(kit: Kit, where: str) -> None:
    """llama.cpp applies ``config.ini`` from ``${XDG_CONFIG_HOME:-$HOME/.config}/llama.cpp``
    before the environment and the command line, and singularity binds the account's home even
    under ``--cleanenv`` (which sets ``HOME`` inside to the account's home), so such a file
    would set whatever the command line leaves unset while the answers keep the entry's model
    key. The ``$HOME/.config`` one is checked always; the XDG one too when ``XDG_CONFIG_HOME``
    is set, a conservative over-refusal (``--cleanenv`` drops that variable, so llama.cpp inside
    never sees it). A dangling symlink counts: the ``-L`` branch is what refuses it."""
    home = kit.tmp / "home"
    xdg = kit.tmp / "xdg"
    folder = (home / ".config") if where.startswith("home") else xdg
    if where == "xdg":
        kit.env["XDG_CONFIG_HOME"] = str(xdg)
    (folder / "llama.cpp").mkdir(parents=True)
    config = folder / "llama.cpp" / "config.ini"
    if where.endswith("dangling symlink"):
        config.symlink_to(kit.tmp / "nowhere.ini")
        assert not config.exists()
    else:
        config.write_text("[*]\nthreads-batch = 3\n")
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert str(config) in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


def test_an_unset_home_is_refused_not_a_crash(kit: Kit) -> None:
    """Without the check ``set -u`` would exit 1, which the unit retries each minute, up to five
    starts an hour; a HOME that is not set is a configuration error (exit 2) the operator has to
    fix."""
    del kit.env["HOME"]
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert "HOME is not set" in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


def test_an_ifs_set_by_the_settings_file_does_not_hide_an_exported_variable(kit: Kit) -> None:
    """The settings file is sourced, so it can set ``IFS``; a check that split ``declare -p``
    output with ``read`` then took the attributes from the wrong field and skipped the export."""
    kit.env_file.write_text(kit.env_file.read_text() + "IFS=:\nexport SINGULARITYENV_X=1\n")
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert "SINGULARITYENV_X is exported" in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


def test_only_an_exported_singularityenv_variable_is_refused(kit: Kit) -> None:
    """A variable set in the settings file without ``export`` (and not already exported by the
    launcher's environment) never reaches singularity, so it is not refused (the loop used to
    list shell variables too); the same one exported is."""
    kit.env_file.write_text(kit.env_file.read_text() + "SINGULARITYENV_X=1\n")
    proc = _start(kit)
    _props(kit, proc)  # started: no refusal
    kit.env_file.write_text(kit.env_file.read_text() + "export SINGULARITYENV_X\n")
    proc.kill()
    proc.wait()
    kit.log.unlink()
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert "SINGULARITYENV_X" in done.stderr
    assert not kit.log.exists()


@pytest.mark.parametrize("given", ["nothing", "a missing file", "a relative name"])
def test_no_settings_file_starts_nothing(kit: Kit, given: str) -> None:
    """A relative name is refused even for a good file in the working directory: bash's
    ``source`` looks a name without a slash up on PATH first, so it could read another file."""
    kit.env.update(kit.settings)
    argv = {"nothing": [], "a missing file": [str(kit.tmp / "absent.env")],
            "a relative name": [kit.env_file.name]}[given]  # fmt: skip
    done = subprocess.run(
        [str(SERVE), *argv], env=kit.env, capture_output=True, text=True, timeout=30, cwd=kit.tmp
    )
    assert done.returncode == 2, done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


def test_a_changed_image_starts_nothing(kit: Kit) -> None:
    kit.image.write_bytes(b"another image")
    done = _run(kit)
    assert done.returncode == 1, done.stderr
    assert f"the image {kit.image} has sha256" in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


@pytest.mark.parametrize("folder", ["missing", "mode 000"])
def test_a_weights_folder_that_cannot_be_read_is_retried(kit: Kit, folder: str) -> None:
    """Exit 1, which the unit restarts (up to five starts an hour): at boot, or after a power cut,
    the share may not be mounted yet. Without this check a missing folder under real singularity
    fails the bind (exit 2, no restart); an unreadable one already gives exit 3, so exit 1, through
    service.py, and the check buys an earlier refusal and a clearer message there."""
    if folder == "missing":
        _write_env(kit, WEIGHTS_DIR=str(kit.tmp / "absent"))
    else:
        kit.weights.chmod(0)
    try:
        done = _run(kit)
    finally:
        kit.weights.chmod(0o700)
    assert done.returncode == 1, done.stderr
    assert "cannot read the weights folder" in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


def test_a_weight_file_that_cannot_be_read_is_retried(kit: Kit) -> None:
    """The flags step exits 3 when it cannot read a weight file (an I/O error on the share, say):
    exit 1, retried, where a file that differs from its pin (below) is exit 2."""
    kit.files[1].chmod(0)
    try:
        done = _run(kit)
    finally:
        kit.files[1].chmod(0o600)
    assert done.returncode == 1, done.stderr
    assert "could not read the weights (flags step exit 3)" in done.stderr
    assert len(_calls(kit)) == 1 and not kit.pidfile.exists()


def test_changed_weights_start_nothing(kit: Kit) -> None:
    body = kit.files[1].read_bytes()
    kit.files[1].write_bytes(body[:-1] + b"X")  # same size, one byte differs
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert "00002-of-00002.gguf does not match its pinned sha256" in done.stderr
    assert len(_calls(kit)) == 1  # the flags step ran and refused; llama-server never did
    assert not kit.pidfile.exists()


@pytest.mark.parametrize(
    ("step", "said"),
    [("prints-then-fails", "refused (exit 255)"), ("prints-nothing", "came back empty")],
)
def test_only_a_clean_flags_step_that_printed_flags_starts_the_server(
    kit: Kit, step: str, said: str
) -> None:
    """A failed flags step is refused whatever it printed first (the flags may be cut short), and
    a clean one that printed nothing is refused too. ``service flags`` itself does neither, so
    the fake singularity plays it."""
    kit.env["FAKE_FLAGS_STEP"] = step
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert said in done.stderr
    assert len(_calls(kit)) == 1 and not kit.pidfile.exists()


def _another_users_folder() -> Path:
    root = Path("/root")
    try:
        info = root.stat()
    except OSError:
        pytest.skip("/root cannot be read here")
    if info.st_uid == os.getuid() or info.st_mode & 0o777 != 0o700:
        pytest.skip("/root is not another user's mode-700 folder here")
    return root


@pytest.mark.parametrize("folder", ["755", "710", "600", "missing", "another user's"])
def test_an_open_socket_folder_is_refused(kit: Kit, folder: str) -> None:
    """The folder must be the running user's and mode 700, exactly; one that cannot be read is
    refused too. The last case is a mode-700 folder of another user's: only ownership is off."""
    if folder == "missing":
        kit.sock.parent.rmdir()
    elif folder == "another user's":
        _write_env(kit, SOCKET=str(_another_users_folder() / "model.sock"))
    else:
        kit.sock.parent.chmod(int(folder, 8))
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert "socket's folder" in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


def test_a_file_that_is_not_a_socket_is_refused_and_kept(kit: Kit) -> None:
    kit.sock.write_text("not a socket")
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert f"{kit.sock} exists and is not a socket" in done.stderr
    assert kit.sock.read_text() == "not a socket"
    assert not kit.log.exists()


def test_a_socket_that_accepts_and_does_not_answer_is_kept(kit: Kit) -> None:
    """Something holds the socket: it accepts each connection and closes it without a reply (curl
    exits 52, or 55/56 by timing). Only a refused connection proves a socket dead, so this one is
    kept and nothing starts beside it."""
    stop = threading.Event()
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(kit.sock))
        listener.listen(8)
        listener.settimeout(0.1)

        def close_each() -> None:
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                conn.close()

        thread = threading.Thread(target=close_each, daemon=True)
        thread.start()
        inode = kit.sock.stat().st_ino
        try:
            done = _run(kit)
        finally:
            stop.set()
            thread.join(5)
    assert done.returncode == 1, done.stderr
    assert f"something accepted a connection on {kit.sock} and gave no HTTP answer" in done.stderr
    assert kit.sock.stat().st_ino == inode
    assert not kit.log.exists() and not kit.pidfile.exists()


@pytest.mark.parametrize("code", [2, 4, 126, 127])
def test_a_curl_that_cannot_run_the_check_is_a_refusal_naming_curl(kit: Kit, code: int) -> None:
    """A curl too old for ``--unix-socket`` exits 2 (one built without it, 4; one that cannot be
    run, 126 or 127): the check did not run, which must not read as a finding about the socket."""
    fake = kit.tmp / "bin" / "curl"
    fake.write_text(f"#!/bin/sh\nexit {code}\n")
    fake.chmod(0o755)
    with socket.socket(socket.AF_UNIX) as dead:
        dead.bind(str(kit.sock))
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert f"curl could not check {kit.sock} (curl exit {code})" in done.stderr
    assert kit.sock.is_socket() and not kit.log.exists() and not kit.pidfile.exists()


@pytest.mark.parametrize(
    ("missing", "setting"),
    [("curl", {}), ("singularity", {}), ("sha256sum", {}), ("stat", {}),
     ("taskset", {"CPUS": "0"}), ("numactl", {"NUMACTL": "--localalloc"})],
)  # fmt: skip
def test_a_missing_tool_starts_nothing(kit: Kit, missing: str, setting: dict[str, str]) -> None:
    """Every tool the launcher may need is checked before anything starts: curl runs only once a
    socket file is left behind (after a crash), so without the check its absence would surface
    then, and taskset or numactl only when CPUS or NUMACTL asks for them. PATH holds only the
    tools the launcher uses, less the missing one."""
    tools = kit.tmp / "tools"
    tools.mkdir()
    for name in ("curl", "sha256sum", "stat", "taskset", "dirname", "id", "rm", "mktemp"):
        if name != missing:
            found = shutil.which(name)
            assert found, name
            (tools / name).symlink_to(found)
    bindir = kit.tmp / "bin"
    if missing == "singularity":
        (bindir / "singularity").unlink()
    kit.env["PATH"] = f"{bindir}{os.pathsep}{tools}"
    _write_env(kit, **setting)
    done = _run(kit)
    assert done.returncode == 2, done.stderr
    assert f"{missing} is not on PATH" in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()


def test_a_stale_socket_is_removed_and_the_server_starts(kit: Kit) -> None:
    with socket.socket(socket.AF_UNIX) as dead:
        dead.bind(str(kit.sock))  # bound, never listened, closed: a crashed server's leftover
    assert kit.sock.is_socket()
    proc = _start(kit)
    assert _props(kit, proc)["model_alias"] == kit.entry.model_key


@pytest.mark.parametrize("state", ["ready", "loading"])
def test_a_live_server_on_the_socket_is_not_replaced(kit: Kit, state: str) -> None:
    """A server still loading answers ``/health`` with 503; it is live all the same, and a second
    server would load the model a second time beside it."""
    first = subprocess.Popen(
        [sys.executable, str(STUB), "--host", str(kit.sock), "--alias", "first"],
        env={**os.environ, "STUB_LIFETIME": "60",
             "STUB_HEALTH_503": "1000000" if state == "loading" else "0"},
        stdout=subprocess.DEVNULL,
    )  # fmt: skip
    kit.procs.append(first)
    deadline = time.monotonic() + 20
    while True:
        try:
            status = _get(kit.sock, "/health")[0]
            break
        except (FileNotFoundError, ConnectionRefusedError):
            assert first.poll() is None and time.monotonic() < deadline, "no stub listened"
            time.sleep(0.05)
    assert status == (503 if state == "loading" else 200)
    inode = kit.sock.stat().st_ino
    done = _run(kit)
    assert done.returncode == 1, done.stderr
    assert f"a server already answers on {kit.sock}" in done.stderr
    assert not kit.log.exists() and not kit.pidfile.exists()
    assert first.poll() is None and kit.sock.stat().st_ino == inode
    if state == "ready":
        assert _get(kit.sock, "/props")[1]["model_alias"] == "first"


def test_cpus_pin_the_server(kit: Kit) -> None:
    _write_env(kit, CPUS="0")
    proc = _start(kit)
    _props(kit, proc)
    pid = int(kit.pidfile.read_text())
    assert pid == proc.pid
    assert os.sched_getaffinity(pid) == {0}


def test_the_unit_runs_the_launcher_and_restarts_on_failure() -> None:
    unit = configparser.ConfigParser(interpolation=None, strict=True)
    unit.optionxform = str  # type: ignore[assignment,method-assign]
    unit.read_string(UNIT.read_text())
    service = unit["Service"]
    assert service["ExecStart"] == "%h/model-service/serve-model.sh %h/model-service/service.env"
    assert (service["Restart"], service["RestartSec"]) == ("on-failure", "60")
    # Exit 2 is the launcher's configuration refusal (a weights mismatch among them, which would
    # read ~155 GB again every minute): it waits for the operator. Crashes and exit 1 restart.
    assert service["RestartPreventExitStatus"] == "2"
    # Each start re-hashes ~155 GB, so a server that fails the same way after every start would
    # re-read it forever. Five starts an hour bound that loop; the cost is that a share not
    # mounted yet gets about five minutes of retries. Both belong in [Unit] (systemd.unit(5)).
    assert unit["Unit"]["StartLimitIntervalSec"] == "1h"
    assert unit["Unit"]["StartLimitBurst"] == "5"
    assert unit["Install"]["WantedBy"] == "default.target"
    assert {"serve-model.sh", "model-service.service"} <= set(JOB_SCRIPTS)


def test_the_doc_gives_every_member_one_relay_command() -> None:
    """The operator's key line and the member's agree, and name the relay and the socket where the
    unit's folder puts them."""
    lines = [line for line in DOC.read_text().splitlines() if line.startswith("restrict,")]
    commands = {re.sub(r" ssh-ed25519 .*", "", line) for line in lines}
    assert len(lines) >= 2 and commands == {
        'restrict,command="/usr/bin/python3 <home>/model-service/model-relay.py '
        '<home>/model-service/run/model.sock"'
    }


def test_the_doc_keeps_the_image_off_the_share() -> None:
    """The image is an executable the service runs: root on any machine that mounts the share
    could swap it between the launcher's hash and singularity's open, so it stays in the
    account's home, and it is pulled by digest, never by a tag that can move."""
    doc = DOC.read_text()
    assert not [line for line in doc.splitlines() if "curator-llama" in line and "<share>" in line]
    layout = doc.split("```text\n<home>/model-service/", 1)[1].split("```", 1)[0]
    folder = "<home>/model-service/"
    entries = {}
    for line in layout.splitlines():
        if line and not line[0].isspace():
            folder = line.split()[0]
        elif line.split():
            entries[line.split()[0]] = folder
    assert entries["curator-llama.sif"] == "<home>/model-service/"
    assert entries["weights/"] == "<share>/<svc>/"
    assert "@sha256:sha256:" not in doc
    assert "the hex after `@sha256:`" in doc
    assert "\nIMAGE=<home>/model-service/curator-llama.sif\n" in doc
    assert (
        "singularity pull <home>/model-service/curator-llama.sif "
        "docker://ghcr.io/chd-atlas/curator-llama@sha256:<digest>\n"
    ) in doc

"""The local-model job scripts, run against a stub ``llama-server``: no model, no cluster.

``serve-and-ask.sh`` is run for real (bash, the stub, a ``chd-curator`` wrapper over the test
interpreter). The tests assert what the benchmark's ledger says went wrong: a server that died
while loading (the client waited 20 minutes), a zombie counted as alive, a server left running,
and server flags that would have page-mapped the model from GPFS or silently turned thinking on.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from chd_curator.cli import app
from chd_curator.jobs import JOB_SCRIPTS, local_site_text
from chd_curator.site import load_site, model_key

HERE = Path(__file__).resolve().parent
JOBS = HERE.parent / "src" / "chd_curator" / "workflow" / "jobs"
SERVE = JOBS / "serve-and-ask.sh"
RULES_ROOT = HERE / "fixtures" / "roles"
STUB = HERE / "fakes" / "llama_server.py"
runner = CliRunner()
GOOD_ARGS = "--load-mode none --reasoning off --jinja"


def _sh(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


@pytest.fixture
def kit(tmp_path: Path) -> dict[str, str]:
    """An environment with the stub as ``llama-server`` and a ``chd-curator`` wrapper."""
    py = sys.executable
    server = _sh(tmp_path / "llama-server", f'exec "{py}" "{STUB}" "$@"\n')
    cli = _sh(tmp_path / "chd-curator", f'exec "{py}" -m chd_curator "$@"\n')
    return {
        **os.environ,
        "LLAMA_SERVER": str(server),
        "CHD_CURATOR": str(cli),
        "CHD_CURATOR_PYTHON": py,
        "SERVE_POLL_SECONDS": "0.1",
        "SERVE_WAIT_SECONDS": "20",
        "SERVE_GRACE_SECONDS": "1",
        "SERVE_WORKDIR": str(tmp_path / "work"),
        "STUB_PIDFILE": str(tmp_path / "stub.pid"),
        "STUB_REQUEST_LOG": str(tmp_path / "requests.log"),
        "STUB_ARGS_FILE": str(tmp_path / "stub.args"),
    }


@pytest.fixture(autouse=True)
def _no_stub_survives(tmp_path: Path) -> Iterator[None]:
    """Kill the stub named in the pidfile whatever the test did (a timeout kills bash only)."""
    yield
    pidfile = tmp_path / "stub.pid"
    if pidfile.exists():
        with contextlib.suppress(ProcessLookupError, ValueError):
            os.kill(int(pidfile.read_text()), signal.SIGKILL)


def _site(tmp_path: Path, server_args: str | None = GOOD_ARGS) -> Path:
    path = tmp_path / "site.yaml"
    flags = "" if server_args is None else f"      server_args: {json.dumps(server_args)}\n"
    path.write_text(
        "roles:\n"
        "  triage-screen:\n    id: local\n    kind: openai_compat\n    model: stub-model\n"
        "    context_tokens: 100000\n    concurrency: 2\n"
        "    settings:\n      base_url: http://placeholder.invalid/v1\n      json_schema: true\n"
        + flags
        + "  judge:\n    id: other\n    kind: fake\n    model: m\n"
        "    context_tokens: 1000\n    concurrency: 1\n"
    )
    return path


def _requests(tmp_path: Path, n: int) -> Path:
    path = tmp_path / "req.jsonl"
    keys = [f"PMID:9100000{i}" for i in range(n)]
    path.write_text(
        "".join(
            json.dumps({"key": k, "inputs": {"gene": "TBX5", "hit": f"{k}\nA title"}}) + "\n"
            for k in keys
        )
    )
    return path


def _run(
    tmp_path: Path,
    env: dict[str, str],
    *,
    site_args: str | None = GOOD_ARGS,
    given: str | None = None,
    requests: int = 3,
) -> subprocess.CompletedProcess[str]:
    """`site_args` go in the site role's `settings.server_args` (None: none there); `given`, when
    set, is passed as `--server-args`."""
    answers = tmp_path / "answers.jsonl"
    extra = [] if given is None else ["--server-args", given]
    return subprocess.run(
        ["bash", str(SERVE), "--site", str(_site(tmp_path, site_args)), "--role", "triage-screen",
         "--model-file", str(tmp_path / "m.gguf"), *extra, "--",
         "--requests", str(_requests(tmp_path, requests)), "--answers", str(answers),
         "--root", str(RULES_ROOT), "--shadow"],
        env=env, capture_output=True, text=True, timeout=90,
    )  # fmt: skip


def _gone(pid: int) -> bool:
    """True when no live process has this pid (a zombie counts as gone)."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return True
    return state == "Z"


def test_serve_and_ask_answers_every_request_and_stops_the_server(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    kit["STUB_HEALTH_503"] = "3"  # the script waits through three loading polls
    done = _run(tmp_path, kit)
    assert done.returncode == 0, done.stdout + done.stderr
    rows = [json.loads(x) for x in (tmp_path / "answers.jsonl").read_text().splitlines()]
    assert [r["key"] for r in rows] == [f"PMID:9100000{i}" for i in range(3)]
    assert all(r["parsed"]["decision"] == "included" for r in rows)
    # Only the base URL changed, so the register's key is the original site's.
    original = load_site(_site(tmp_path)).roles["triage-screen"]
    assert {r["model_key"] for r in rows} == {model_key(original)}
    assert len((tmp_path / "requests.log").read_text().split()) == 3
    pid = int((tmp_path / "stub.pid").read_text())
    assert _gone(pid), "the server outlived the script"
    flags = (tmp_path / "stub.args").read_text()
    assert "--load-mode none" in flags and "--reasoning off" in flags
    assert "--host 127.0.0.1" in flags and "-m " + str(tmp_path / "m.gguf") in flags


def test_ask_failure_is_the_scripts_exit_code_and_the_server_still_stops(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    answers = tmp_path / "answers.jsonl"
    done = subprocess.run(
        ["bash", str(SERVE), "--site", str(_site(tmp_path)), "--role", "triage-screen",
         "--model-file", "m.gguf", "--server-args", GOOD_ARGS, "--",
         "--requests", str(tmp_path / "missing.jsonl"), "--answers", str(answers),
         "--root", str(RULES_ROOT), "--shadow"],
        env=kit, capture_output=True, text=True, timeout=90,
    )  # fmt: skip
    assert done.returncode == 2, done.stdout + done.stderr  # ask's usage exit, passed through
    assert _gone(int((tmp_path / "stub.pid").read_text()))


@pytest.mark.parametrize("mode", ["exit_at_once", "die_while_loading"])
def test_a_server_that_dies_while_loading_fails_at_once(
    tmp_path: Path, kit: dict[str, str], mode: str
) -> None:
    kit["STUB_MODE"] = mode
    kit["SERVE_WAIT_SECONDS"] = "600"  # the benchmark's client waited its whole 1,200 s here
    started = time.monotonic()
    done = _run(tmp_path, kit)
    assert time.monotonic() - started < 30
    assert done.returncode == 1
    assert "exited before it became healthy" in done.stderr
    assert "failed to load model" in done.stderr or "--no-mmap" in done.stderr  # the log's tail
    assert not (tmp_path / "answers.jsonl").exists()


def test_a_server_that_never_becomes_healthy_is_stopped_after_the_wait(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    kit["STUB_HEALTH_503"] = "100000"
    kit["SERVE_WAIT_SECONDS"] = "1"
    done = _run(tmp_path, kit)
    assert done.returncode == 1 and "not healthy after 1 s" in done.stderr
    assert _gone(int((tmp_path / "stub.pid").read_text()))


def test_a_server_that_ignores_term_is_killed_after_the_grace_period(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    kit["STUB_MODE"] = "ignore_term"
    done = _run(tmp_path, kit, requests=1)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _gone(int((tmp_path / "stub.pid").read_text()))


def test_a_zombie_counts_as_a_dead_server(tmp_path: Path) -> None:
    """``kill -0`` succeeds on an unreaped exit, which is how the benchmark's client waited
    forever; the script reads the state from /proc. The zombie is built here, from a child
    this process never waits on (the script's own bash would reap its child at once)."""
    child = subprocess.Popen(["true"])
    live = subprocess.Popen(["sleep", "30"])
    try:
        deadline = time.monotonic() + 10
        while not _gone(child.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert Path(f"/proc/{child.pid}/stat").exists(), "the child was reaped; no zombie"
        os.kill(child.pid, 0)  # kill -0 alone would say alive

        def alive(pid: int) -> int:
            return subprocess.run(
                ["bash", "-c", f'source "{SERVE}"; server_alive {pid}'], timeout=20
            ).returncode

        assert alive(child.pid) != 0  # zombie: dead
        assert alive(live.pid) == 0
        assert alive(2**22 + 12345) != 0  # no such process: dead
    finally:
        live.send_signal(signal.SIGKILL)
        live.wait()
        child.wait()


@pytest.mark.parametrize(
    "server_args",
    [
        "--reasoning off",  # no --load-mode none: the model would be page-mapped from the network
        "--load-mode mmap --reasoning off",
        "--load-mode none",  # no explicit --reasoning: the server's `auto` can turn thinking on
        "--load-mode none --reasoning auto",
        "--no-mmap --reasoning off",  # the spelling the benchmark's llama.cpp rejected
        "",
        None,  # the site states no flags at all
    ],
)
def test_the_script_refuses_server_args_without_load_mode_or_reasoning(
    tmp_path: Path, kit: dict[str, str], server_args: str | None
) -> None:
    """The flags checked are the flags that run: the site role's `settings.server_args`."""
    done = _run(tmp_path, kit, site_args=server_args)
    assert done.returncode == 2
    assert any(w in done.stderr for w in ("--load-mode none", "--reasoning", "server_args"))
    assert not (tmp_path / "stub.pid").exists(), "the server was started"
    assert not (tmp_path / "answers.jsonl").exists()


def test_the_server_runs_the_sites_flags_and_a_differing_server_args_is_refused(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """R-SWA-55: `server_args` is part of the model_key the register qualifies, so the flags
    that run must be the site's; a `--server-args` naming others exits 2 before any start."""
    differ = _run(tmp_path, kit, given="--load-mode none --reasoning on --jinja")
    assert differ.returncode == 2 and "differs" in differ.stderr
    assert not (tmp_path / "stub.pid").exists()
    same = _run(tmp_path, kit, given="  --load-mode none   --reasoning off --jinja ", requests=1)
    assert same.returncode == 0, same.stdout + same.stderr
    flags = (tmp_path / "stub.args").read_text()
    assert "--load-mode none --reasoning off --jinja" in flags
    (tmp_path / "stub.pid").unlink()
    (tmp_path / "answers.jsonl").unlink()
    site = _site(tmp_path)  # a list of words is the same flags as the string
    site.write_text(site.read_text().replace(
        f"server_args: {json.dumps(GOOD_ARGS)}", f"server_args: {json.dumps(GOOD_ARGS.split())}"
    ))  # fmt: skip
    listed = subprocess.run(
        ["bash", str(SERVE), "--site", str(site), "--role", "triage-screen",
         "--model-file", str(tmp_path / "m.gguf"), "--",
         "--requests", str(_requests(tmp_path, 1)), "--answers", str(tmp_path / "answers.jsonl"),
         "--root", str(RULES_ROOT), "--shadow"],
        env=kit, capture_output=True, text=True, timeout=90,
    )  # fmt: skip
    assert listed.returncode == 0, listed.stdout + listed.stderr


def test_the_script_writes_what_the_local_model_held_beside_the_answers(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """R-SWA-48: a local model's core-hours come only from this sidecar."""
    for name in ("SLURM_CPUS_ON_NODE", "SLURM_CPUS_PER_TASK", "SLURM_JOB_ID", "LSB_JOBID"):
        kit.pop(name, None)
    kit.update(SLURM_CPUS_PER_TASK="3", SLURM_JOB_ID="4242")
    done = _run(tmp_path, kit, requests=1)
    assert done.returncode == 0, done.stdout + done.stderr
    usage = json.loads((tmp_path / "answers.jsonl.local-usage.json").read_text())
    assert set(usage) == {"cpus", "seconds", "job_id"}
    assert (usage["cpus"], usage["job_id"]) == (3, "4242")
    assert isinstance(usage["seconds"], float) and 0 < usage["seconds"] < 90
    kit.pop("SLURM_CPUS_PER_TASK")
    kit.pop("SLURM_JOB_ID")
    (tmp_path / "stub.pid").unlink()
    again = _run(tmp_path, kit, requests=1)
    assert again.returncode == 0, again.stdout + again.stderr
    usage = json.loads((tmp_path / "answers.jsonl.local-usage.json").read_text())
    assert (usage["cpus"], usage["job_id"]) == (os.cpu_count(), None)


def test_usage_errors_exit_2_before_starting_anything(tmp_path: Path, kit: dict[str, str]) -> None:
    done = subprocess.run(
        ["bash", str(SERVE), "--site", str(_site(tmp_path)), "--role", "judge"],
        env=kit, capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert done.returncode == 2 and "--model-file" in done.stderr
    assert not (tmp_path / "stub.pid").exists()


def test_only_the_base_url_changes_in_the_generated_site(tmp_path: Path) -> None:
    text = local_site_text(_site(tmp_path), "triage-screen", "http://127.0.0.1:9/v1")
    data = YAML(typ="safe").load(text)
    assert set(data["roles"]) == {"triage-screen"}
    entry = data["roles"]["triage-screen"]
    assert entry["settings"] == {
        "base_url": "http://127.0.0.1:9/v1", "json_schema": True, "server_args": GOOD_ARGS
    }  # fmt: skip
    out = tmp_path / "gen.yaml"
    out.write_text(text)
    old = load_site(_site(tmp_path)).roles["triage-screen"]
    new = load_site(out).roles["triage-screen"]
    assert model_key(new) == model_key(old) and new.concurrency == old.concurrency


def test_job_script_prints_the_path_of_each_packaged_script_and_refuses_others() -> None:
    for name in JOB_SCRIPTS:
        done = runner.invoke(app, ["job-script", name])
        assert done.exit_code == 0 and Path(done.output.strip()) == JOBS / name
        assert Path(done.output.strip()).is_absolute()
        # A unit file is not run, and systemd warns about an executable one ("Configuration file
        # %s is marked executable", a string in systemd 249's libsystemd-shared).
        assert os.access(JOBS / name, os.X_OK) is (not name.endswith(".service"))
    bad = runner.invoke(app, ["job-script", "nope.sh"])
    assert bad.exit_code == 2
    assert all(name in bad.output for name in JOB_SCRIPTS)
    assert set(JOB_SCRIPTS) == {p.name for p in JOBS.iterdir()}


@pytest.mark.parametrize("name", [n for n in JOB_SCRIPTS if n.endswith((".sh", ".sbatch"))])
def test_every_job_script_parses(name: str) -> None:
    """bash's own parse; the Python scripts are held to Python 3.9 in ``test_model_tunnel.py``,
    and the unit is read in ``test_serve_model.py``."""
    done = subprocess.run(["bash", "-n", str(JOBS / name)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_the_scripts_commit_no_site_detail() -> None:
    docs = HERE.parent / "docs" / "model-service.md"
    for path in [*(JOBS / name for name in JOB_SCRIPTS), docs]:
        text = path.read_text()
        assert not re.search(r"#SBATCH\s+--(partition|account|qos|mail|nodelist)", text), path
        assert (
            not re.search(r"\$WORK\b", text) and "/home/" not in text and "/scratch" not in text
        ), path


def test_the_build_job_needs_its_inputs_and_pins_the_web_ui_version(tmp_path: Path) -> None:
    text = (JOBS / "llama-build.sbatch").read_text()
    assert "HF_UI_VERSION" in text and "GGML_BACKEND_DL=ON" in text
    done = subprocess.run(
        ["bash", str(JOBS / "llama-build.sbatch")],
        env={"PATH": os.environ["PATH"]}, capture_output=True, text=True, cwd=tmp_path, timeout=30,
    )  # fmt: skip
    assert done.returncode != 0 and "LLAMA_SRC" in done.stderr


BUILD_COMMIT = "78ffbaa18533c2ed51eab2ef5ae0702330efc3e9"


def _build(
    tmp_path: Path, git: dict[str, str], **env: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run llama-build.sbatch on a source tree whose ``.git`` holds ``git``, on a PATH with a stub
    cmake and no git, as on a compute node. Returns the run and each cmake call's arguments."""
    src, tools, log = tmp_path / "llama.cpp", tmp_path / "tools", tmp_path / "cmake.log"
    tools.mkdir()
    src.mkdir()
    for name, text in git.items():
        file = src / ".git" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    for tool in ("bash", "sh", "cat", "cut", "dirname", "grep", "hostname", "ls", "mkdir", "tail"):
        found = shutil.which(tool)
        assert found, tool
        (tools / tool).symlink_to(found)
    _sh(tools / "lscpu", "echo Model name: stub\n")
    _sh(
        tools / "cmake",
        f'echo "$*" >> "{log}"\nmkdir -p build/bin\n'
        "printf '#!/bin/sh\\n' > build/bin/llama-server\n",
    )
    # the stub server has to be executable, and the PATH above has no chmod
    (tools / "chmod").symlink_to(shutil.which("chmod") or "/bin/chmod")
    with (tools / "cmake").open("a") as out:
        out.write("chmod +x build/bin/llama-server\n")
    done = subprocess.run(
        ["bash", str(JOBS / "llama-build.sbatch")],
        env={"PATH": str(tools), "LLAMA_SRC": str(src), **env},
        capture_output=True, text=True, cwd=tmp_path, timeout=30,
    )  # fmt: skip
    return done, log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize(
    "git",
    [
        pytest.param({"HEAD": f"{BUILD_COMMIT}\n"}, id="a clone of the release tag"),
        pytest.param(
            {"HEAD": "ref: refs/heads/pin\n", "refs/heads/pin": f"{BUILD_COMMIT}\n"},
            id="a branch checked out",
        ),
    ],
)
def test_the_build_job_records_the_commit_without_git(tmp_path: Path, git: dict[str, str]) -> None:
    """cmake asks git for the commit and writes "unknown" where there is none, and ``ask`` refuses
    a server whose ``build_info`` holds no commit: a cluster's own build was refused that way."""
    done, calls = _build(tmp_path, git)
    assert done.returncode == 0, done.stderr
    assert f"-DLLAMA_BUILD_COMMIT={BUILD_COMMIT[:7]}" in calls[0].split()


@pytest.mark.parametrize(
    ("git", "commit"),
    [
        pytest.param({}, BUILD_COMMIT, id="no .git"),
        pytest.param({"HEAD": f"{BUILD_COMMIT}\n"}, "0" * 40, id="the checkout's own wins"),
    ],
)
def test_the_build_job_takes_llama_commit_only_for_a_tree_without_git(
    tmp_path: Path, git: dict[str, str], commit: str
) -> None:
    done, calls = _build(tmp_path, git, LLAMA_COMMIT=commit)
    assert done.returncode == 0, done.stderr
    assert f"-DLLAMA_BUILD_COMMIT={BUILD_COMMIT[:7]}" in calls[0].split()


@pytest.mark.parametrize(
    ("git", "env"),
    [
        pytest.param({}, {}, id="no .git"),
        pytest.param({"HEAD": "ref: refs/heads/gone\n"}, {}, id="a branch with no ref file"),
        pytest.param({}, {"LLAMA_COMMIT": "b12246"}, id="no .git and a tag as LLAMA_COMMIT"),
    ],
)
def test_the_build_job_refuses_a_tree_whose_commit_it_cannot_read(
    tmp_path: Path, git: dict[str, str], env: dict[str, str]
) -> None:
    done, calls = _build(tmp_path, git, **env)
    assert done.returncode == 2 and "LLAMA_COMMIT" in done.stderr and calls == []


def test_the_cluster_job_runs_the_serve_script_with_its_environment(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    kit.update(
        ASK_SITE=str(_site(tmp_path)), ASK_ROLE="triage-screen", MODEL_FILE="m.gguf",
        SERVER_ARGS=GOOD_ARGS,
    )  # fmt: skip
    done = subprocess.run(
        ["bash", str(JOBS / "cluster-ask.sbatch"),
         "--requests", str(_requests(tmp_path, 2)), "--answers", str(tmp_path / "answers.jsonl"),
         "--root", str(RULES_ROOT), "--shadow"],
        env=kit, capture_output=True, text=True, timeout=90,
    )  # fmt: skip
    assert done.returncode == 0, done.stdout + done.stderr
    assert len((tmp_path / "answers.jsonl").read_text().splitlines()) == 2
    assert _gone(int((tmp_path / "stub.pid").read_text()))
    kit.pop("ASK_SITE")
    missing = subprocess.run(
        ["bash", str(JOBS / "cluster-ask.sbatch")], env=kit, capture_output=True, text=True,
        timeout=30,
    )  # fmt: skip
    assert missing.returncode != 0 and "ASK_SITE" in missing.stderr


def test_a_proxy_in_the_environment_does_not_intercept_loopback(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    kit["http_proxy"] = kit["HTTP_PROXY"] = "http://127.0.0.1:9"  # a closed port
    kit["https_proxy"] = kit["HTTPS_PROXY"] = "http://127.0.0.1:9"
    kit.pop("NO_PROXY", None)
    kit.pop("no_proxy", None)
    done = _run(tmp_path, kit)
    assert done.returncode == 0, done.stdout + done.stderr
    rows = [json.loads(x) for x in (tmp_path / "answers.jsonl").read_text().splitlines()]
    assert len(rows) == 3 and all("parsed" in r for r in rows)


def _pids_mentioning(text: str) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            try:
                cmd = (entry / "cmdline").read_bytes().decode(errors="replace")
            except OSError:
                continue
            if text in cmd and not _gone(int(entry.name)):
                found.append(int(entry.name))
    return found


def test_term_to_the_script_mid_run_leaves_neither_server_nor_ask(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    kit["STUB_DELAY"] = "60"  # every request is in flight when the signal arrives
    answers = tmp_path / "answers.jsonl"
    proc = subprocess.Popen(
        ["bash", str(SERVE), "--site", str(_site(tmp_path)), "--role", "triage-screen",
         "--model-file", "m.gguf", "--server-args", GOOD_ARGS, "--",
         "--requests", str(_requests(tmp_path, 2)), "--answers", str(answers),
         "--root", str(RULES_ROOT), "--shadow"],
        env=kit, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        log = tmp_path / "requests.log"
        deadline = time.monotonic() + 30
        while not (log.exists() and log.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert log.exists(), "ask never reached the server"
        assert _pids_mentioning(str(answers)), "ask is not running"
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 143
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert _gone(int((tmp_path / "stub.pid").read_text())), "the server outlived the script"
    assert _pids_mentioning(str(answers)) == [], "ask outlived the script"


def test_an_empty_ask_argument_list_is_not_an_unbound_variable(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    done = subprocess.run(
        ["bash", str(SERVE), "--site", str(_site(tmp_path)), "--role", "triage-screen",
         "--model-file", "m.gguf", "--server-args", GOOD_ARGS],
        env=kit, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert "unbound variable" not in done.stderr
    assert done.returncode == 2  # ask's own usage error: it got no arguments


# ---- the image's atlas wrapper ------------------------------------------------------------------


def test_the_image_atlas_wrapper_writes_no_bytecode_into_the_mounted_checkout(
    tmp_path: Path,
) -> None:
    """M10: the wrapper runs the mounted atlas `src`; Python must not leave `__pycache__` in
    it. The wrapper is run with this interpreter in place of the image's atlas venv."""
    wrapper = (HERE.parent / "docker" / "chd-atlas").read_text()
    assert wrapper.count("/opt/atlas-venv/bin/python") == 1
    local = tmp_path / "chd-atlas"
    local.write_text(wrapper.replace("/opt/atlas-venv/bin/python", sys.executable))
    src = tmp_path / "src" / "chd_atlas"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("")
    (src / "helper.py").write_text("FLAG = 1\n")
    (src / "cli.py").write_text(
        "import sys\n\ndef app():\n    from chd_atlas import helper\n"
        "    print(sys.dont_write_bytecode, helper.FLAG)\n"
    )
    env = {"PATH": os.environ["PATH"], "CHD_ATLAS_SRC": str(src.parent)}
    done = subprocess.run(["sh", str(local)], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["True", "1"]
    assert not list(src.parent.rglob("__pycache__"))
    dockerfile = (HERE.parent / "Dockerfile").read_text()
    assert re.search(r"^\s*PYTHONDONTWRITEBYTECODE=1\b", dockerfile, re.M)


# ---- the interpreter the script runs its helpers with -------------------------------------------


def _pip_launcher(folder: Path, interpreter: str) -> Path:
    """A `chd-curator` written the way pip writes one for a long interpreter path: the shebang is
    `#!/bin/sh` and the real interpreter is on the `'''exec'` line, so no `#!...python` line
    names it. Run by sh it execs the interpreter on itself, which then runs the CLI."""
    folder.mkdir()
    path = folder / "chd-curator"
    path.write_text(
        "#!/bin/sh\n"
        f"'''exec' {interpreter} \"$0\" \"$@\"\n"
        "' '''\n"
        "from chd_curator.cli import app\n"
        "app()\n"
    )
    path.chmod(0o755)
    return path


def _asked_with(
    tmp_path: Path, kit: dict[str, str], launcher: Path
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in kit.items() if k != "CHD_CURATOR_PYTHON"}
    env["CHD_CURATOR"] = str(launcher)
    return _run(tmp_path, env)


def test_the_helper_interpreter_is_the_one_beside_chd_curator_when_there_is_one(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """F6: pip's long-path launcher has `#!/bin/sh` for a shebang, so the shebang parse found no
    interpreter and fell back to `python3`, which need not have chd_curator in it. The `python`
    beside the launcher is the one that does."""
    folder = tmp_path / "bin-with-python"
    launcher = _pip_launcher(folder, sys.executable)
    marker = tmp_path / "python-used"
    python = folder / "python"
    python.write_text(f'#!/bin/sh\necho used >> "{marker}"\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)

    done = _asked_with(tmp_path, kit, launcher)

    assert done.returncode == 0, done.stderr
    assert marker.is_file()  # the helpers ran under the python beside the launcher


def test_without_a_python_beside_chd_curator_the_shebang_names_the_interpreter(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """The fallback the script had before: no `python` in the launcher's folder, so its shebang
    is read."""
    folder = tmp_path / "bin-without-python"
    folder.mkdir()
    launcher = folder / "chd-curator"
    launcher.write_text(f"#!{sys.executable}\nfrom chd_curator.cli import app\napp()\n")
    launcher.chmod(0o755)
    assert not (folder / "python").exists()

    done = _asked_with(tmp_path, kit, launcher)

    assert done.returncode == 0, done.stderr


# No python3 of ours is on it, so a python3 fallback cannot pass by accident.
_SYSTEM_PATH = "/usr/bin:/bin"


def _marker_python(path: Path, marker: Path) -> Path:
    """A `python` that records its use and then runs the test's own interpreter."""
    path.write_text(f'#!/bin/sh\necho used >> "{marker}"\nexec "{sys.executable}" "$@"\n')
    path.chmod(0o755)
    return path


def _foreign_python(path: Path) -> Path:
    """A `python` that is not ours: it fails, so any run under it is visible."""
    path.write_text("#!/bin/sh\necho foreign python >&2\nexit 97\n")
    path.chmod(0o755)
    return path


def _asked_on_system_path(
    tmp_path: Path, kit: dict[str, str], launcher: Path
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in kit.items() if k != "CHD_CURATOR_PYTHON"}
    env["CHD_CURATOR"] = str(launcher)
    env["PATH"] = _SYSTEM_PATH
    return _run(tmp_path, env)


def test_a_symlinked_launcher_runs_the_helpers_under_the_python_beside_its_target(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """I1, the `uv tool` layout: `chd-curator` on PATH is a symlink into the tool's own venv, and
    the folder holding the symlink has a `python` of its own that is not the venv's."""
    real = tmp_path / "venv-bin"
    target = _pip_launcher(real, sys.executable)
    marker = tmp_path / "python-used"
    _marker_python(real / "python", marker)
    link = tmp_path / "local-bin"
    link.mkdir()
    (link / "chd-curator").symlink_to(target)
    _foreign_python(link / "python")

    done = _asked_on_system_path(tmp_path, kit, link / "chd-curator")

    assert done.returncode == 0, done.stderr
    assert marker.is_file()


def test_a_shebang_that_names_a_python_wins_over_a_python_beside_the_launcher(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """I1, the pip `--user` layout: the shebang names the interpreter that has chd_curator, and
    the folder also holds a `python` that does not."""
    folder = tmp_path / "user-bin"
    folder.mkdir()
    launcher = folder / "chd-curator"
    launcher.write_text(f"#!{sys.executable}\nfrom chd_curator.cli import app\napp()\n")
    launcher.chmod(0o755)
    _foreign_python(folder / "python")

    done = _asked_on_system_path(tmp_path, kit, launcher)

    assert done.returncode == 0, done.stderr


def test_a_shebang_interpreter_that_is_gone_falls_through_to_the_python_beside(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """A moved venv: the shebang names a python that is not there, so the one beside is used.
    The launcher itself cannot run then, so `ask` fails; what is checked is that the helpers ran
    under the python beside and the run got as far as the server."""
    folder = tmp_path / "moved-bin"
    folder.mkdir()
    launcher = folder / "chd-curator"
    launcher.write_text("#!/nonexistent/venv/bin/python\nprint('unreachable')\n")
    launcher.chmod(0o755)
    marker = tmp_path / "python-used"
    _marker_python(folder / "python", marker)

    done = _asked_on_system_path(tmp_path, kit, launcher)

    assert marker.is_file()
    assert "cannot import chd_curator" not in done.stderr
    assert "server healthy" in done.stderr


def test_no_python_anywhere_falls_back_to_python3(tmp_path: Path, kit: dict[str, str]) -> None:
    folder = tmp_path / "bare-bin"
    folder.mkdir()
    launcher = folder / "chd-curator"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m chd_curator "$@"\n')
    launcher.chmod(0o755)
    shim = tmp_path / "shim"
    shim.mkdir()
    marker = tmp_path / "python3-used"
    _marker_python(shim / "python3", marker)
    env = {k: v for k, v in kit.items() if k != "CHD_CURATOR_PYTHON"}
    env["CHD_CURATOR"] = str(launcher)
    env["PATH"] = f"{shim}:{_SYSTEM_PATH}"

    done = _run(tmp_path, env)

    assert done.returncode == 0, done.stderr
    assert marker.is_file()


def test_an_interpreter_that_cannot_import_chd_curator_is_named_not_blamed_on_the_site(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """M2: the old message said the site needs settings.server_args, whatever had gone wrong."""
    folder = tmp_path / "bare-bin"
    folder.mkdir()
    launcher = folder / "chd-curator"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    env = {k: v for k, v in kit.items() if k != "CHD_CURATOR_PYTHON"}
    env["CHD_CURATOR"] = str(launcher)
    env["PATH"] = _SYSTEM_PATH

    done = _run(tmp_path, env)

    assert done.returncode == 2
    assert "python3" in done.stderr and "cannot import chd_curator" in done.stderr
    assert "settings.server_args" not in done.stderr


def test_an_env_shebang_resolves_to_the_python_it_names_not_to_env(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """R-MS-5: `#!/usr/bin/env python3` cut at its first space gave `/usr/bin/env`, which is
    executable, won, and failed the import check naming `env`. The python `env` would find on
    PATH is the interpreter. When `env` names something that is not a python, the shebang names
    no interpreter and the `python` beside the resolved launcher is used."""
    shim = tmp_path / "shim"
    shim.mkdir()
    marker = tmp_path / "python3-used"
    _marker_python(shim / "python3", marker)
    folder = tmp_path / "env-bin"
    folder.mkdir()
    launcher = folder / "chd-curator"
    launcher.write_text("#!/usr/bin/env python3\nfrom chd_curator.cli import app\napp()\n")
    launcher.chmod(0o755)
    env = {k: v for k, v in kit.items() if k != "CHD_CURATOR_PYTHON"}
    env["CHD_CURATOR"] = str(launcher)
    env["PATH"] = f"{shim}:{_SYSTEM_PATH}"

    done = _run(tmp_path, env)

    assert "/usr/bin/env" not in done.stderr
    assert done.returncode == 0, done.stderr
    assert marker.is_file()  # the helpers ran under the python3 that env resolves

    beside = tmp_path / "beside-marker"
    folder2 = tmp_path / "env-sh-bin"
    folder2.mkdir()
    sh_launcher = folder2 / "chd-curator"
    sh_launcher.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" -m chd_curator "$@"\n')
    sh_launcher.chmod(0o755)
    _marker_python(folder2 / "python", beside)

    done = _asked_on_system_path(tmp_path, kit, sh_launcher)

    assert "/usr/bin/env" not in done.stderr
    assert done.returncode == 0, done.stderr
    assert beside.is_file()  # env named sh, not a python: the python beside the launcher


def test_a_shebang_interpreter_is_taken_only_when_it_is_named_python(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """R-MS-5 says an interpreter is taken only when it is an executable named python*. The plain
    branch tested the whole line for "python", so `#!<dir>/python3.12/bin/sh` (a shell under a
    folder named python3.12) won; the env branch tested the basename for "python" anywhere, so
    `ipython` won. Each must fall through to the python beside the resolved launcher."""
    notpython = tmp_path / "python3.12" / "bin"
    notpython.mkdir(parents=True)
    _foreign_python(notpython / "sh")
    plain_folder = tmp_path / "plain-bin"
    plain_folder.mkdir()
    plain = plain_folder / "chd-curator"
    plain.write_text(f"#!{notpython / 'sh'}\nprint('unreachable')\n")
    plain.chmod(0o755)
    # the launcher itself cannot run (its shebang is the fake), so only the helpers are checked
    plain_marker = tmp_path / "plain-beside"
    _marker_python(plain_folder / "python", plain_marker)

    done = _asked_on_system_path(tmp_path, kit, plain)

    assert "cannot import chd_curator" not in done.stderr
    assert plain_marker.is_file()  # the python beside the launcher, not the shell

    shim = tmp_path / "shim"
    shim.mkdir()
    _foreign_python(shim / "ipython")
    env_folder = tmp_path / "env-bin"
    env_folder.mkdir()
    via_env = env_folder / "chd-curator"
    via_env.write_text("#!/usr/bin/env ipython\nprint('unreachable')\n")
    via_env.chmod(0o755)
    env_marker = tmp_path / "env-beside"
    _marker_python(env_folder / "python", env_marker)
    env = {k: v for k, v in kit.items() if k != "CHD_CURATOR_PYTHON"}
    env["CHD_CURATOR"] = str(via_env)
    env["PATH"] = f"{shim}:{_SYSTEM_PATH}"

    done = _run(tmp_path, env)

    assert "cannot import chd_curator" not in done.stderr
    assert env_marker.is_file()  # the python beside the launcher, not ipython


def test_one_role_site_is_the_resolved_backend(tmp_path: Path) -> None:
    site = tmp_path / "use.yaml"
    site.write_text("roles:\n  triage-screen:\n    use: deepseek-v4-flash-cpu-think\n")
    text = local_site_text(site, "triage-screen", "http://127.0.0.1:9/v1")
    assert "use" not in YAML(typ="safe").load(text)["roles"]["triage-screen"]
    out = tmp_path / "gen.yaml"
    out.write_text(text)
    spec = load_site(out).roles["triage-screen"]
    assert model_key(spec) == "openai_compat:DeepSeek-V4-Flash-0731-MXFP4@cdb887cf78a0"
    assert spec.settings["base_url"] == "http://127.0.0.1:9/v1"
    assert (spec.context_tokens, spec.concurrency) == (8192, 4)


def test_cores_prints_the_entrys_cores(tmp_path: Path) -> None:
    from chd_curator.jobs import main

    site = tmp_path / "use.yaml"
    site.write_text("roles:\n  triage-screen:\n    use: deepseek-v4-flash-cpu-think\n")
    done = subprocess.run(
        [sys.executable, "-m", "chd_curator.jobs", "cores", str(site), "triage-screen"],
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert done.returncode == 0 and done.stdout == "64\n"
    assert main(["cores", str(_site(tmp_path)), "triage-screen"]) == 2  # no settings.cores


_MODEL_FILE = "DeepSeek-V4-Flash-0731-MXFP4-00001-of-00002.gguf"


def _identified_site(tmp_path: Path) -> Path:
    """`_site` whose role carries run 3's identity settings, so the preflight runs on it."""
    site = _site(tmp_path)
    site.write_text(site.read_text().replace(
        "      json_schema: true\n",
        "      json_schema: true\n      slots: 4\n      context_per_slot: 8192\n"
        "      engine:\n        name: llama.cpp\n"
        "        commit: 78ffbaa18533c2ed51eab2ef5ae0702330efc3e9\n"
        "      weights:\n        files:\n          - name: \"\u2026-MXFP4-00001-of-00002.gguf\"\n",
        1,
    ))  # fmt: skip
    return site


def _serve_identified(
    tmp_path: Path, env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], Path]:
    site = _identified_site(tmp_path)
    done = subprocess.run(
        ["bash", str(SERVE), "--site", str(site), "--role", "triage-screen",
         "--model-file", str(tmp_path / _MODEL_FILE), "--",
         "--requests", str(_requests(tmp_path, 1)), "--answers", str(tmp_path / "answers.jsonl"),
         "--root", str(RULES_ROOT), "--shadow"],
        env=env, capture_output=True, text=True, timeout=90,
    )  # fmt: skip
    return done, site


def test_the_server_is_started_with_the_roles_model_key_as_alias(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    """The cluster route's server answers the identity check only if it is named by the key of
    the role it serves (not another role's, whose settings differ)."""
    done = _run(tmp_path, kit, requests=1)
    assert done.returncode == 0, done.stdout + done.stderr
    words = (tmp_path / "stub.args").read_text().split()
    key = model_key(load_site(_site(tmp_path)).roles["triage-screen"])
    assert words[words.index("--alias") + 1] == key
    assert key != model_key(load_site(_site(tmp_path)).roles["judge"])


def test_a_server_whose_slots_differ_from_the_entry_is_refused_before_any_request(
    tmp_path: Path, kit: dict[str, str]
) -> None:
    done, _ = _serve_identified(tmp_path, {**kit, "SERVE_SLOTS": "2"})
    assert done.returncode == 2, done.stdout + done.stderr
    assert "total_slots is 2, not 4" in done.stdout + done.stderr
    log = tmp_path / "requests.log"
    assert not log.exists() or log.read_text() == ""


def test_a_server_matching_the_entry_answers(tmp_path: Path, kit: dict[str, str]) -> None:
    done, _ = _serve_identified(tmp_path, kit)
    assert done.returncode == 0, done.stdout + done.stderr
    assert len((tmp_path / "requests.log").read_text().splitlines()) == 1


def test_model_key_prints_the_roles_key_and_refuses_an_unknown_role(tmp_path: Path) -> None:
    from chd_curator.jobs import main

    site = _site(tmp_path)
    done = subprocess.run(
        [sys.executable, "-m", "chd_curator.jobs", "model-key", str(site), "judge"],
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert done.returncode == 0
    assert done.stdout == model_key(load_site(site).roles["judge"]) + "\n"
    assert main(["model-key", str(site), "nope"]) == 2

"""``chd-curator check-setup`` reads a whole setup and says what to fix; it never submits a job."""

from __future__ import annotations

import importlib.metadata
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chd_curator import setup_check
from chd_curator.cli import app
from chd_curator.register import RegisterError, load_register
from chd_curator.setup_check import parse_time_limit

runner = CliRunner()
FAKES = Path(__file__).parent / "fakes"
NAMES = [
    "site",
    "roles",
    "claude",
    "atlas",
    "results",
    "ssh",
    "cluster-paths",
    "cluster-curator",
    "llama-server",
    "model-files",
    "partition",
]
ROLES = {
    "triage-screen": "qwen3-30b-a3b-q4km",
    "triage-check": "claude-haiku-5-5",
    "extract": "claude-sonnet-5-5",
    "blind-read": "claude-opus-5-5",
    "judge": "claude-opus-5-5",
}
VERSION = importlib.metadata.version("chd-curator")
QWEN = next(e for e in load_register() if e.name == "qwen3-30b-a3b-q4km")
QWEN_FILE = str(QWEN.backend["settings"]["weights"]["file"])
QWEN_BYTES = int(QWEN.backend["settings"]["weights"]["bytes"])


def _site_text(
    root: Path, *, model_file: str = f"$WORK/models/{QWEN_FILE}", cluster: bool = True
) -> str:
    lines = [
        "reviewer: E.A.M",
        f"atlas: {root / 'atlas'}",
        f"results: {root / 'results'}",
        "roles:",
    ]
    for role, name in ROLES.items():
        lines += [f"  {role}:", f"    use: {name}"]
    if cluster:
        lines += [
            "cluster:",
            "  host: login.example.invalid",
            "  folder: $WORK/curator",
            "  partition: cpu",
            "  memory: 200G",
            "  max_hours: 3",
            "  llama_server: $WORK/llama/llama-server",
            f"  model_file: {model_file}",
        ]
    return "\n".join(lines) + "\n"


def _git(path: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=path,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A complete fake setup under tmp_path; returns the site file's path."""
    atlas = tmp_path / "atlas"
    (atlas / ".venv" / "bin").mkdir(parents=True)
    (atlas / "src").mkdir()
    cli = atlas / ".venv" / "bin" / "chd-atlas"
    cli.write_text("#!/bin/sh\nexit 0\n")
    cli.chmod(0o755)
    _git(tmp_path, "init", "-q", "atlas")
    _git(atlas, "commit", "-q", "--allow-empty", "-m", "x")
    _git(atlas, "update-ref", "refs/remotes/origin/dev", "HEAD")
    (tmp_path / "results").mkdir()
    work = tmp_path / "work"
    (work / "models").mkdir(parents=True)
    (work / "llama").mkdir()
    server = work / "llama" / "llama-server"
    server.write_text("#!/bin/sh\n")
    server.chmod(0o755)
    with (work / "models" / QWEN_FILE).open("wb") as f:
        f.truncate(QWEN_BYTES)
    venv = work / "curator" / f"curator-v{VERSION}"
    (venv / "bin").mkdir(parents=True)
    for name, body in (
        ("python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'),
        ("chd-curator", "#!/bin/sh\nexit 0\n"),
    ):
        (venv / "bin" / name).write_text(body)
        (venv / "bin" / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SSH_WORK", str(work))
    monkeypatch.setenv("FAKE_SSH_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FAKE_SINFO_LIMIT", "4:00:00")
    monkeypatch.setenv("FAKE_SINFO_PARTITION", "cpu")
    monkeypatch.setenv("FAKE_SINFO_LOG", str(tmp_path / "sinfo.log"))
    monkeypatch.setenv("FAKE_SBATCH_LOG", str(tmp_path / "sbatch.log"))
    monkeypatch.setenv("FAKE_UV_LOG", str(tmp_path / "uv.log"))
    monkeypatch.setenv("FAKE_UV_PYTHON", sys.executable)
    monkeypatch.setenv("CLAUDE_STUB_PYTHON", sys.executable)
    monkeypatch.setenv("STUB_LOG", str(tmp_path / "claude.log"))
    monkeypatch.setenv("CHD_CURATOR_SITE", "")
    monkeypatch.setattr(setup_check, "running_curator", lambda: (VERSION, None))
    site = tmp_path / "site.yaml"
    site.write_text(_site_text(tmp_path))
    return site


def _lines(output: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in output.splitlines():
        if line.startswith(("ok   ", "FAIL ")):
            name, _, detail = line[5:].partition(": ")
            out[name] = line[:4].strip() + " " + detail
    return out


def _check(site: Path, *extra: str, **kw: str) -> tuple[int, str]:
    result = runner.invoke(app, ["check-setup", "--site", str(site), *extra], **kw)
    return result.exit_code, result.output


def test_a_complete_fake_site_is_all_ok(env: Path) -> None:
    code, out = _check(env)
    assert code == 0, out
    lines = [ln for ln in out.splitlines() if ln.startswith(("ok   ", "FAIL "))]
    assert [ln[5:].split(":")[0] for ln in lines] == NAMES
    assert all(ln.startswith("ok   ") for ln in lines), out


def test_roles_line_prints_each_model_key(env: Path) -> None:
    _, out = _check(env)
    roles = _lines(out)["roles"]
    keys = {e.name: e.model_key for e in load_register()}
    for name in ROLES.values():
        assert keys[name] in roles
    assert "triage-screen" in roles and "(runs in shadow)" in roles


def test_an_unqualified_role_other_than_the_screen_fails(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = setup_check.allowed
    monkeypatch.setattr(
        setup_check,
        "allowed",
        lambda role, b, reg: None if role == "extract" else real(role, b, reg),
    )
    code, out = _check(env)
    assert code == 2
    assert out.splitlines()[
        [ln[5:].split(":")[0] for ln in out.splitlines()].index("roles")
    ].startswith("FAIL")
    assert "extract" in out and "     fix: " in out


@pytest.mark.parametrize(
    ("limit", "ok"),
    [
        ("2:00:00", False),
        ("7-00:00:00", True),
        ("infinite", True),
        ("3:00:00", True),
        ("30:00", False),
    ],
)
def test_partition_limit_below_max_hours_fails(
    env: Path, monkeypatch: pytest.MonkeyPatch, limit: str, ok: bool
) -> None:
    monkeypatch.setenv("FAKE_SINFO_LIMIT", limit)
    code, out = _check(env)
    line = out.split("partition:")[0].splitlines()[-1]
    assert line.startswith("ok   " if ok else "FAIL ")
    assert code == (0 if ok else 2), out
    if not ok:
        assert "max_hours" in out.split("partition:")[1]


def test_an_unknown_partition_fails(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_SINFO_LIMIT", "")
    code, out = _check(env)
    assert code == 2 and _lines(out)["partition"].startswith("FAIL")


def test_time_limits_parse() -> None:
    assert parse_time_limit("7-00:00:00") == 168.0
    assert parse_time_limit("1-12:00:00") == 36.0
    assert parse_time_limit("4:00:00") == 4.0
    assert parse_time_limit("30:00") == 0.5
    assert parse_time_limit("infinite") == float("inf")
    assert parse_time_limit("") is None
    assert parse_time_limit("UNLIMITED") == float("inf")


def test_cluster_curator_mismatch_prints_the_install_command(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = "0123456789abcdef0123456789abcdef01234567"
    monkeypatch.setattr(setup_check, "running_curator", lambda: (VERSION, commit))
    code, out = _check(env)
    assert code == 2
    line = _lines(out)["cluster-curator"]
    assert line.startswith("FAIL")
    fix = out.split("cluster-curator:")[1].split("     fix: ")[1].splitlines()[0]
    assert fix.startswith("on login.example.invalid: uv venv --clear ")
    assert f"@{commit}" in fix and "curator-0123456789ab" in fix


def test_with_no_commit_the_versions_are_compared_and_it_says_so(env: Path) -> None:
    _, out = _check(env)
    assert "version only" in _lines(out)["cluster-curator"]


def test_a_wrong_remote_version_fails(env: Path, tmp_path: Path) -> None:
    py = tmp_path / "work" / "curator" / f"curator-v{VERSION}" / "bin" / "python"
    py.write_text("#!/bin/sh\necho 0.0.0 \n")
    code, out = _check(env)
    assert code == 2 and _lines(out)["cluster-curator"].startswith("FAIL")


def test_model_files_matched_by_suffix_and_size(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = next(e for e in load_register() if e.name == "deepseek-v4-flash-cpu")
    files = entry.backend["settings"]["weights"]["files"]
    models = tmp_path / "work" / "models"
    for f in files:
        with (models / f"DeepSeek{f['name'][1:]}").open("wb") as h:
            h.truncate(f["bytes"])
    first = f"DeepSeek{files[0]['name'][1:]}"
    env.write_text(
        _site_text(tmp_path, model_file=f"$WORK/models/{first}").replace(
            "use: qwen3-30b-a3b-q4km", "use: deepseek-v4-flash-cpu"
        )
    )
    code, out = _check(env)
    assert code == 0, out
    second = models / f"DeepSeek{files[1]['name'][1:]}"
    with second.open("wb") as h:
        h.truncate(files[1]["bytes"] - 1)
    code, out = _check(env)
    assert code == 2
    detail = out.split("model-files:")[1]
    assert second.name in detail
    assert str(files[1]["bytes"]) in detail and str(files[1]["bytes"] - 1) in detail


def test_a_model_file_no_entry_describes_is_only_checked_for_existence(
    env: Path, tmp_path: Path
) -> None:
    (tmp_path / "work" / "models" / "other.gguf").write_text("x")
    text = _site_text(tmp_path, model_file="$WORK/models/other.gguf")
    own = "    id: x\n    kind: fake\n    model: m\n    context_tokens: 1000\n    concurrency: 1"
    env.write_text(text.replace("    use: qwen3-30b-a3b-q4km", own))
    code, out = _check(env)
    assert "unchecked" in _lines(out)["model-files"], out
    (tmp_path / "work" / "models" / "other.gguf").unlink()
    code, out = _check(env)
    assert code == 2 and _lines(out)["model-files"].startswith("FAIL")


def test_unset_WORK_is_a_finding_not_a_crash(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_SSH_WORK", "")
    code, out = _check(env)
    assert code == 2
    lines = _lines(out)
    assert lines["cluster-paths"].startswith("FAIL")
    for name in ("cluster-curator", "llama-server", "model-files"):
        assert "skipped: cluster paths unresolved" in lines[name]
    assert lines["partition"].startswith("ok")


def test_no_cluster_section_skips_the_cluster_checks(env: Path, tmp_path: Path) -> None:
    env.write_text(_site_text(tmp_path, cluster=False))
    code, out = _check(env)
    assert code == 0, out
    assert list(_lines(out)) == NAMES[:5]


def test_a_missing_reviewer_atlas_or_results_each_fail_with_a_fix(
    env: Path, tmp_path: Path
) -> None:
    text = env.read_text()
    for key, line in (("reviewer", "site"), ("atlas", "atlas"), ("results", "results")):
        env.write_text(
            "\n".join(ln for ln in text.splitlines() if not ln.startswith(f"{key}:")) + "\n"
        )
        code, out = _check(env)
        assert code == 2
        assert _lines(out)[line].startswith("FAIL")
        assert f"fix: add {key} to the site file" in out


@pytest.mark.parametrize("inside", ["atlas/out", "atlas"])
def test_results_inside_the_atlas_fails_and_is_never_created(
    env: Path, tmp_path: Path, inside: str
) -> None:
    env.write_text(
        env.read_text().replace(f"results: {tmp_path / 'results'}", f"results: {tmp_path / inside}")
    )
    code, out = _check(env)
    assert code == 2 and _lines(out)["results"].startswith("FAIL")
    assert not (tmp_path / "atlas" / "out").exists()


def test_a_missing_results_folder_is_ok_when_its_ancestor_is_writable(
    env: Path, tmp_path: Path
) -> None:
    env.write_text(
        env.read_text().replace(
            f"results: {tmp_path / 'results'}", f"results: {tmp_path / 'new' / 'deep'}"
        )
    )
    code, out = _check(env)
    assert code == 0, out
    assert not (tmp_path / "new").exists()


def test_fix_runs_only_after_yes(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    venv = tmp_path / "work" / "curator" / f"curator-v{VERSION}"
    for p in sorted(venv.rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()
    venv.rmdir()
    code, out = _check(env, "--fix", input="n\n")
    assert code == 2 and "uv venv" in out and "Run it on login.example.invalid?" in out
    assert not (tmp_path / "uv.log").exists()
    code, out = _check(env, "--fix", input="y\n")
    assert code == 0, out
    assert "Remote command: uv venv --clear " in out  # the bare command, not the fix line
    calls = (tmp_path / "uv.log").read_text().splitlines()
    assert len(calls) == 2 and calls[0].startswith("venv")
    assert out.count("cluster-curator:") == 2  # the failing line, then the re-check
    assert _lines(out)["cluster-curator"].startswith("ok")
    assert not (tmp_path / "sbatch.log").exists()


def test_check_setup_never_calls_sbatch(env: Path, tmp_path: Path) -> None:
    _check(env)
    _check(env, "--fix", input="n\n")
    assert not (tmp_path / "sbatch.log").exists()


def test_how_far_the_atlas_is_behind_is_a_note_never_a_failure(env: Path, tmp_path: Path) -> None:
    atlas = tmp_path / "atlas"
    _git(atlas, "commit", "-q", "--allow-empty", "-m", "y")
    _git(atlas, "update-ref", "refs/remotes/origin/dev", "HEAD")
    _git(atlas, "reset", "-q", "--hard", "HEAD~1")
    code, out = _check(env)
    assert code == 0, out
    assert _lines(out)["atlas"].endswith("1 commit behind origin/dev as last fetched; git pull")
    shutil.rmtree(atlas / ".git")
    code, out = _check(env)
    assert code == 0, out
    assert _lines(out)["atlas"] == "ok chd-atlas runs; not a git checkout"


def test_a_missing_atlas_folder_says_to_correct_or_clone_it(env: Path, tmp_path: Path) -> None:
    env.write_text(
        env.read_text().replace(f"atlas: {tmp_path / 'atlas'}", f"atlas: {tmp_path / 'gone'}")
    )
    code, out = _check(env)
    assert code == 2 and _lines(out)["atlas"].startswith("FAIL")
    assert "     fix: correct atlas in the site file, or clone the atlas there" in out


def test_a_missing_site_argument_with_no_default_exits_2() -> None:
    result = runner.invoke(app, ["check-setup"], env={"CHD_CURATOR_SITE": ""})
    assert result.exit_code == 2 and "--site" in result.output


def test_a_role_the_site_does_not_define_fails_the_roles_line(env: Path) -> None:
    text = env.read_text().replace("  judge:\n    use: claude-opus-5-5\n", "")
    assert "judge:" not in text
    env.write_text(text)
    code, out = _check(env)
    assert code == 2
    assert _lines(out)["roles"].startswith("FAIL")
    assert "judge" in out.split("roles:")[1].split("claude:")[0]
    assert "fix: add roles.judge to the site file (use: one of claude-opus-5-5)" in out


def _every_failure_has_a_fix(out: str) -> None:
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("FAIL "):
            assert lines[i + 1].startswith("     fix: "), line


def test_a_finding_that_failed_must_say_how_to_fix_it() -> None:
    with pytest.raises(ValueError):
        setup_check.Finding("x", False, "broke")
    assert setup_check.Finding("x", True, "fine").fix == ""


@pytest.mark.parametrize("mode", ["unset-work", "ssh-down", "read-fails", "multi-line"])
def test_every_failing_line_is_followed_by_its_fix(
    env: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode == "unset-work":
        monkeypatch.setenv("FAKE_SSH_WORK", "")
    else:
        real = setup_check._ssh

        def ssh(host: str, command: str) -> tuple[int, str]:
            if mode == "multi-line":  # ssh's warnings come first; the reason is the last line
                return 255, "Warning: noise\n\nssh: no route to host\n"
            if mode == "ssh-down" or "HOME" in command:
                return 255, "no route"
            return real(host, command)

        monkeypatch.setattr(setup_check, "_ssh", ssh)
    code, out = _check(env)
    assert code == 2 and "FAIL" in out
    _every_failure_has_a_fix(out)


def test_a_fix_after_the_recheck_fails_still_has_its_fix_line(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        setup_check,
        "check_cluster_curator_again",
        lambda spec: setup_check.Finding("cluster-curator", False, "skipped", "fix the ssh line"),
    )
    monkeypatch.setattr(setup_check, "running_curator", lambda: ("0.0.1", "ab" * 20))
    code, out = _check(env, "--fix", input="y\n")
    _every_failure_has_a_fix(out)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can enter any folder")
def test_an_unreadable_parent_is_a_finding_not_a_traceback(env: Path, tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    env.write_text(
        env.read_text().replace(f"results: {tmp_path / 'results'}", f"results: {locked / 'r'}")
    )
    locked.chmod(0)
    try:
        result = runner.invoke(app, ["check-setup", "--site", str(env)])
    finally:
        locked.chmod(0o700)
    assert result.exit_code == 2 and (
        result.exception is None or isinstance(result.exception, SystemExit)
    )
    assert _lines(result.output)["results"].startswith("FAIL")
    _every_failure_has_a_fix(result.output)


def test_a_claude_that_cannot_run_is_a_finding_not_a_traceback(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = subprocess.run

    def run(cmd: list[str], *a: object, **kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "claude":
            raise PermissionError(13, "Permission denied")
        return real(cmd, *a, **kw)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr(setup_check.subprocess, "run", run)
    code, out = _check(env)
    assert code == 2 and _lines(out)["claude"].startswith("FAIL")
    _every_failure_has_a_fix(out)


def test_weights_reached_through_a_symlink_are_sized_as_the_file(env: Path, tmp_path: Path) -> None:
    models = tmp_path / "work" / "models"
    real = tmp_path / "shared.gguf"
    (models / QWEN_FILE).rename(real)
    (models / QWEN_FILE).symlink_to(real)
    (models / "dangling.gguf").symlink_to(tmp_path / "nowhere")
    code, out = _check(env)
    assert code == 0, out
    assert _lines(out)["model-files"].startswith("ok")


@pytest.mark.parametrize("answer", ["\n", ""])  # a bare Enter; stdin at EOF
def test_no_answer_does_not_run_the_install(env: Path, tmp_path: Path, answer: str) -> None:
    venv = tmp_path / "work" / "curator" / f"curator-v{VERSION}"
    (venv / "bin" / "python").unlink()
    code, out = _check(env, "--fix", input=answer)
    assert code == 2 and "[y/N]" in out and "Aborted" not in out
    assert not (tmp_path / "uv.log").exists()


def test_the_cluster_calls_go_through_ssh_with_batch_options(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # sinfo exists only on the fake cluster's PATH, and answers only for the site's partition
    monkeypatch.setenv("FAKE_SINFO_PARTITION", "gpu")
    code, out = _check(env)
    assert code == 2 and _lines(out)["partition"].startswith("FAIL")
    monkeypatch.setenv("FAKE_SINFO_PARTITION", "cpu")
    code, out = _check(env)
    assert code == 0, out
    # the fake answered both times: it is on the fake cluster's PATH only, so ssh reached it
    log = (tmp_path / "sinfo.log").read_text().splitlines()
    assert log == ["-h -p cpu -o %l"] * 2


def test_a_work_folder_with_a_space_installs_where_the_fix_says(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # $WORK is read on the cluster and spliced into the install command, so the venv is quoted.
    spaced = tmp_path / "w ork"
    (tmp_path / "work").rename(spaced)
    monkeypatch.setenv("FAKE_SSH_WORK", str(spaced))
    venv = spaced / "curator" / f"curator-v{VERSION}"
    shutil.rmtree(venv)
    code, out = _check(env, "--fix", input="y\n")
    assert shlex.quote(str(venv)) in out
    assert code == 0, out
    assert (venv / "bin" / "chd-curator").exists()


def test_fix_replaces_a_half_built_venv(env: Path, tmp_path: Path) -> None:
    # An install that stopped after `uv venv` (a timeout, no network for `uv pip install`)
    # leaves the folder; real uv refuses an existing folder without --clear, and so does the fake.
    venv = tmp_path / "work" / "curator" / f"curator-v{VERSION}"
    (venv / "bin" / "chd-curator").unlink()
    code, out = _check(env, "--fix", input="y\n")
    assert code == 0, out
    assert (tmp_path / "uv.log").read_text().splitlines()[0].startswith("venv --clear ")
    assert _lines(out)["cluster-curator"].startswith("ok")


def test_the_install_waits_longer_than_a_probe_and_says_what_did_not_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waited: list[object] = []

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        waited.append(kw["timeout"])
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(setup_check.subprocess, "run", run)
    code, out = setup_check.run_remote("login.example.invalid", "true")
    assert waited == [1800]
    assert code == 124 and out.startswith("the install did not finish in 1800 s")


def test_a_failing_sinfo_is_reported_as_itself(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_SINFO_EXIT", "127")
    code, out = _check(env)
    assert code == 2
    assert _lines(out)["partition"] == (
        "FAIL sinfo failed on login.example.invalid: sinfo: cannot reach the controller"
    )
    assert out.split("partition:")[1].splitlines()[1] == (
        "     fix: make sinfo runnable in a non-interactive ssh session "
        "(ssh login.example.invalid sinfo), then check again"
    )


@pytest.mark.parametrize(
    ("limits", "ok", "shown"),
    [("7-00:00:00\n2:00:00", False, "2:00:00"), ("7-00:00:00\n4:00:00", True, "4:00:00")],
)
def test_a_partition_with_several_limits_is_held_to_its_lowest(
    env: Path, monkeypatch: pytest.MonkeyPatch, limits: str, ok: bool, shown: str
) -> None:
    monkeypatch.setenv("FAKE_SINFO_LIMIT", limits)
    code, out = _check(env)
    line = _lines(out)["partition"]
    assert line.startswith("ok" if ok else "FAIL") and f"allows {shown}," in f"{line},"
    assert code == (0 if ok else 2)


def test_a_llama_server_that_is_a_folder_fails(env: Path) -> None:
    env.write_text(env.read_text().replace("$WORK/llama/llama-server", "$WORK/llama"))
    code, out = _check(env)
    assert code == 2 and _lines(out)["llama-server"].startswith("FAIL")


@pytest.mark.parametrize(
    ("probe", "marker"),
    [
        ("model-files", "stat -L"),
        ("cluster-curator", "/bin/chd-curator"),
        ("llama-server", "test -f"),
        ("partition", "sinfo -h"),
    ],
)
@pytest.mark.parametrize("failure", [124, 255])
def test_an_ssh_failure_in_a_probe_is_not_a_missing_file_or_venv(
    env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe: str,
    marker: str,
    failure: int,
) -> None:
    # 255 is ssh's own failure, 124 the probe's timeout: neither says the file or venv is missing
    real = setup_check._ssh

    def ssh(host: str, command: str, **kw: object) -> tuple[int, str]:
        if marker in command:
            return failure, "Warning: noise\nssh: connection reset by peer\n"
        return real(host, command)

    monkeypatch.setattr(setup_check, "_ssh", ssh)
    code, out = _check(env, "--fix", input="y\n")
    assert code == 2
    assert _lines(out)[probe] == (
        "FAIL ssh to login.example.invalid failed: ssh: connection reset by peer"
    )
    fix = out.split(f"{probe}:")[1].splitlines()[1]
    assert fix.startswith("     fix: check again; if it repeats, check that ssh ")
    assert "uv venv" not in out and not (tmp_path / "uv.log").exists()  # no install offered


def test_no_claude_is_fine_when_no_role_uses_claude_code(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = env.read_text()
    head, _, rest = text.partition("roles:\n")
    roles = "".join(
        f"  {r}:\n    id: {r}\n    kind: fake\n    model: m-{r}\n"
        "    context_tokens: 1000\n    concurrency: 1\n"
        for r in ROLES
    )
    env.write_text(head + "roles:\n" + roles + rest[rest.index("cluster:") :])
    real = subprocess.run

    def run(cmd: list[str], *a: object, **kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "claude":
            raise FileNotFoundError(2, "No such file or directory")
        return real(cmd, *a, **kw)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr(setup_check.subprocess, "run", run)
    code, out = _check(env)
    assert _lines(out)["claude"] == "ok claude is not on PATH; no role uses claude_code"
    assert code == 0, out


@pytest.mark.parametrize("broken", ["register", "metadata"])
def test_a_damaged_install_is_a_finding_not_a_traceback(
    env: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    def no_register(path: Path | None = None) -> list[object]:
        raise RegisterError("cannot read register: broken")

    def no_metadata() -> tuple[str, str | None]:
        raise importlib.metadata.PackageNotFoundError("chd-curator")

    if broken == "register":
        monkeypatch.setattr(setup_check, "load_register", no_register)
    else:
        monkeypatch.setattr(setup_check, "running_curator", no_metadata)
    result = runner.invoke(app, ["check-setup", "--site", str(env)])
    assert result.exit_code == 2 and isinstance(result.exception, SystemExit), result.output
    line = "roles" if broken == "register" else "cluster-curator"
    assert _lines(result.output)[line].startswith("FAIL")
    _every_failure_has_a_fix(result.output)

"""The service's flags come from one register entry, and its weights are checked first."""

from __future__ import annotations

import dataclasses
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from chd_curator import service
from chd_curator.register import find_entry, load_register
from chd_curator.service import (
    ServiceError,
    WeightsUnreadable,
    main,
    service_flags,
    verify_weights,
    weight_files,
)
from chd_curator.site import BackendSpec, model_key

RUN3 = find_entry("triage-screen", "deepseek-v4-flash-cpu-think", load_register())
SOCK = Path("/s/model.sock")
OWNED = [
    "-m",
    "--model",
    "-t",
    "--threads",
    "-c",
    "--ctx-size",
    "-np",
    "--parallel",
    "--host",
    "--port",
    "-a",
    "--alias",
    "--api-key",
    "--api-key-file",
    "--slots",
    "--no-slots",
    "--webui",
    "--ui",
    "--no-webui",
    "--no-ui",
    "--props",
    "-hf",
    "-hfr",
    "--hf-repo",
    "-hff",
    "--hf-file",
    "-mu",
    "--model-url",
    "-dr",
    "--docker-repo",
    "--slot-save-path",
]
VERBOSE = ["-v", "--verbose", "--log-verbose", "-lv", "--verbosity", "--log-verbosity",
           "--log-file", "--log-prompts-dir"]  # fmt: skip
# b12246 reads `_` as `-` in a word that starts with `--` (common/arg.cpp, before its lookup).
UNDERSCORED = ["--log_file", "--log_verbosity", "--log_prompts_dir", "--api_key", "--ctx_size",
               "--slot_save_path"]  # fmt: skip
ARGS = ["--load-mode", "none", "--reasoning", "on", "--reasoning-budget", "2048"]


def _with(**settings: Any):  # type: ignore[no-untyped-def]
    merged = {**RUN3.backend["settings"], **settings}
    return dataclasses.replace(RUN3, backend={**RUN3.backend, "settings": merged})


def test_flags_for_run_3s_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 144)  # the node; must not leak into -t
    flags = service_flags(RUN3, Path("/w/x-00001-of-00002.gguf"), tmp_path / "s" / "model.sock")
    assert flags == [
        "-m", "/w/x-00001-of-00002.gguf", "-np", "4", "-c", "32768", "-t", "64",
        "--load-mode", "none", "--reasoning", "on", "--reasoning-budget", "2048",
        "--host", str(tmp_path / "s" / "model.sock"),
        "--alias", "openai_compat:DeepSeek-V4-Flash-0731-MXFP4@cdb887cf78a0",
        "--no-webui", "--no-slots",
    ]  # fmt: skip


def test_a_value_holding_an_equals_sign_is_kept() -> None:
    """Only an option word may not hold ``=``; a value may (``--override-kv KEY=TYPE:VALUE``)."""
    entry = _with(server_args=[*ARGS, "--override-kv", "a.b=bool:false"])
    assert service_flags(entry, Path("/m.gguf"), SOCK)[14:16] == ["--override-kv", "a.b=bool:false"]


def _refused(cause: str, entry: Any, sock: Path = SOCK) -> tuple[Any, Path, str]:
    return entry, sock, cause


@pytest.mark.parametrize(
    ("entry", "sock", "cause"),
    [
        *(
            _refused(k, _with(**{k: v}))
            for k in ("slots", "context_per_slot", "cores")
            for v in (0, None)
        ),
        _refused("--load-mode", _with(server_args=["--reasoning", "on"])),
        _refused("--load-mode", _with(server_args=["--load-mode", "mmap", "--reasoning", "on"])),
        _refused("--reasoning", _with(server_args=["--load-mode", "none", "--reasoning", "auto"])),
        _refused("--reasoning", _with(server_args=["--load-mode", "none"])),
        *(_refused(flag, _with(server_args=[*ARGS, flag, "x"])) for flag in OWNED),
        *(_refused(flag, _with(server_args=[*ARGS, flag, "1"])) for flag in VERBOSE),
        *(_refused(flag, _with(server_args=[*ARGS, flag, "1"])) for flag in UNDERSCORED),
        # b12246 looks each word up whole, so it refuses an option written with `=` at start
        *(
            _refused(f"'{word}'.*next word", _with(server_args=args))
            for word, args in [
                ("--load-mode=none", ["--load-mode=none", "--reasoning", "on"]),
                ("--reasoning=off", ["--load-mode", "none", "--reasoning=off"]),
                ("--port=80", [*ARGS, "--port=80"]),
                ("-c=5", [*ARGS, "-c=5"]),
            ]
        ),
        _refused(".sock", RUN3, Path("/s/model.socket")),
        _refused("107", RUN3, Path("/" + "a" * 110 + ".sock")),
    ],
)
def test_an_entry_the_service_cannot_run_truthfully_is_refused(
    entry: Any, sock: Path, cause: str
) -> None:
    with pytest.raises(ServiceError, match=cause):
        service_flags(entry, Path("/m.gguf"), sock)


@pytest.mark.parametrize(
    ("args", "flag", "written"),
    [
        (["--load-mode", "none", "--reasoning", "on", "--reasoning", "auto"],
         "--reasoning", "--reasoning, --reasoning"),
        (["--load-mode", "none", "--reasoning", "on", "-rea", "auto"],
         "--reasoning", "--reasoning, -rea"),
        (["--load-mode", "none", "--load_mode", "mmap", "--reasoning", "on"],
         "--load-mode", "--load-mode, --load_mode"),
        (["--load-mode", "none", "-lm", "mmap", "--reasoning", "on"],
         "--load-mode", "--load-mode, -lm"),
        ([*ARGS, "--reasoning-budget", "4096"],
         "--reasoning-budget", "--reasoning-budget, --reasoning-budget"),
    ],
)  # fmt: skip
def test_a_repeated_or_aliased_pair_is_refused(args: list[str], flag: str, written: str) -> None:
    """b12246 applies every occurrence of an option in turn and warns only when one name
    repeats as written, so each of these would start and apply the later value last."""
    with pytest.raises(ServiceError, match=re.escape(f"holds {flag} 2 times ({written})")):
        service_flags(_with(server_args=args), Path("/m.gguf"), SOCK)


@pytest.mark.parametrize(
    "args",
    [
        ["-lm", "none", "-rea", "on"],
        ["--load_mode", "none", "--reasoning", "off"],
        ["--load-mode", "none", "--reasoning", "on", "--reasoning-budget", "-1", "-n", "-1"],
    ],
)
def test_a_rule_is_read_in_every_spelling_and_a_number_is_a_value(args: list[str]) -> None:
    """``-lm none`` is ``--load-mode none`` to b12246, so the rules read it, and the entry's
    own words are what run. ``-1`` twice is two values (no budget, no limit), not an option."""
    assert service_flags(_with(server_args=args), Path("/m.gguf"), SOCK)[8:-6] == args


def test_a_socket_path_of_exactly_107_bytes_is_accepted() -> None:
    sock = Path("/" + "a" * (107 - len("/.sock")) + ".sock")
    assert len(os.fsencode(sock)) == 107
    assert service_flags(RUN3, Path("/m.gguf"), sock)[-5] == str(sock)


def _weights(tmp_path: Path) -> tuple[Any, Path, list[Path]]:
    d = tmp_path / "w"
    d.mkdir()
    files = []
    pinned = []
    for i, body in enumerate((b"first file", b"second file, longer"), start=1):
        p = d / f"real-A-0000{i}-of-00002.gguf"
        p.write_bytes(body)
        files.append(p)
        pinned.append(
            {
                "name": f"…-A-0000{i}-of-00002.gguf",
                "bytes": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        )
    weights = {**RUN3.backend["settings"]["weights"], "files": pinned}
    return _with(weights=weights), d, files


def test_verified_weights_return_the_first_file(tmp_path: Path) -> None:
    entry, d, files = _weights(tmp_path)
    assert weight_files(entry, d) == files
    assert verify_weights(entry, d) == files[0]


def test_a_changed_byte_is_refused_naming_the_file(tmp_path: Path) -> None:
    entry, d, files = _weights(tmp_path)
    files[1].write_bytes(b"second file, longeR")  # same size, one byte differs
    with pytest.raises(ServiceError, match="00002.gguf.*sha256"):
        verify_weights(entry, d)
    files[1].write_bytes(b"short")
    with pytest.raises(ServiceError, match="00002.gguf.*bytes"):
        verify_weights(entry, d)


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    entry, d, files = _weights(tmp_path)
    files[0].unlink()
    with pytest.raises(ServiceError, match="0 files"):
        verify_weights(entry, d)


def test_two_files_matching_one_pinned_name_are_refused(tmp_path: Path) -> None:
    entry, d, _ = _weights(tmp_path)
    (d / "old-A-00001-of-00002.gguf").write_bytes(b"first file")
    with pytest.raises(ServiceError, match="2 files"):
        verify_weights(entry, d)


def _register_file(tmp_path: Path, entry: Any) -> Path:
    from chd_curator.register import REGISTER_PATH

    data = YAML(typ="safe").load(REGISTER_PATH.read_text(encoding="utf-8"))
    raw = next(e for e in data["entries"] if e["name"] == RUN3.name and e["role"] == RUN3.role)
    raw["backend"]["settings"] = dict(entry.backend["settings"])
    spec = BackendSpec(
        id="t", kind="openai_compat", model=raw["backend"]["model"],
        settings=raw["backend"]["settings"], context_tokens=1, concurrency=1, key_env=None,
    )  # fmt: skip
    raw["model_key"] = model_key(spec)  # the key covers the weights, so it changes with them
    path = tmp_path / "register.yaml"
    with path.open("w", encoding="utf-8") as out:
        YAML(typ="safe").dump({"entries": [raw]}, out)
    return path


def test_main_prints_nul_separated_flags_and_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry, d, files = _weights(tmp_path)
    reg = _register_file(tmp_path, entry)
    code = main(["flags", "triage-screen", RUN3.name, str(d), str(SOCK), str(reg)])
    out = capsys.readouterr().out
    assert code == 0
    assert out.split("\0") == service_flags(
        find_entry("triage-screen", RUN3.name, load_register(reg)), files[0], SOCK
    )


def test_a_refused_entry_is_refused_before_its_weights_are_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The flags are checked first: reading the weights takes minutes (`sha256sum` took 225 s
    over run 3's on the node), and a folder that does not exist must not hide a configuration
    error behind a retry."""
    entry, d, _ = _weights(tmp_path)
    reg = _register_file(tmp_path, _with(weights=entry.backend["settings"]["weights"],
                                         server_args=[*ARGS, "--port", "80"]))  # fmt: skip
    code = main(["flags", "triage-screen", RUN3.name, str(d / "absent"), str(SOCK), str(reg)])
    captured = capsys.readouterr()
    assert (code, captured.out) == (2, "")
    assert "holds --port" in captured.err


@pytest.mark.parametrize("what", ["the folder", "a file"])
def test_weights_that_cannot_be_read_exit_3(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """3, not 2: a share not mounted yet or a read error may pass, so the launcher retries it
    (its exit 1); a file that differs from its pin does not (2, below)."""
    entry, d, files = _weights(tmp_path)
    reg = _register_file(tmp_path, entry)
    folder = d / "absent" if what == "the folder" else d
    files[1].chmod(0)
    try:
        code = main(["flags", "triage-screen", RUN3.name, str(folder), str(SOCK), str(reg)])
    finally:
        files[1].chmod(0o600)
    captured = capsys.readouterr()
    assert (code, captured.out) == (3, "")
    assert captured.err.startswith("error: cannot read ")


def test_main_refusal_exits_2_with_nothing_on_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry, d, files = _weights(tmp_path)
    reg = _register_file(tmp_path, entry)
    files[0].write_bytes(b"tampered!!")
    code = main(["flags", "triage-screen", RUN3.name, str(d), str(SOCK), str(reg)])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.startswith("error: ") and "00001" in captured.err
    assert main(["flags", "triage-screen", "nope", str(d), str(SOCK), str(reg)]) == 2


def test_it_runs_as_a_module(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-m", "chd_curator.service", "flags"], capture_output=True, text=True
    )
    assert done.returncode == 2 and done.stdout == ""


def _repinned(entry: Any, index: int, **changes: Any) -> Any:
    weights = dict(entry.backend["settings"]["weights"])
    files = [dict(f) for f in weights["files"]]
    files[index].update(changes)
    return _with(weights={**weights, "files": files})


@pytest.mark.parametrize(
    ("make", "cause"),
    [
        (lambda e, d: (_with(weights={**e.backend["settings"]["weights"], "files": []}), d),
         "pins no weight files"),
        (lambda e, d: (_repinned(e, 0, name=None), d), "without a name"),
        (lambda e, d: (_repinned(e, 0, name="…"), d), "without a name"),
        (lambda e, d: (_repinned(e, 1, bytes="19"), d), "no pinned bytes and sha256"),
        (lambda e, d: (_repinned(e, 1, bytes=None), d), "no pinned bytes and sha256"),
        (lambda e, d: (_repinned(e, 1, sha256=""), d), "no pinned bytes and sha256"),
        (lambda e, d: (e, d / "absent"), "cannot read the weights directory"),
    ],
)  # fmt: skip
def test_a_pin_or_directory_that_cannot_be_read_is_refused(
    tmp_path: Path, make: Any, cause: str
) -> None:
    entry, d, _ = _weights(tmp_path)
    entry, d = make(entry, d)
    with pytest.raises(ServiceError, match=cause):
        verify_weights(entry, d)


def test_an_unreadable_file_is_found_before_any_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every pinned file is opened, then every size compared, before any file is hashed: a
    file the account cannot open (exit 3, which the launcher retries) or of the wrong size is
    reported without hashing the files before it, which every retry would hash again."""
    entry, d, files = _weights(tmp_path)
    hashed: list[Path] = []
    real = service._sha256

    def recorded(path: Path) -> str:
        hashed.append(path)
        return real(path)

    monkeypatch.setattr(service, "_sha256", recorded)
    files[1].chmod(0)
    try:
        with pytest.raises(WeightsUnreadable, match="cannot read .*00002.gguf"):
            verify_weights(entry, d)
    finally:
        files[1].chmod(0o600)
    assert hashed == []
    files[0].write_bytes(b"first filE")  # same size, would fail its sha256
    files[1].write_bytes(b"short")
    with pytest.raises(ServiceError, match="00002.gguf is 5 bytes"):
        verify_weights(entry, d)
    assert hashed == []

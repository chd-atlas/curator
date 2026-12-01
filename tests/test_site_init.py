"""``chd-curator site-init`` writes a site file that ``load_site`` accepts, and never more."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from chd_curator import cli
from chd_curator import register as register_mod
from chd_curator.cli import app
from chd_curator.register import RegisterError, load_register
from chd_curator.site import Site, load_site, model_key

runner = CliRunner()

ROLE_ARGS = [
    "--role=triage-screen=qwen3-30b-a3b-q4km",
    "--role=triage-check=claude-haiku-5-5",
    "--role=extract=claude-sonnet-5-5",
    "--role=blind-read=claude-opus-5-5",
    "--role=judge=claude-opus-5-5",
]
CLUSTER_ARGS = [
    "--cluster-host=login.example.invalid",
    "--cluster-folder=$WORK/curator",
    "--partition=cpu",
    "--memory=200G",
    "--max-hours=4",
    "--llama-server=$WORK/llama/llama-server",
    "--model-file=$WORK/models/m.gguf",
    "--module=gcc",
    "--module=cuda",
]
BASE = ["site-init", "--reviewer=E.A.M", "--atlas=/srv/atlas", "--results=/srv/results", *ROLE_ARGS]


def test_site_init_writes_a_file_load_site_accepts(tmp_path: Path) -> None:
    out = tmp_path / "newdir" / "site.yaml"
    result = runner.invoke(app, [*BASE, *CLUSTER_ARGS, f"--out={out}"])
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700
    assert list(out.parent.iterdir()) == [out]
    site = load_site(out)
    entries = {(e.role, e.name): e for e in load_register()}
    for arg in ROLE_ARGS:
        role, name = arg.removeprefix("--role=").split("=")
        assert model_key(site.roles[role]) == entries[(role, name)].model_key
    assert site.reviewer == "E.A.M"
    assert site.cluster is not None
    assert site.cluster.modules == ("gcc", "cuda")
    assert site.cluster.max_hours == 4.0
    text = out.read_text()
    order = [text.index(f"\n{k}:") if k != "reviewer" else 0 for k in ("atlas", "results", "roles")]
    assert text.startswith("reviewer:") and order == sorted(order)
    assert text.index("\ncluster:") > text.index("\nroles:")


def test_no_cluster_omits_the_section_and_refuses_cluster_options(tmp_path: Path) -> None:
    out = tmp_path / "site.yaml"
    result = runner.invoke(app, [*BASE, "--no-cluster", f"--out={out}"])
    assert result.exit_code == 0, result.output
    assert load_site(out).cluster is None
    other = tmp_path / "other.yaml"
    result = runner.invoke(app, [*BASE, "--no-cluster", "--partition=cpu", f"--out={other}"])
    assert result.exit_code == 2
    assert not other.exists()


def test_site_init_refuses_to_overwrite(tmp_path: Path) -> None:
    out = tmp_path / "site.yaml"
    out.write_text("keep me\n")
    result = runner.invoke(app, [*BASE, "--no-cluster", f"--out={out}"])
    assert result.exit_code == 2
    assert "--out" in result.output
    assert out.read_text() == "keep me\n"
    assert list(tmp_path.iterdir()) == [out]


def test_site_init_without_a_terminal_names_the_missing_option(tmp_path: Path) -> None:
    args = [a for a in BASE if not a.startswith("--reviewer")]
    result = runner.invoke(app, [*args, "--no-cluster", f"--out={tmp_path / 's.yaml'}"])
    assert result.exit_code == 2
    assert "--reviewer" in result.output
    result = runner.invoke(app, [*BASE, f"--out={tmp_path / 's.yaml'}"])
    assert result.exit_code == 2
    assert "--cluster-host" in result.output


@pytest.mark.parametrize(
    ("role_arg", "listed"),
    [
        ("--role=nonsense=x", "triage-screen"),
        ("--role=judge=nope", "claude-opus-5-5"),
        ("--role=judge=qwen3-30b-a3b-q4km", "claude-opus-5-5"),
    ],
)
def test_an_unknown_role_or_entry_name_is_a_usage_error(
    tmp_path: Path, role_arg: str, listed: str
) -> None:
    out = tmp_path / "s.yaml"
    result = runner.invoke(app, [*BASE, role_arg, "--no-cluster", f"--out={out}"])
    assert result.exit_code == 2
    assert listed in result.output
    assert not out.exists()


def test_site_init_writes_to_CHD_CURATOR_SITE_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "x" / "site.yaml"
    monkeypatch.setenv("CHD_CURATOR_SITE", str(target))
    result = runner.invoke(app, [*BASE, "--no-cluster"])
    assert result.exit_code == 0, result.output
    assert load_site(target).reviewer == "E.A.M"
    monkeypatch.setenv("CHD_CURATOR_SITE", "")
    result = runner.invoke(app, [*BASE, "--no-cluster"])
    assert result.exit_code == 2
    assert "--out" in result.output


def test_a_value_load_site_refuses_writes_nothing(tmp_path: Path) -> None:
    out = tmp_path / "site.yaml"
    args = [a if not a.startswith("--memory") else "--memory=lots" for a in CLUSTER_ARGS]
    result = runner.invoke(app, [*BASE, *args, f"--out={out}"])
    assert result.exit_code == 2
    assert "memory" in result.output
    assert list(tmp_path.iterdir()) == []


def test_site_init_prompts_on_a_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("chd_curator.cli._stdin_is_a_terminal", lambda: True)
    out = tmp_path / "site.yaml"
    args = [a for a in BASE if not a.startswith(("--reviewer", "--role=judge"))]
    result = runner.invoke(
        app, [*args, "--no-cluster", f"--out={out}"], input="Dr Who\nclaude-opus-5-5\n"
    )
    assert result.exit_code == 0, result.output
    assert "(reference)" in result.output
    assert load_site(out).reviewer == "Dr Who"


def test_a_target_that_is_or_becomes_a_symlink_is_never_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, elsewhere = tmp_path / "site.yaml", tmp_path / "elsewhere.yaml"
    out.symlink_to(elsewhere)  # dangling: exists() is False, but the name is taken
    result = runner.invoke(app, [*BASE, "--no-cluster", f"--out={out}"])
    assert result.exit_code == 2 and "--out" in result.output
    assert out.is_symlink() and not elsewhere.exists()
    out.unlink()
    real = cli.load_site

    def load_then_race(path: Path) -> Site:
        site = real(path)
        out.symlink_to(elsewhere)  # appears between the first check and the write
        return site

    monkeypatch.setattr(cli, "load_site", load_then_race)
    result = runner.invoke(app, [*BASE, "--no-cluster", f"--out={out}"])
    assert result.exit_code == 2 and "nothing was overwritten" in result.output
    assert out.is_symlink() and not elsewhere.exists()
    assert [p.name for p in tmp_path.iterdir()] == ["site.yaml"]  # no temporary file left


def test_values_a_yaml_1_1_reader_would_not_read_as_strings_are_quoted(tmp_path: Path) -> None:
    # The pipeline reads the site with snakeyaml (YAML 1.1): unquoted, yes/on/off are booleans.
    out = tmp_path / "site.yaml"
    args = [a for a in BASE if not a.startswith("--reviewer")] + ["--reviewer=yes"]
    cluster = [a for a in CLUSTER_ARGS if not a.startswith(("--cluster-host", "--partition"))]
    result = runner.invoke(
        app, [*args, *cluster, "--cluster-host=on", "--partition=off", f"--out={out}"]
    )
    assert result.exit_code == 0, result.output
    old = YAML(typ="safe").load("%YAML 1.1\n---\n" + out.read_text())
    assert (old["reviewer"], old["cluster"]["host"], old["cluster"]["partition"]) == (
        "yes", "on", "off",
    )  # fmt: skip
    assert old["cluster"]["max_hours"] == 4.0 and old["roles"]["judge"] == {
        "use": "claude-opus-5-5"
    }
    assert load_site(out).reviewer == "yes"


def test_an_unreadable_register_exits_2_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(path: Path | None = None) -> list[object]:
        raise RegisterError("cannot read register: broken")

    monkeypatch.setattr(register_mod, "load_register", broken)
    out = tmp_path / "site.yaml"
    result = runner.invoke(app, [*BASE, "--no-cluster", f"--out={out}"])
    assert result.exit_code == 2 and "cannot read register: broken" in result.output
    assert list(tmp_path.iterdir()) == []

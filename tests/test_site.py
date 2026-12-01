"""The site config: roles to backends, and the one thing it must never hold, a key."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chd_curator.cli import app
from chd_curator.register import load_register
from chd_curator.site import (
    TRANSPORT_KEYS,
    BackendSpec,
    SiteError,
    _use_backend,
    load_site,
    model_key,
)

runner = CliRunner()

README = Path(__file__).resolve().parents[1] / "README.md"


def _backend(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "b1",
        "kind": "claude_code",
        "model": "claude-sonnet-5-5",
        "context_tokens": 200000,
        "concurrency": 2,
    }
    base.update(over)
    return base


def _write(tmp_path: Path, roles: dict[str, dict[str, object]]) -> Path:
    from ruamel.yaml import YAML

    path = tmp_path / "site.yaml"
    with path.open("w", encoding="utf-8") as handle:
        YAML(typ="safe").dump({"roles": roles}, handle)
    return path


def _spec(**over: object) -> BackendSpec:
    b = _backend(**over)
    return BackendSpec(
        id="b1",
        kind="openai_compat",
        model=str(b["model"]),
        settings=dict(b.get("settings") or {}),  # type: ignore[call-overload]
        context_tokens=1,
        concurrency=1,
        key_env=None,
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"api_key": "abc"},
        {"key": "abc"},
        {"token": "abc"},
        {"settings": {"password": "hunter2"}},
        {"settings": {"auth": {"client_secret": "x"}}},
        {"settings": {"header": "sk-live-123"}},
        {"key_env": "sk-live-123"},
        {"key_env": "lowercase_value"},
        {"surprise": 1},
        {"settings": {"Authorization": "Bearer abc123"}},
        {"settings": {"headers": ["Bearer abc123"]}},
        {"settings": {"base_url": "http://user:pw@host"}},
        {"settings": {"base_url": "http://user@host"}},
        {"settings": {"pass": "abc"}},
        {"settings": {"api_key": 123456}},
        {"settings": {"extra": {"deeper": [{"cookie": "c"}]}}},
        {"settings": {"note": "bearer abc"}},
    ],
)
def test_a_site_config_with_a_literal_key_is_refused(
    tmp_path: Path, bad: dict[str, object]
) -> None:
    path = _write(tmp_path, {"extract": _backend(**bad)})
    with pytest.raises(SiteError):
        load_site(path)


def test_a_site_config_loads_and_refuses_the_malformed(tmp_path: Path) -> None:
    ok = load_site(
        _write(
            tmp_path,
            {"extract": _backend(key_env="ANTHROPIC_API_KEY", settings={"temperature": 0})},
        )
    )
    spec = ok.roles["extract"]
    assert spec.key_env == "ANTHROPIC_API_KEY" and spec.settings == {"temperature": 0}
    assert spec.concurrency == 2 and spec.context_tokens == 200000
    for roles in (
        {"summarise": _backend()},
        {"extract": _backend(concurrency=0)},
        {"extract": _backend(context_tokens=0)},
        {"extract": _backend(kind="telepathy")},
        {"extract": {k: v for k, v in _backend().items() if k != "model"}},
    ):
        with pytest.raises(SiteError):
            load_site(_write(tmp_path, roles))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("reader", "blind"),
    [
        ("claude-opus-5-5", "Claude-Opus-5-5"),
        ("claude-opus-5-5", "claude-opus-4-1"),
        ("claude-sonnet-5-5", "anthropic.sonnet-x"),
    ],
)
def test_the_same_model_in_both_reader_roles_is_refused(
    tmp_path: Path, reader: str, blind: str
) -> None:
    path = _write(
        tmp_path,
        {"extract": _backend(model=reader), "blind-read": _backend(id="b2", model=blind)},
    )
    with pytest.raises(SiteError, match="extract.*blind-read"):
        load_site(path)
    different = _write(
        tmp_path,
        {
            "extract": _backend(model="claude-sonnet-5-5"),
            "blind-read": _backend(id="b2", model="claude-opus-5-5"),
        },
    )
    assert set(load_site(different).roles) == {"extract", "blind-read"}


def test_a_model_key_changes_with_any_setting() -> None:
    base = model_key(_spec(settings={}))
    assert base == "openai_compat:claude-sonnet-5-5"
    seen = {base}
    for settings in ({"temperature": 0}, {"temperature": 1}, {"temperature": 0, "seed": 0}):
        seen.add(model_key(_spec(settings=settings)))
    assert len(seen) == 4
    # Order of keys is not a setting.
    assert model_key(_spec(settings={"a": 1, "b": 2})) == model_key(
        _spec(settings={"b": 2, "a": 1})
    )
    # Transport is not a setting of the model.
    assert {"base_url", "timeout_seconds", "dir"} == TRANSPORT_KEYS
    moved = model_key(_spec(settings={"temperature": 0, "base_url": "http://elsewhere"}))
    assert moved == model_key(_spec(settings={"temperature": 0}))
    assert re.fullmatch(r"openai_compat:claude-sonnet-5-5@[0-9a-f]{12}", moved)


def _example() -> str:
    text = README.read_text(encoding="utf-8")
    match = re.search(r"## Site config.*?```yaml site-config\n(.*?)```", text, re.S)
    assert match, "README.md has no yaml block under '## Site config'"
    return match.group(1)


def test_the_readme_site_example_loads(tmp_path: Path) -> None:
    example = _example()
    path = tmp_path / "site.yaml"
    path.write_text(example, encoding="utf-8")
    site = load_site(path)
    assert set(site.roles) == {"triage-screen", "triage-check", "extract", "blind-read", "judge"}
    assert not re.search(r"https?://(?!example\.invalid)", example)
    # The example is a real site: its capable roles are registered, its screen runs shadowed.
    plain = runner.invoke(app, ["check-site", "--site", str(path)])
    assert plain.exit_code == 2 and "triage-screen" in plain.output
    assert "extract" not in plain.output and "judge" not in plain.output
    shadowed = runner.invoke(
        app, ["check-site", "--site", str(path), "--shadow-role", "triage-screen"]
    )
    assert shadowed.exit_code == 0, shadowed.output


def _check(tmp_path: Path, roles: dict[str, dict[str, object]], *extra: str):  # type: ignore[no-untyped-def]
    return runner.invoke(app, ["check-site", "--site", str(_write(tmp_path, roles)), *extra])


def test_check_site_exit_codes(tmp_path: Path) -> None:
    ref = {"kind": "claude_code", "settings": {}, "context_tokens": 1000, "concurrency": 1}
    everything = {
        "triage-screen": {
            "id": "s",
            "kind": "fake",
            "model": "stub",
            "context_tokens": 1000,
            "concurrency": 1,
        },
        "triage-check": {"id": "c", "model": "claude-haiku-5-5", **ref},
        "extract": {"id": "e", "model": "claude-sonnet-5-5", **ref},
        "blind-read": {"id": "b", "model": "claude-opus-5-5", **ref},
        "judge": {"id": "j", "model": "claude-opus-5-5", **ref},
    }
    ok = _check(tmp_path, everything)
    assert ok.exit_code == 0, ok.output
    # An unqualified screen model is named by role and key; shadowing clears it.
    unq = {
        **everything,
        "triage-screen": {
            **everything["triage-screen"],
            "kind": "openai_compat",
            "model": "mystery",
        },
    }
    bad = _check(tmp_path, unq)
    assert bad.exit_code == 2
    assert "triage-screen" in bad.output and "openai_compat:mystery" in bad.output
    shadowed = _check(tmp_path, unq, "--shadow-role", "triage-screen")
    assert shadowed.exit_code == 0, shadowed.output
    # A role the site omits is a failure, not a pass.
    missing = {k: v for k, v in everything.items() if k != "judge"}
    gone = _check(tmp_path, missing)
    assert gone.exit_code == 2 and "judge" in gone.output
    # Only the screen may be shadowed (R-SWA-41): the check decides, so it must be qualified.
    for role in ("judge", "triage-check"):
        usage = _check(tmp_path, everything, "--shadow-role", role)
        assert usage.exit_code == 2 and "shadow" in usage.output, role
    # A site that does not load names why.
    broken = _check(tmp_path, {"extract": {**everything["extract"], "api_key": "x"}})
    assert broken.exit_code == 2 and "api_key" in broken.output


# --- the minimal setup: `use:` roles and the new top-level sections -----------------------

SCREEN_KEY = "openai_compat:DeepSeek-V4-Flash-0731-MXFP4@cdb887cf78a0"
SCREEN = "deepseek-v4-flash-cpu-think"


def test_a_use_role_has_the_entrys_model_key(tmp_path: Path) -> None:
    site = load_site(
        _write(tmp_path, {"triage-screen": {"use": SCREEN}, "judge": {"use": "claude-opus-5-5"}})
    )
    assert model_key(site.roles["triage-screen"]) == SCREEN_KEY
    assert model_key(site.roles["judge"]) == "claude_code:claude-opus-5-5"
    by_key = load_site(_write(tmp_path, {"triage-screen": {"use": SCREEN_KEY}}))
    assert model_key(by_key.roles["triage-screen"]) == SCREEN_KEY


def test_use_defaults_id_context_and_concurrency_from_the_entry(tmp_path: Path) -> None:
    spec = load_site(_write(tmp_path, {"triage-screen": {"use": SCREEN}})).roles["triage-screen"]
    assert (spec.id, spec.context_tokens, spec.concurrency) == (SCREEN, 8192, 4)
    assert spec.kind == "openai_compat" and spec.model == "DeepSeek-V4-Flash-0731-MXFP4"
    over = {"use": SCREEN, "id": "mine", "context_tokens": 4096, "concurrency": 2}
    spec = load_site(_write(tmp_path, {"triage-screen": over})).roles["triage-screen"]
    assert (spec.id, spec.context_tokens, spec.concurrency) == ("mine", 4096, 2)
    assert model_key(spec) == SCREEN_KEY


def test_use_accepts_transport_settings_and_keeps_the_key(tmp_path: Path) -> None:
    raw = {"use": SCREEN, "settings": {"base_url": "http://example.invalid:8080"}}
    spec = load_site(_write(tmp_path, {"triage-screen": raw})).roles["triage-screen"]
    assert spec.settings["base_url"] == "http://example.invalid:8080"
    assert spec.settings["cores"] == 64  # the entry's settings are kept beside it
    assert model_key(spec) == SCREEN_KEY


@pytest.mark.parametrize(
    ("bad", "guard"),
    [
        ({"kind": "fake"}, "identity key"),
        ({"model": "other"}, "identity key"),
        ({"settings": {"cores": 8}}, "only transport settings"),
        ({"settings": {"max_tokens": 1}}, "only transport settings"),
    ],
)
def test_use_with_identity_fields_is_refused(
    tmp_path: Path, bad: dict[str, object], guard: str
) -> None:
    # Each case names its own guard: the later model_key check also says "use", so a bare
    # match on "use" passed with the settings guard deleted.
    path = _write(tmp_path, {"triage-screen": {"use": SCREEN, **bad}})
    with pytest.raises(SiteError, match=guard):
        load_site(path)


def test_use_refuses_an_entry_whose_recorded_key_is_not_its_resolved_key() -> None:
    # load_register already forces every entry's key to equal its backend's, so no site file
    # reaches this guard; a hand-built register does.
    register = [
        replace(e, model_key="openai_compat:other") if e.name == SCREEN else e
        for e in load_register()
    ]
    with pytest.raises(SiteError, match="resolves to"):
        _use_backend("triage-screen", {"use": SCREEN}, register)


def test_use_naming_no_entry_or_another_roles_entry_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SiteError, match="nothing-like-it"):
        load_site(_write(tmp_path, {"judge": {"use": "nothing-like-it"}}))
    with pytest.raises(SiteError, match="judge"):
        load_site(_write(tmp_path, {"judge": {"use": SCREEN}}))


def test_a_full_role_site_loads_as_before(tmp_path: Path) -> None:
    path = tmp_path / "site.yaml"
    match = re.search(r"```yaml site-config-full\n(.*?)```", README.read_text("utf-8"), re.S)
    assert match, "README.md has no full-role example"
    path.write_text(match.group(1), encoding="utf-8")
    site = load_site(path)
    assert {r: model_key(b) for r, b in site.roles.items()} == {
        "triage-screen": "openai_compat:MODEL-FILE-NAME@81eb687abdab",
        "triage-check": "claude_code:claude-haiku-5-5",
        "extract": "claude_code:claude-sonnet-5-5",
        "blind-read": "claude_code:claude-opus-5-5",
        "judge": "claude_code:claude-opus-5-5",
    }
    assert (site.reviewer, site.atlas, site.results, site.cluster) == (None, None, None, None)


CLUSTER: dict[str, object] = {
    "host": "login.example.invalid",
    "folder": "$WORK/curator",
    "partition": "cpu",
    "memory": "200G",
    "max_hours": 2.5,
    "llama_server": "$WORK/llama/llama-server",
    "model_file": "/data/models/m.gguf",
    "modules": ["gcc", "cmake/3.2"],
}


def _full(tmp_path: Path, **over: object) -> Path:
    data: dict[str, object] = {
        "roles": {"judge": {"use": "claude-opus-5-5"}},
        "reviewer": "E.A.M",
        "atlas": "~/atlas",
        "results": "/abs/results",
        "cluster": dict(CLUSTER),
    }
    data.update(over)
    path = tmp_path / "full.yaml"
    from ruamel.yaml import YAML

    with path.open("w", encoding="utf-8") as handle:
        YAML(typ="safe").dump(data, handle)
    return path


def test_top_level_sections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    site = load_site(_full(tmp_path))
    assert site.reviewer == "E.A.M"
    assert site.atlas == tmp_path / "home" / "atlas" and isinstance(site.atlas, Path)
    assert site.results == Path("/abs/results")
    cluster = site.cluster
    assert cluster is not None
    assert (cluster.host, cluster.folder, cluster.partition) == (
        "login.example.invalid", "$WORK/curator", "cpu",
    )  # fmt: skip
    assert cluster.memory == "200G" and cluster.max_hours == 2.5
    assert (cluster.llama_server, cluster.model_file) == (
        "$WORK/llama/llama-server", "/data/models/m.gguf",
    )  # fmt: skip
    assert cluster.modules == ("gcc", "cmake/3.2")
    minimal = {k: v for k, v in CLUSTER.items() if k != "modules"}
    assert load_site(_full(tmp_path, cluster=minimal)).cluster.modules == ()  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("over", "named"),
    [
        ({"surprise": 1}, "surprise"),
        ({"cluster": {**CLUSTER, "extra": 1}}, "extra"),
        ({"cluster": {**CLUSTER, "memory": "200 GB"}}, "memory"),
        ({"cluster": {**CLUSTER, "max_hours": 0}}, "max_hours"),
        ({"cluster": {**CLUSTER, "folder": "$WORKDIR/x"}}, "folder"),
        ({"cluster": {**CLUSTER, "folder": "$WORK/a,b"}}, "folder"),
        ({"cluster": {**CLUSTER, "model_file": "relative/m.gguf"}}, "model_file"),
        ({"cluster": {**CLUSTER, "modules": ["gcc 12"]}}, "modules"),
        ({"cluster": {**CLUSTER, "modules": ["-x"]}}, "modules"),
        ({"cluster": {k: v for k, v in CLUSTER.items() if k != "partition"}}, "partition"),
        ({"cluster": {**CLUSTER, "partition": "cpu p"}}, "partition"),  # B4: --partition=
        # ssh would read a host starting with '-' as an option: ProxyCommand runs HERE
        ({"cluster": {**CLUSTER, "host": "-oProxyCommand=touch${IFS}x"}}, "cluster.host"),
        ({"cluster": {**CLUSTER, "host": "login example.invalid"}}, "cluster.host"),
        # a path reaches the remote shell: no operator, quote, space or $ after the prefix
        ({"cluster": {**CLUSTER, "folder": "/scratch/a;touch>x;#"}}, "folder"),
        ({"cluster": {**CLUSTER, "folder": "$WORK/a$b"}}, "folder"),
        ({"cluster": {**CLUSTER, "llama_server": "~/bin/llama'server"}}, "llama_server"),
        ({"cluster": {**CLUSTER, "model_file": "$WORK/m`id`.gguf"}}, "model_file"),
        ({"cluster": {**CLUSTER, "max_hours": True}}, "max_hours"),
        ({"cluster": {**CLUSTER, "max_hours": 1e6}}, "max_hours"),
        ({"atlas": "relative/atlas"}, "atlas"),
        ({"results": ""}, "results"),
    ],
)
def test_the_new_sections_refuse_what_they_cannot_use(
    tmp_path: Path, over: dict[str, object], named: str
) -> None:
    with pytest.raises(SiteError, match=named):
        load_site(_full(tmp_path, **over))


def test_the_cluster_section_keeps_odd_but_safe_values(tmp_path: Path) -> None:
    odd = {
        **CLUSTER,
        "host": "me@login-2.example.invalid",
        "folder": "$WORK/a-b_c.d+e@f~g%h/x",
        "llama_server": "~/bin/llama-server",
        "max_hours": 999999,
    }
    cluster = load_site(_full(tmp_path, cluster=odd)).cluster
    assert cluster is not None
    assert (cluster.host, cluster.folder, cluster.llama_server, cluster.max_hours) == (
        "me@login-2.example.invalid", "$WORK/a-b_c.d+e@f~g%h/x", "~/bin/llama-server", 999999.0,
    )  # fmt: skip


@pytest.mark.parametrize(
    "over",
    [{"cluster": {**CLUSTER, "host": "sk-abc"}}, {"reviewer": "Bearer x"}],
)
def test_secret_guards_cover_the_new_sections(tmp_path: Path, over: dict[str, object]) -> None:
    with pytest.raises(SiteError):
        load_site(_full(tmp_path, **over))


def test_default_site_path_honours_CHD_CURATOR_SITE(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chd_curator.site import default_site_path

    monkeypatch.setenv("CHD_CURATOR_SITE", str(tmp_path / "x.yaml"))
    assert default_site_path() == tmp_path / "x.yaml"
    monkeypatch.setenv("CHD_CURATOR_SITE", "")
    assert default_site_path() is None
    monkeypatch.delenv("CHD_CURATOR_SITE")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_site_path() == tmp_path / ".config" / "chd-curator" / "site.yaml"

"""The qualification register: which model may fill which role."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

from chd_curator.register import Entry, RegisterError, allowed, find_entry, load_register
from chd_curator.roles import ROLES
from chd_curator.site import BackendSpec, model_key


def _b(kind: str = "openai_compat", model: str = "m", **settings: object) -> BackendSpec:
    return BackendSpec(
        id="b",
        kind=kind,
        model=model,
        settings=settings,  # type: ignore[arg-type]
        context_tokens=1,
        concurrency=1,
        key_env=None,
    )


def _entry(role: str, b: BackendSpec, verdict: str) -> Entry:
    return Entry(
        role=role,
        name="n",
        model_key=model_key(b),
        verdict=verdict,  # type: ignore[arg-type]
        gold="g",
        gold_digest="d",
        rules_digest="r",
        date="2026-11-26",
        scores={},
        note="n",
    )


def test_allowed_accepts_pass_and_reference_and_refuses_fail_and_absent() -> None:
    b = _b(temperature=0)
    for verdict, expected in (("pass", True), ("reference", True), ("fail", False)):
        got = allowed("extract", b, [_entry("extract", b, verdict)])
        assert (got is not None) == expected
        if got is not None:
            assert got.verdict == verdict
    reg = [_entry("extract", b, "pass")]
    assert allowed("judge", b, reg) is None  # another role
    assert allowed("extract", _b(temperature=1), reg) is None  # another setting
    assert allowed("extract", _b(), []) is None
    # Test backends need no entry, and say so.
    for kind in ("replay", "fake"):
        got = allowed("extract", _b(kind=kind), [])
        assert got is not None and got.verdict == "reference"
        assert "answers are recorded or scripted" in got.note


def test_two_entries_for_one_role_and_key_are_refused(tmp_path: Path) -> None:
    row = (
        "- {role: extract, name: x, model_key: 'fake:x', verdict: reference, gold: '',"
        " gold_digest: '', rules_digest: '', date: '2026-11-26', scores: {}, note: n,"
        " backend: {kind: fake, model: x, settings: {}}}\n"
    )
    path = tmp_path / "q.yaml"
    path.write_text("entries:\n" + row + row, encoding="utf-8")
    with pytest.raises(RegisterError, match="twice"):
        load_register(path)


@pytest.mark.parametrize(
    "mutation",
    [
        "verdict: maybe",
        "role: summarise",
        "model_key: 'fake:other'",
        "gold: ''",  # a pass needs its gold
        "surprise: 1",
        # the backend's defaults: a positive integer, never a bool, and no other key beside them
        "backend: {kind: fake, model: x, settings: {}, context_tokens: 0}",
        "backend: {kind: fake, model: x, settings: {}, concurrency: true}",
        "backend: {kind: fake, model: x, settings: {}, cores: 8}",
        # a name a site could mistake for a model_key
        "name: 'fake:x'",
        "name: 'x@0123456789ab'",
    ],
)
def test_a_malformed_register_is_refused(tmp_path: Path, mutation: str) -> None:
    base = {
        "role": "extract",
        "name": "x",
        "model_key": "'fake:x'",
        "verdict": "pass",
        "gold": "g",
        "gold_digest": "d",
        "rules_digest": "r",
        "date": "'2026-11-26'",
        "scores": "{}",
        "note": "n",
        "backend": "{kind: fake, model: x, settings: {}}",
    }
    key, _, value = mutation.partition(": ")
    base[key] = value
    row = "- {" + ", ".join(f"{k}: {v}" for k, v in base.items()) + "}\n"
    path = tmp_path / "q.yaml"
    path.write_text("entries:\n" + row, encoding="utf-8")
    with pytest.raises(RegisterError):
        load_register(path)


def test_the_packaged_register_records_the_three_benchmark_failures() -> None:
    register = load_register()
    fails = [e for e in register if e.verdict == "fail"]
    assert {e.role for e in fails} == {"triage-screen"}
    assert sorted(e.scores["with_findings_included"] for e in fails) == [76, 79, 82]
    assert {e.scores["with_findings"] for e in fails} == {86}
    assert {e.gold for e in fails} == {"triage-444-2026-11-26"}
    assert {e.gold_digest for e in fails} == {
        "1b6892213c319e43ed4c7d4c14606502f0a1df97c80d5879980bf07891bcd2b7"
    }
    assert all(e.model_key.startswith("openai_compat:") and e.date == "2026-11-26" for e in fails)
    assert len({e.model_key for e in fails}) == 3
    assert all("94b1d8d" in e.note for e in fails)
    # The three keys are the keys a site configured with exactly these settings would compute.
    for e in fails:
        spec = BackendSpec(
            id="x",
            kind=e.backend["kind"],
            model=e.backend["model"],
            settings=e.backend["settings"],
            context_tokens=1,
            concurrency=1,
            key_env=None,
        )
        assert model_key(spec) == e.model_key
        assert allowed(e.role, spec, register) is None


def test_the_packaged_register_references_and_states_its_bias() -> None:
    register = load_register()
    refs = {e.role: e.model_key for e in register if e.verdict == "reference"}
    assert refs == {
        "triage-check": "claude_code:claude-haiku-5-5",
        "extract": "claude_code:claude-sonnet-5-5",
        "blind-read": "claude_code:claude-opus-5-5",
        "judge": "claude_code:claude-opus-5-5",
    }
    assert set(refs) <= set(ROLES)
    assert all("favours" in e.note for e in register)
    assert all(e.note.startswith("produced the gold") for e in register if e.verdict == "reference")
    # Each reference is allowed on its own role, with no settings.
    for e in register:
        if e.verdict == "reference":
            spec = BackendSpec(
                id="x",
                kind="claude_code",
                model=e.backend["model"],
                settings={},
                context_tokens=1,
                concurrency=1,
                key_env=None,
            )
            assert allowed(e.role, spec, register) is not None


def test_the_failures_were_measured_under_one_rules_text() -> None:
    # The benchmark's rules text is local to the owner, so the digest cannot be re-derived
    # here; pin its shape and that all three failures share it.
    fails = [e for e in load_register() if e.verdict == "fail"]
    assert len({e.rules_digest for e in fails}) == 1
    assert re.fullmatch(r"[0-9a-f]{64}", fails[0].rules_digest)


def test_every_entry_has_a_name_unique_within_its_role() -> None:
    """A released name never changes its key. A site's ``use: NAME`` must keep meaning the
    model it meant when it was written, and the cluster resolves ``use:`` with its own copy of
    the register, so pointing a released name at another key would change what an existing
    site runs without a word. A new key gets a new name; these triples only grow."""
    assert [(e.role, e.name, e.model_key) for e in load_register()] == [
        ("triage-check", "claude-haiku-5-5", "claude_code:claude-haiku-5-5"),
        ("extract", "claude-sonnet-5-5", "claude_code:claude-sonnet-5-5"),
        ("blind-read", "claude-opus-5-5", "claude_code:claude-opus-5-5"),
        ("judge", "claude-opus-5-5", "claude_code:claude-opus-5-5"),
        (
            "triage-screen",
            "qwen3-30b-a3b-q4km",
            "openai_compat:Qwen3-30B-A3B-Instruct-2507-Q4_K_M@7c5f79b9acd5",
        ),
        (
            "triage-screen",
            "deepseek-v4-flash-cpu",
            "openai_compat:DeepSeek-V4-Flash-0731-MXFP4@3c272a01d12a",
        ),
        (
            "triage-screen",
            "deepseek-v4-flash-cpu-think",
            "openai_compat:DeepSeek-V4-Flash-0731-MXFP4@cdb887cf78a0",
        ),
    ]


def test_find_entry_matches_a_model_key_before_a_name() -> None:
    # Hand-built: the loader refuses a name holding ':' or '@', so a packaged register cannot
    # carry a name equal to another entry's key. find_entry must not depend on that alone.
    b = replace(_entry("judge", _b(model="b"), "pass"), name="b")
    named_like_b = replace(_entry("judge", _b(model="a"), "pass"), name=b.model_key)
    assert find_entry("judge", b.model_key, [named_like_b, b]) is b
    assert find_entry("judge", "b", [named_like_b, b]) is b


def test_find_entry_by_name_and_by_key_is_the_same_entry() -> None:
    reg = load_register()
    key = "openai_compat:DeepSeek-V4-Flash-0731-MXFP4@cdb887cf78a0"
    by_name = find_entry("triage-screen", "deepseek-v4-flash-cpu-think", reg)
    assert by_name is find_entry("triage-screen", key, reg)
    assert by_name.model_key == key


def test_find_entry_unknown_names_the_roles_entries() -> None:
    with pytest.raises(RegisterError, match="deepseek-v4-flash-cpu-think"):
        find_entry("triage-screen", "nope", load_register())


def test_find_entry_never_crosses_roles() -> None:
    with pytest.raises(RegisterError):
        find_entry("triage-check", "claude-opus-5-5", load_register())


def test_backend_defaults_never_enter_model_key() -> None:
    reg = load_register()  # the loader recomputes every key from the backend and refuses a mismatch
    defaults = {e.name: (e.backend["context_tokens"], e.backend["concurrency"]) for e in reg}
    assert defaults["claude-haiku-5-5"] == (200000, 2)
    assert defaults["claude-opus-5-5"] == (200000, 1)  # the judge's, the later entry
    assert defaults["deepseek-v4-flash-cpu"] == (8192, 4)
    for e in reg:
        assert "context_tokens" not in e.backend["settings"]
        assert "concurrency" not in e.backend["settings"]


def test_two_entries_differing_only_in_defaults_have_one_key(tmp_path: Path) -> None:
    def row(role: str, defaults: str) -> str:
        return (
            f"- {{role: {role}, name: x, model_key: 'fake:x', verdict: reference, gold: '',"
            " gold_digest: '', rules_digest: '', date: '2026-11-26', scores: {}, note: n,"
            f" backend: {{kind: fake, model: x, settings: {{}}{defaults}}}}}\n"
        )

    path = tmp_path / "q.yaml"
    path.write_text(
        "entries:\n"
        + row("judge", "")
        + row("extract", ", context_tokens: 7, concurrency: 3")
        + row("blind-read", ", context_tokens: 9000, concurrency: 1"),
        encoding="utf-8",
    )
    entries = load_register(path)
    assert [e.backend.get("context_tokens") for e in entries] == [None, 7, 9000]
    assert {e.model_key for e in entries} == {"fake:x"}
    specs = [_b(kind="fake", model="x") for _ in range(2)]
    assert model_key(replace(specs[0], context_tokens=7, concurrency=3)) == model_key(specs[1])


def test_a_duplicate_name_within_a_role_is_refused(tmp_path: Path) -> None:
    def row(key: str) -> str:
        return (
            f"- {{role: judge, name: same, model_key: 'fake:{key}', verdict: reference, gold: '',"
            " gold_digest: '', rules_digest: '', date: '2026-11-26', scores: {}, note: n,"
            f" backend: {{kind: fake, model: {key}, settings: {{}}}}}}\n"
        )

    path = tmp_path / "q.yaml"
    path.write_text("entries:\n" + row("a") + row("b"), encoding="utf-8")
    with pytest.raises(RegisterError, match="same"):
        load_register(path)

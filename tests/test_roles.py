"""Roles: each model step's input, assembled from a task file and the house rules it cites.

A role file names rule sections by heading and states no rule itself (CP section 10); the
rules reach the model verbatim, from the atlas's ``curator/curator-rules.md``. These tests
hold the assembly byte for byte, refuse a cite that matches nothing, and keep the digests
honest. The fixture rules file (``tests/fixtures/roles``) is small and carries every heading
a packaged role cites; one test assembles every role against the real file in
``$CHD_ATLAS_ROOT``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from ruamel.yaml import YAML

from chd_curator import roles
from chd_curator.atlas import Frame
from chd_curator.roles import ROLES, RoleError, assemble
from rules_text import restated

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
FIXTURE_ROOT = HERE / "fixtures" / "roles"
RUN = HERE / "fixtures" / "run" / "local" / "literature" / "runs" / "TBX5" / "r1"
JUDGE = HERE / "fixtures" / "run-judge"
TRIAGE = {"gene": "TBX5", "hit": "PMID:91000001\nA title\nAn abstract."}
READER = {
    "manifest": '{"papers": []}',
    "texts": "== PMID:91000001 ==\nSome text.",
    "registries": "--- file: curation/cohorts.yaml ---\ncohorts: []\n",
}
INPUTS: dict[str, dict[str, str]] = {
    "triage-screen": TRIAGE,
    "triage-check": TRIAGE,
    "extract": READER,
    "blind-read": READER,
    "judge": {**READER, "owner_notes": "none"},
}


def _fixture_rules() -> str:
    return (FIXTURE_ROOT / "curator" / "curator-rules.md").read_text(encoding="utf-8")


def _root_with(tmp_path: Path, rules: str) -> Path:
    (tmp_path / "curator").mkdir(parents=True, exist_ok=True)
    (tmp_path / "curator" / "curator-rules.md").write_text(rules, encoding="utf-8")
    return tmp_path


def _between(text: str, start: str, stop: str) -> str:
    """The fixture's text from line ``start`` up to, not including, line ``stop``, minus the
    trailing blank lines: an independent reading of what a section is."""
    lines = text.split("\n")
    begin = lines.index(start)
    end = lines.index(stop, begin + 1)
    kept = lines[begin:end]
    while not kept[-1].strip():
        kept.pop()
    return "\n".join(kept)


def _cites(role: str) -> list[str]:
    head = (roles.WORKFLOW / "roles" / f"{role}.md").read_text(encoding="utf-8")
    front = YAML(typ="safe").load(head.split("---\n")[1])
    cites: list[str] = front["cites"]
    return cites


def test_a_cited_section_reaches_the_prompt_byte_for_byte() -> None:
    rules = _fixture_rules()
    triage = _between(rules, "## Triage", "## Findings")
    assert triage.endswith("with `code` and a trailing space.  ")  # trailing blank lines are cut
    got = assemble("triage-check", FIXTURE_ROOT, INPUTS["triage-check"])
    assert f"--- rules: Triage ---\n{triage}\n--- end rules: Triage ---" in got.system
    # A section runs to the next heading of its own or a higher level: `Findings` takes the
    # `### Variants` beneath it, and stops before `## Attribution and approval`.
    findings = _between(rules, "## Findings", "## Attribution and approval")
    assert "### Variants" in findings
    got = assemble("extract", FIXTURE_ROOT, INPUTS["extract"])
    assert f"--- rules: Findings ---\n{findings}\n--- end rules: Findings ---" in got.system
    assert got.system.index("rules: Principles") < got.system.index("rules: Findings")  # cite order
    assert "Cited by no role" not in got.system and "cited by no role" not in got.system


def test_the_system_text_is_the_task_then_the_rules_then_the_answer_schema() -> None:
    got = assemble("judge", FIXTURE_ROOT, INPUTS["judge"])
    schema = json.dumps(got.schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    task = (roles.WORKFLOW / "roles" / "judge.md").read_text(encoding="utf-8")
    task = task.split("## Task\n", 1)[1].split("\n## Inputs", 1)[0].strip()
    assert got.system.startswith(task + "\n\n--- rules: ")
    assert got.system.endswith(f"--- answer schema ---\n{schema}\n--- end answer schema ---")
    assert got.user.count("Some text.") == 1 and '{"papers": []}' in got.user
    assert got.role == "judge"


@pytest.mark.parametrize("missing", ["Triage", "Findings", "Principles"])
def test_a_heading_that_does_not_exist_is_refused(missing: str, tmp_path: Path) -> None:
    rules = _fixture_rules().replace(f"## {missing}\n", f"## {missing} renamed\n")
    root = _root_with(tmp_path, rules)
    role = "triage-check" if missing == "Triage" else "extract"
    with pytest.raises(RoleError, match=missing):
        assemble(role, root, INPUTS[role])


def test_a_heading_that_matches_twice_is_refused(tmp_path: Path) -> None:
    root = _root_with(tmp_path, _fixture_rules() + "\n## Triage\n\nA second one.\n")
    with pytest.raises(RoleError, match="Triage.*more than one|more than one.*Triage"):
        assemble("triage-check", root, TRIAGE)


def test_a_missing_rules_file_an_unknown_role_and_wrong_inputs_are_refused(tmp_path: Path) -> None:
    with pytest.raises(RoleError, match="curator-rules.md"):
        assemble("triage-check", tmp_path, TRIAGE)
    with pytest.raises(RoleError, match="no-such-role"):
        assemble("no-such-role", FIXTURE_ROOT, TRIAGE)
    with pytest.raises(RoleError, match="hit"):
        assemble("triage-check", FIXTURE_ROOT, {"gene": "TBX5"})
    with pytest.raises(RoleError, match="extra"):
        assemble("triage-check", FIXTURE_ROOT, {**TRIAGE, "extra": "x"})


def test_an_input_is_inserted_as_written_and_never_read_as_a_placeholder() -> None:
    got = assemble("triage-check", FIXTURE_ROOT, {"gene": "{{hit}}", "hit": "{{gene}} $1 \\1"})
    assert "{{hit}}" in got.user and "{{gene}} $1 \\1" in got.user


@pytest.mark.parametrize("role", ROLES)
def test_no_role_file_restates_a_rule(role: str) -> None:
    task = (roles.WORKFLOW / "roles" / f"{role}.md").read_text(encoding="utf-8")
    task = task.split("## Task\n", 1)[1].split("\n## Inputs", 1)[0]
    assert len(task.split()) > 30, "a role's task says what the call does"
    assert restated(task, _fixture_rules()) == []
    rules = Path(os.environ["CHD_ATLAS_ROOT"], "curator", "curator-rules.md")
    assert restated(task, rules.read_text(encoding="utf-8")) == []
    # The detector can fail: a sentence copied from the fixture is found.
    sentence = (
        "A fixture rule that no role file may repeat: zebras graze quietly beside "
        "the old river bank."
    )
    assert restated(task + "\n" + sentence, _fixture_rules()) != []


def test_the_digest_moves_with_the_rules_the_inputs_and_the_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = assemble("triage-check", FIXTURE_ROOT, TRIAGE)
    assert len(base.digest) == len(base.rules_digest) == 64
    again = assemble("triage-check", FIXTURE_ROOT, TRIAGE)
    assert again == base
    # An input moves the digest and leaves the rules digest.
    moved = assemble("triage-check", FIXTURE_ROOT, {**TRIAGE, "hit": TRIAGE["hit"] + "!"})
    assert moved.digest != base.digest and moved.rules_digest == base.rules_digest
    # A cited section moves both.
    cited = _root_with(tmp_path / "a", _fixture_rules().replace("fixture paper", "fixture work"))
    changed = assemble("triage-check", cited, TRIAGE)
    assert changed.digest != base.digest and changed.rules_digest != base.rules_digest
    # An uncited section moves neither.
    uncited = _root_with(
        tmp_path / "b", _fixture_rules().replace("changing it moves", "editing it moves")
    )
    same = assemble("triage-check", uncited, TRIAGE)
    assert same.digest == base.digest and same.rules_digest == base.rules_digest
    # The schema moves the digest and leaves the rules digest.
    copy = tmp_path / "workflow"
    shutil.copytree(roles.WORKFLOW, copy)
    path = copy / "schemas" / "triage.answer.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    schema["properties"]["why"]["maxLength"] = 7
    path.write_text(json.dumps(schema), encoding="utf-8")
    monkeypatch.setattr(roles, "WORKFLOW", copy)
    other = assemble("triage-check", FIXTURE_ROOT, TRIAGE)
    assert other.digest != base.digest and other.rules_digest == base.rules_digest


def test_the_digests_are_the_documented_hashes() -> None:
    got = assemble("extract", FIXTURE_ROOT, INPUTS["extract"])
    canonical = json.dumps(got.schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    expected = hashlib.sha256(f"{got.system}\0{got.user}\0{canonical}".encode()).hexdigest()
    assert got.digest == expected
    rules = _fixture_rules()
    sections = [
        _between(rules, "## Principles", "## Sources"),
        _between(rules, "## Findings", "## Attribution and approval"),
        _between(rules, "## Triage", "## Findings"),
        _between(rules, "## Attribution and approval", "## Synthesis"),
    ]
    by_cite = {"Principles": 0, "Triage": 2, "Findings": 1, "Attribution and approval": 3}
    joined = "".join(sections[by_cite[cite]] for cite in _cites("extract"))
    assert got.rules_digest == hashlib.sha256(joined.encode()).hexdigest()


@pytest.mark.parametrize("role", ROLES)
def test_every_packaged_role_assembles_against_the_atlas_rules(role: str) -> None:
    root = Path(os.environ["CHD_ATLAS_ROOT"])
    got = assemble(role, root, INPUTS[role])
    rules = (root / "curator" / "curator-rules.md").read_text(encoding="utf-8")
    blocks = re.findall(r"--- rules: (.+?) ---\n(.*?)\n--- end rules: \1 ---", got.system, re.S)
    assert [cite for cite, _ in blocks] == _cites(role)
    for cite, section in blocks:
        assert section.startswith("#") and section.split("\n", 1)[0].lstrip("# ") == cite
        assert section in rules  # the atlas's own bytes
    if role.startswith("triage"):
        assert "Triage" in [cite for cite, _ in blocks]


UNREADABLE_PAPER = (
    "A paper whose abstract is missing or whose full text you cannot reach "
    "is not excluded for that."
)


@pytest.mark.parametrize("role", ["triage-screen", "triage-check"])
def test_the_triage_input_holds_the_reason_table_and_the_unreadable_paper_rule(role: str) -> None:
    """R-SWA-40: the triage roles cite ``## Triage`` and rely on it to carry the reason table
    and the rule for a paper that cannot be read (both left curator's triage skill). Assembled
    against ``$CHD_ATLAS_ROOT``, so this stays red until the atlas's house rules carry them."""
    got = assemble(role, Path(os.environ["CHD_ATLAS_ROOT"]), INPUTS[role])
    reasons = [r for r in _schema("triage")["properties"]["reason"]["enum"] if r != "none"]
    lines = got.system.split("\n")
    missing = [r for r in reasons if not any(ln.startswith(f"| `{r}` |") for ln in lines)]
    assert missing == [], f"no reason-table row in the triage input for {missing}"
    assert UNREADABLE_PAPER in " ".join(got.system.split())


def test_python_dash_m_runs_the_cli() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "chd_curator", "--help"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert "check-batch" in done.stdout


# ---- the answer schemas -------------------------------------------------------------------


def _schema(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(
        (roles.WORKFLOW / "schemas" / f"{name}.answer.json").read_text(encoding="utf-8")
    )
    return loaded


def _yaml(path: Path) -> Any:
    return YAML(typ="safe").load(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", ["triage", "reader", "judge"])
def test_an_answer_schema_is_a_valid_closed_object_schema(name: str) -> None:
    schema = _schema(name)
    Draft202012Validator.check_schema(schema)
    assert schema["type"] == "object" and schema["additionalProperties"] is False
    assert sorted(schema["required"]) == sorted(schema["properties"])


def test_the_triage_reasons_are_the_atlas_reasons_less_two() -> None:
    atlas = json.loads(
        Path(
            os.environ["CHD_ATLAS_ROOT"], "schemas", "gene_literature_file.schema.json"
        ).read_text()
    )
    reasons = set(atlas["$defs"]["ExclusionReason"]["enum"])
    allowed = {"none"} | (reasons - {"same_data_as", "full_text_not_accessible"})
    schema = _schema("triage")
    assert set(schema["properties"]["reason"]["enum"]) == allowed
    assert set(schema["properties"]["decision"]["enum"]) == {"included", "excluded"}
    assert sorted(schema["required"]) == ["decision", "pmid", "reason", "why"]


def test_the_triage_schema_accepts_an_answer_and_refuses_what_is_not_one() -> None:
    validator = Draft202012Validator(_schema("triage"))
    good = {"pmid": "PMID:91000001", "decision": "excluded", "reason": "not_chd", "why": "AF only"}
    assert validator.is_valid(good)
    assert validator.is_valid({**good, "decision": "included", "reason": "none"})
    for bad in (
        {**good, "reason": "same_data_as"},
        {**good, "reason": "full_text_not_accessible"},
        {**good, "decision": "maybe"},
        {**good, "pmid": "91000001"},
        {**good, "extra": 1},
        {k: v for k, v in good.items() if k != "why"},
        {**good, "why": ""},
    ):
        assert not validator.is_valid(bad), bad


def _reader_answer(batch: str) -> dict[str, Any]:
    stem = RUN / "extract" / f"batch-{batch}"
    return {
        "findings": _yaml(Path(f"{stem}.findings.yaml"))["findings"],
        "evidence": _yaml(Path(f"{stem}.evidence.yaml")),
        "papers": json.loads(Path(f"{stem}.papers.json").read_text()),
        "report": Path(f"{stem}.report.md").read_text(),
    }


@pytest.mark.parametrize("batch", ["01", "02"])
def test_the_reader_schema_accepts_the_phase_two_files_and_refuses_a_broken_one(batch: str) -> None:
    validator = Draft202012Validator(_schema("reader"))
    answer = _reader_answer(batch)
    assert validator.is_valid(answer)
    # Round trip through JSON, which is how a backend delivers it.
    assert validator.is_valid(json.loads(json.dumps(answer, default=str)))
    assert not validator.is_valid({k: v for k, v in answer.items() if k != "report"})
    assert not validator.is_valid({**answer, "extra": 1})
    assert not validator.is_valid({**answer, "findings": [{"summary": "no id"}]})
    assert not validator.is_valid({**answer, "evidence": {"not-an-id": []}})
    quote = {"field": "design", "quote": "q", "where": "w"}
    assert not validator.is_valid({**answer, "evidence": {"CHDA:LIT:0901001": [{"field": "x"}]}})
    assert validator.is_valid({**answer, "evidence": {"CHDA:LIT:0901001": [quote]}})
    excluded = [{"pmid": "PMID:91000002", "exclude": {"reason": "other", "note": "an erratum"}}]
    assert validator.is_valid({**answer, "papers": excluded})
    assert not validator.is_valid({**answer, "papers": [{"pmid": "PMID:91000002"}]})
    assert not validator.is_valid(
        {**answer, "papers": [{"pmid": "PMID:91000002", "study_type": None, "reading": ""}]}
    )


def test_the_judge_schema_accepts_the_phase_two_files_and_refuses_a_broken_one() -> None:
    validator = Draft202012Validator(_schema("judge"))
    answer = {
        "findings": _yaml(JUDGE / "judging" / "judge-01.findings.yaml")["findings"],
        "decisions": _yaml(JUDGE / "judge" / "judge-01.decisions.yaml"),
    }
    assert answer["decisions"] and validator.is_valid(answer)
    first = next(iter(answer["decisions"].values()))[0]
    assert not validator.is_valid(
        {**answer, "decisions": {"CHDA:LIT:0009003": [{**first, "decision": "both"}]}}
    )
    assert not validator.is_valid(
        {
            **answer,
            "decisions": {"CHDA:LIT:0009003": [{k: v for k, v in first.items() if k != "rule"}]},
        }
    )
    assert not validator.is_valid({"findings": answer["findings"]})


# ---- a findings answer shows the atlas's Finding ------------------------------------------
#
# With only ``id`` shown for a finding, a live reader guessed ``pmid`` for ``publication``,
# ``locator`` for ``locators`` and ``sanger_sequencing`` for a method, and all three attempts
# were refused by check-batch (2026-12-02). The readers' and the judge's answer schemas now carry
# the atlas's own ``Finding``, read from the checkout.

FINDING_ROLES = ("extract", "blind-read", "judge")
_REF = re.compile(r'"\$ref":"#/\$defs/([A-Za-z0-9_]+)"')


def _atlas_literature_schema() -> dict[str, Any]:
    path = Path(os.environ["CHD_ATLAS_ROOT"], "schemas", "gene_literature_file.schema.json")
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


@pytest.mark.parametrize("role", FINDING_ROLES)
def test_a_findings_answer_shows_the_atlas_finding_and_only_what_it_reaches(role: str) -> None:
    got = assemble(role, Path(os.environ["CHD_ATLAS_ROOT"]), INPUTS[role])
    defs = _atlas_literature_schema()["$defs"]
    copied = got.schema["$defs"]
    assert got.schema["properties"]["findings"]["items"] == {"$ref": "#/$defs/Finding"}
    assert copied["Finding"] == defs["Finding"]
    assert {name: defs[name] for name in copied} == copied  # the atlas's own definitions
    assert set(_REF.findall(roles.canonical(got.schema))) <= set(copied)  # every ref resolves
    assert "Synthesis" in defs and "Synthesis" not in copied  # nothing Finding does not reach
    Draft202012Validator.check_schema(got.schema)
    for word in ('"publication"', '"locators"', '"syndromic"', '"targeted_sequencing"'):
        assert word in got.system


@pytest.mark.parametrize("batch", ["01", "02"])
def test_the_assembled_reader_schema_takes_the_phase_two_files_and_refuses_guessed_fields(
    batch: str,
) -> None:
    schema = assemble("blind-read", Path(os.environ["CHD_ATLAS_ROOT"]), READER).schema
    validator = Draft202012Validator(schema)
    answer = json.loads(json.dumps(_reader_answer(batch), default=str))
    assert validator.is_valid(answer)
    first = answer["findings"][0]
    renamed = {k: v for k, v in first.items() if k not in ("publication", "locators")}
    for bad in (
        {**renamed, "pmid": first["publication"], "locator": "Abstract"},
        {**first, "methods": ["sanger_sequencing"]},
        {k: v for k, v in first.items() if k != "syndromic"},
    ):
        assert not validator.is_valid({**answer, "findings": [bad]}), bad


def test_the_assembled_judge_schema_takes_the_phase_two_files_and_refuses_a_guessed_method() -> (
    None
):
    schema = assemble("judge", Path(os.environ["CHD_ATLAS_ROOT"]), INPUTS["judge"]).schema
    validator = Draft202012Validator(schema)
    answer = {
        "findings": _yaml(JUDGE / "judging" / "judge-01.findings.yaml")["findings"],
        "decisions": _yaml(JUDGE / "judge" / "judge-01.decisions.yaml"),
    }
    answer = json.loads(json.dumps(answer, default=str))
    assert validator.is_valid(answer)
    guessed = {**answer["findings"][0], "methods": ["sanger_sequencing"]}
    assert not validator.is_valid({**answer, "findings": [guessed]})


@pytest.mark.parametrize("role", ["triage-screen", "triage-check"])
def test_a_triage_answer_schema_is_left_as_packaged(role: str, tmp_path: Path) -> None:
    root = _root_with(tmp_path, _fixture_rules())  # a checkout with no schemas/ at all
    assert assemble(role, root, INPUTS[role]).schema == _schema("triage")


def test_a_checkout_whose_finding_cannot_be_copied_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RoleError, match="gene_literature_file.schema.json"):
        assemble("extract", _root_with(tmp_path / "none", _fixture_rules()), READER)
    defs = _atlas_literature_schema()["$defs"]
    finding = defs["Finding"]
    outside = {**finding, "properties": {**finding["properties"], "x": {"$ref": "other.json#/A"}}}
    cases = {
        r"no \$defs\.Finding": {k: v for k, v in defs.items() if k != "Finding"},
        r"\$defs\.Carriers is referenced but not defined": {
            k: v for k, v in defs.items() if k != "Carriers"
        },
        r"a \$ref outside \$defs": {**defs, "Finding": outside},
    }
    for n, (message, broken) in enumerate(cases.items()):
        root = _root_with(tmp_path / str(n), _fixture_rules())
        (root / "schemas").mkdir()
        (root / "schemas" / "gene_literature_file.schema.json").write_text(
            json.dumps({"$defs": broken}), encoding="utf-8"
        )
        with pytest.raises(RoleError, match=message):
            assemble("judge", root, INPUTS["judge"])


# ---- a reader's papers are held to the atlas's study types and exclusion reasons ---------
#
# Left a free string, a live reader wrote the finding design ``cohort_screen`` as a paper's
# study type, and merge stopped the run (TBX20, 2026-12-02).


def _atlas_enum(schema_name: str, definition: str) -> list[str]:
    path = Path(os.environ["CHD_ATLAS_ROOT"], "schemas", f"{schema_name}.schema.json")
    values: list[str] = json.loads(path.read_text(encoding="utf-8"))["$defs"][definition]["enum"]
    return values


@pytest.mark.parametrize("role", ["extract", "blind-read"])
def test_a_reader_answer_holds_papers_to_the_atlas_study_types_and_reasons(role: str) -> None:
    got = assemble(role, Path(os.environ["CHD_ATLAS_ROOT"]), READER)
    study_types = _atlas_enum("publication_file", "StudyType")
    reasons = _atlas_enum("gene_literature_file", "ExclusionReason")
    assert "cohort_screen" not in study_types
    read, excluded = got.schema["properties"]["papers"]["items"]["anyOf"]
    assert read["properties"]["study_type"] == {"enum": [*study_types, None]}
    assert excluded["properties"]["exclude"]["properties"]["reason"] == {"enum": reasons}
    validator = Draft202012Validator(got.schema)
    answer: dict[str, Any] = {"findings": [], "evidence": {}, "report": ""}
    good = {"pmid": "PMID:91000001", "study_type": study_types[0], "reading": "r"}
    gone = {"pmid": "PMID:91000001", "exclude": {"reason": reasons[0], "note": "n"}}
    for paper in (good, {**good, "study_type": None}, gone):
        assert validator.is_valid({**answer, "papers": [paper]}), paper
    for paper in (
        {**good, "study_type": "cohort_screen"},  # a finding design, as the live reader wrote
        {**gone, "exclude": {"reason": "not_a_reason", "note": "n"}},
    ):
        assert not validator.is_valid({**answer, "papers": [paper]}), paper
    assert '"cohort_sequencing"' in got.system and '"no_finding_in_gene"' in got.system


def test_a_checkout_without_the_paper_lists_is_refused_for_a_reader_only(tmp_path: Path) -> None:
    root = _root_with(tmp_path, _fixture_rules())
    (root / "schemas").mkdir()
    atlas_schemas = Path(os.environ["CHD_ATLAS_ROOT"], "schemas")
    shutil.copy(atlas_schemas / "gene_literature_file.schema.json", root / "schemas")
    with pytest.raises(RoleError, match=r"publication_file\.schema\.json"):
        assemble("extract", root, READER)
    assemble("judge", root, INPUTS["judge"])  # the judge writes no papers
    (root / "schemas" / "publication_file.schema.json").write_text(
        json.dumps({"$defs": {}}), encoding="utf-8"
    )
    with pytest.raises(RoleError, match=r"no \$defs\.StudyType\.enum"):
        assemble("blind-read", root, READER)
    (root / "schemas" / "publication_file.schema.json").write_text(
        json.dumps({"$defs": {"StudyType": {"enum": []}}}), encoding="utf-8"
    )
    with pytest.raises(RoleError, match="StudyType.enum is not a list of strings"):
        assemble("extract", root, READER)


def test_an_answer_schema_without_the_parts_assemble_fills_is_refused() -> None:
    root = Path(os.environ["CHD_ATLAS_ROOT"])
    with pytest.raises(RoleError, match="no `findings` array"):
        roles.finding_answer_schema({"properties": {}}, root)
    with pytest.raises(RoleError, match="no read and excluded `papers` branches"):
        roles.reader_paper_schema({"properties": {"papers": {"items": {"anyOf": []}}}}, root)


# ---- the skills point at the role files ---------------------------------------------------

POINTS_AT = {
    "literature-triage": ("triage-check", "triage-screen"),
    "literature-extract": ("extract",),
    "literature-verify": ("blind-read", "judge"),
}


@pytest.mark.parametrize("skill", POINTS_AT)
def test_each_skill_points_at_its_role_file_and_restates_no_rule(skill: str) -> None:
    text = (REPO / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    for role in POINTS_AT[skill]:
        assert (roles.WORKFLOW / "roles" / f"{role}.md").is_file()
        assert f"`src/chd_curator/workflow/roles/{role}.md`" in " ".join(text.split())
    rules = Path(os.environ["CHD_ATLAS_ROOT"], "curator", "curator-rules.md")
    assert restated(text, rules.read_text(encoding="utf-8")) == []
    assert restated(text, _fixture_rules()) == []
    # The detector can fail: a rule sentence pasted into the skill is found.
    pasted = text + "\nExclude only for a reason the abstract shows, and when unsure, include it.\n"
    assert (
        restated(
            pasted, "x Exclude only for a reason the abstract shows, and when unsure, include it. y"
        )
        != []
    )


def test_every_role_is_pointed_at_by_a_skill() -> None:
    assert sorted(r for roles_ in POINTS_AT.values() for r in roles_) == sorted(ROLES)


# ---- fix round 1: ids, manifests, one-sided judge rows, backfill ---------------------------


def _task(role: str) -> str:
    text = (roles.WORKFLOW / "roles" / f"{role}.md").read_text(encoding="utf-8")
    return text.split("## Task\n", 1)[1].split("\n## Inputs", 1)[0]


# role -> (the pass `check._DEFERRED` keys it under, batch number the role is asked to use)
LOCAL_ID_PASS = {"extract": "extract", "blind-read": "verify", "judge": "judge"}


@pytest.mark.parametrize("role", LOCAL_ID_PASS)
def test_a_role_states_the_local_id_form_check_enforces_for_its_pass(role: str) -> None:
    from chd_curator import assemble as assemble_module
    from chd_curator import check

    kind = check._DEFERRED[LOCAL_ID_PASS[role]][0]
    task = _task(role)
    stated = re.findall(r"`CHDA:LIT:(0[0-9])NNnnn`", task)
    assert stated == [f"0{kind}"]
    assert f"CHDA:LIT:0{kind}NNnnn" in task
    sample = f"CHDA:LIT:0{kind}03001"  # batch 03, first finding, as the role says to write it
    found = check._LOCAL_ID.fullmatch(sample)
    assert found is not None and found.group(1) == kind and found.group(2) == "03"
    if role == "judge":
        assert assemble_module.LOCAL_ID.fullmatch(sample)  # assemble's own form, 07 only
        blind = check._LOCAL_ID.fullmatch("CHDA:LIT:08" + "03001")
        assert blind is not None and blind.group(1) == check._DEFERRED["verify"][0]
        assert "whose id begins `CHDA:LIT:08`" in " ".join(task.split())


def test_the_roles_name_the_title_lines_the_manifests_print() -> None:
    import inspect

    from chd_curator import batch, compare

    assert "# Batch {batch.id} of run" in inspect.getsource(batch._manifest)
    assert "# Judging batch {batch.id} of run" in inspect.getsource(compare._manifest)
    for role in ("extract", "blind-read"):
        assert "`# Batch NN of run ...`" in _task(role)
    assert "`# Judging batch NN of run ...`" in _task("judge")


@pytest.mark.parametrize("role", ["extract", "blind-read", "judge"])
def test_the_readers_and_the_judge_are_told_which_line_names_the_frame(role: str) -> None:
    """The label the role file names is the one the manifests print."""
    line, _ = Frame("HGNC:1", "G", "NM_1.3", "NP_1.2", "-").manifest_lines()
    label, names = line.split(": ", 1)
    assert names == "transcript NM_1.3, protein NP_1.2"
    flat = " ".join(_task(role).split())
    assert f"The manifest's `{label}:` line" in flat and "version included" in flat
    assert "the transcript frame a command prints" not in flat


@pytest.mark.parametrize("role", ["extract", "blind-read", "judge"])
def test_the_readers_and_the_judge_are_told_how_a_text_is_marked(role: str) -> None:
    flat = " ".join(_task(role).split())
    assert "under a `--- file: <path> ---` marker" in flat
    assert "`text path`, `abstract path`, `supplement`" in flat


def test_the_judge_task_describes_the_three_kinds_of_item_the_manifest_prints() -> None:
    from chd_curator import compare

    source = __import__("inspect").getsource(compare._manifest)
    flat = " ".join(_task("judge").split())
    for heading in ("(blind pass ", "(first pass only)", "(blind pass only)"):
        assert heading in source and heading in flat
    assert "`field` set to `finding`" in flat and "`decision`:" in flat


def _row(decision: str, value: str, first: str = "not reported", second: str = "reported") -> Any:
    return {
        "field": "finding",
        "first": first,
        "second": second,
        "decision": decision,
        "value": value,
        "quote": "q",
        "where": "w",
        "rule": "r",
    }


def test_the_judge_schema_accepts_the_one_sided_rows_the_loaders_read() -> None:
    validator = Draft202012Validator(_schema("judge"))
    adopted = _row("second", "CHDA:LIT:0701001")
    refused = _row("neither", "")
    blank = _row("first", "", first="", second="")
    for row in (adopted, refused, blank):
        assert validator.is_valid({"findings": [], "decisions": {"CHDA:LIT:0801003": [row]}}), row
    # The fixture's own row of this kind (the one assemble reads) is the adopted shape.
    fixture = _yaml(JUDGE / "judge" / "judge-01.decisions.yaml")["CHDA:LIT:0801003"][0]
    assert fixture["field"] == "finding" and fixture["decision"] == "second"
    assert validator.is_valid({"findings": [], "decisions": {"CHDA:LIT:0801003": [fixture]}})


def test_the_judge_rows_load_through_the_run_loader(tmp_path: Path) -> None:
    from chd_curator.run import RunPaths, load_judge

    paths = RunPaths(tmp_path, "TBX5", "r1")
    paths.judge.mkdir(parents=True)
    rows = {
        "CHDA:LIT:0801003": [_row("neither", "")],
        "CHDA:LIT:0801004": [_row("first", "", "", "")],
    }
    (paths.judge / "judge-01.decisions.yaml").write_text(json.dumps(rows), encoding="utf-8")
    assert Draft202012Validator(_schema("judge")).is_valid({"findings": [], "decisions": rows})
    loaded = load_judge(paths)
    assert sorted(loaded) == sorted(rows) and loaded["CHDA:LIT:0801003"][0].value == ""


def test_a_backfill_call_uses_the_backfill_schema_and_only_a_reader_has_one() -> None:
    new = assemble("extract", FIXTURE_ROOT, READER)
    back = assemble("extract", FIXTURE_ROOT, READER, mode="backfill")
    # A backfill answer holds fields, not findings, so its schema is the packaged one.
    assert back.schema == _schema("reader-backfill")
    assert new.schema["properties"]["findings"]["items"] == {"$ref": "#/$defs/Finding"}
    assert new.digest != back.digest and new.rules_digest == back.rules_digest
    assert assemble("blind-read", FIXTURE_ROOT, READER, mode="backfill").schema == back.schema
    for role in ("triage-check", "triage-screen"):
        with pytest.raises(RoleError, match="backfill_schema"):
            assemble(role, FIXTURE_ROOT, INPUTS[role], mode="backfill")
    with pytest.raises(RoleError, match="mode"):
        assemble("extract", FIXTURE_ROOT, READER, mode="reread")


def test_the_backfill_schema_accepts_what_the_backfill_loader_reads(tmp_path: Path) -> None:
    from chd_curator.run import load_backfill_pass

    validator = Draft202012Validator(_schema("reader-backfill"))
    quote = {"field": "phenotypes", "quote": "q", "where": "Table 1"}
    answer = {
        "findings": {
            "CHDA:LIT:0000001": {"phenotypes": ["HP:0001631"], "lesion_groups": ["septal"]}
        },
        "evidence": {"CHDA:LIT:0000001": [quote]},
        "report": "nothing else",
    }
    assert validator.is_valid(answer)
    path = tmp_path / "batch-01.findings.yaml"
    path.write_text(json.dumps({"findings": answer["findings"]}), encoding="utf-8")
    assert load_backfill_pass(path) == answer["findings"]
    assert validator.is_valid({**answer, "findings": {}})  # a batch with nothing to fill
    for bad in (
        {**answer, "findings": [{"id": "CHDA:LIT:0000001"}]},
        {**answer, "findings": {"CHDA:LIT:0000001": {}}},
        {**answer, "findings": {"local": {"phenotypes": []}}},
        {**answer, "papers": []},
        {k: v for k, v in answer.items() if k != "evidence"},
    ):
        assert not validator.is_valid(bad), bad
    assert not Draft202012Validator(_schema("reader")).is_valid(answer)  # the shapes do differ


def test_the_blind_reader_is_never_pointed_at_another_readers_answer() -> None:
    flat = " ".join(_task("blind-read").split())
    assert "you are never given another reader's answer" in flat
    assert "findings as curated" in flat and "as the record" in flat
    assert "extract pass" not in flat and "first pass" not in flat


def test_a_backfill_judge_call_uses_the_normal_judge_schema() -> None:
    new = assemble("judge", FIXTURE_ROOT, INPUTS["judge"])
    back = assemble("judge", FIXTURE_ROOT, INPUTS["judge"], mode="backfill")
    assert back.schema == new.schema  # the judge writes whole findings in both modes
    assert back.schema["properties"]["findings"]["items"] == {"$ref": "#/$defs/Finding"}

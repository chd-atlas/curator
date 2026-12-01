"""The plugin's sentences, held to the code and schemas they describe.

The four skills are plain Markdown that tells an agent which commands to run, which options
they take, which validator codes catch which mistake and which vocabulary values a record may
hold. Nothing executes them, so a misspelt option or a code that does not exist would pass
every other test and mislead the next agent. They were moved here from the atlas
(b4c8191, ``tests/test_curator_plugin.py``); this is that file's skills half, and the half
about ``curator-rules.md`` stays in the atlas.

curator never imports ``chd_atlas``. Every name below is read at test time from curator's own
typer app, from the atlas's exported JSON Schemas under ``$CHD_ATLAS_ROOT/schemas/``, or from
the rules file in the atlas checkout. Two deliberate literals are the contract under test:
the design -> StudyType table and ``ATLAS_COMMANDS`` (which atlas commands the files may name).
``tests/test_contract.py`` runs the atlas's own models over the same examples.
"""

from __future__ import annotations

import json
import os
import re
import textwrap
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import typer
from jsonschema import Draft202012Validator
from ruamel.yaml import YAML

from chd_curator.atlas import plain
from chd_curator.cli import app

REPO = Path(__file__).resolve().parent.parent
SKILLS = (
    "literature-search",
    "literature-triage",
    "literature-extract",
    "literature-verify",
    "gene-synthesis",
)
SKILL_FILES = [REPO / "skills" / name / "SKILL.md" for name in SKILLS]
README = REPO / "README.md"
# The skills and the README are curator's; the rules file is read from the atlas checkout.
CURATOR_FILES = [*SKILL_FILES, README]


def _atlas_root() -> Path:
    return Path(os.environ["CHD_ATLAS_ROOT"])


def _rules() -> Path:
    return _atlas_root() / "curator" / "curator-rules.md"


# The atlas commands the files may name: a literal, because it is the contract under test.
# `tests/test_contract.py` runs the atlas's real --help against it.
ATLAS_COMMANDS: dict[str, set[str]] = {
    "validate": set(),
    "literature target": set(),
    "literature frame": {"--root"},
    "literature questions": {"--root"},
    "literature apply-review": {"--decisions", "--by", "--on", "--root"},
    "literature review": {
        "--approve",
        "--approve-synthesis",
        "--digest",
        "--by",
        "--on",
        "--allow-unverified",
        "--against",
        "--pending-review",
        "--note",
        "--settled-by",
        "--root",
    },
}

# The contract: the mapping `literature-extract` tells an agent to apply.
DESIGN_TO_STUDY_TYPE = [
    ("case_report", "case_report"),
    ("family_segregation", "family_linkage"),
    ("cohort_screen", "cohort_sequencing"),
    ("rare_variant_association with control_cohort", "case_control"),
    ("rare_variant_association with mutation_model and exome", "trio_wes"),
    ("rare_variant_association with mutation_model and genome", "trio_wgs"),
    (
        "rare_variant_association with mutation_model and any other method",
        "ask the curator; no StudyType is guessed",
    ),
    ("common_variant_association with genotyping_array", "gwas"),
    ("common_variant_association otherwise", "candidate_variant"),
]

# Options a file may name that belong to no curator or pinned atlas command.
# `--marketplace` is Claude Code's, named once in the README. The next four are the packaged
# serve-and-ask.sh script's and llama-server's (README, "Running a local model beside ask").
# `--clear` is uv's: the install `check-setup --fix` runs (README, "Checking a setup").
OTHER_OPTIONS = {
    "--plugin-dir", "--marketplace", "--model-file", "--server-args", "--load-mode", "--reasoning",
    "--clear",
}  # fmt: skip

# The burden mirror's count units. The atlas exports no enum for them (the column is a plain
# string in schemas/tables/burden.v1.json), so they are a literal; a Finding refuses them.
BURDEN_COUNT_UNITS = {"individuals", "alleles", "de_novo_mutations"}


# A skill is one page an agent reads in full. The ceiling is 120 lines (the atlas plan of
# 2026-11-02); `literature-extract` measured 210 after the variants, `unclear` and
# placement-ruling steps (C0 tasks 16-19) and is held to that length.
LINE_LIMIT = {"literature-extract": 210}
DEFAULT_LINE_LIMIT = 120


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _all_files() -> list[Path]:
    return [*CURATOR_FILES, _rules()]


def _commands() -> dict[str, Any]:
    # typer vendors click, so the command objects are duck-typed here.
    group = typer.main.get_command(app)
    return dict(group.commands)  # type: ignore[attr-defined]


def _options(command: Any) -> set[str]:
    found = {opt for param in command.params for opt in getattr(param, "opts", [])}
    for sub in getattr(
        command, "commands", {}
    ).values():  # a group (`qualify`) has its subcommands'
        found |= _options(sub)
    return found


def _schema(name: str) -> dict[str, Any]:
    path = _atlas_root() / "schemas" / f"{name}.schema.json"
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _defs() -> dict[str, Any]:
    defs: dict[str, Any] = {}
    for name in ("gene_literature_file", "publication_file"):
        defs.update(_schema(name)["$defs"])
    return defs


def _enum_values() -> dict[str, set[str]]:
    return {name: set(d["enum"]) for name, d in _defs().items() if "enum" in d}


def _all_enum_values() -> set[str]:
    return set().union(*_enum_values().values())


def _model_fields() -> set[str]:
    defs = _defs()
    fields: set[str] = set()
    for name in (
        "Finding",
        "Search",
        "TriageEntry",
        "Carriers",
        "Publication",
        "InTextLocator",
        "SupplementaryLocator",
        "Synthesis",
        "SynthesisSentence",
        "Variant",
        "ReportedNames",
        "Normalisation",
        "Unclear",
    ):
        fields |= set(defs[name]["properties"])
    return fields | {"findings", "triage", "searches", "gene", "synthesis", "normalisations"}


def _option_names() -> set[str]:
    """Parameter names of curator's commands and of the pinned atlas options."""
    names = {param.name for cmd in _commands().values() for param in cmd.params if param.name}
    pinned = set().union(*ATLAS_COMMANDS.values())
    return names | {option.removeprefix("--").replace("-", "_") for option in pinned}


def _command_lines(text: str, prefix: str) -> Iterator[str]:
    """Lines naming ``prefix``; backslash continuations are joined."""
    joined = re.sub(r"\\\n\s*", " ", text)
    for line in joined.splitlines():
        if prefix in line:
            yield line


def _fenced_yaml(text: str) -> list[Any]:
    # Fences inside a numbered step are indented; dedent before parsing.
    blocks = re.findall(r"^[ ]*```yaml\n(.*?)^[ ]*```", text, flags=re.S | re.M)
    return [YAML(typ="safe").load(textwrap.dedent(block)) for block in blocks]


def _walk(node: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key), value
            if str(key) != "unclear":  # its reason and settler are checked as an `Unclear`
                yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def skill_examples() -> tuple[list[Any], list[Any]]:
    """``(findings, triage entries)`` from the skills' YAML examples, as plain data."""
    findings: list[Any] = []
    triage: list[Any] = []
    for path in SKILL_FILES:
        for block in _fenced_yaml(_text(path)):
            if isinstance(block, dict) and "findings" in block:
                findings += plain(block["findings"])
            if isinstance(block, list):
                for record in block:
                    if "pmid" in record:
                        triage.append(plain(record))
                    if "publication" in record:
                        findings.append(plain(record))
    return findings, triage


def test_the_marketplace_and_the_plugin_are_named_curator() -> None:
    plugin = json.loads(_text(REPO / ".claude-plugin" / "plugin.json"))
    market = json.loads(_text(REPO / ".claude-plugin" / "marketplace.json"))
    version = tomllib.loads(_text(REPO / "pyproject.toml"))["project"]["version"]
    assert plugin["name"] == "curator"
    assert plugin["license"] == "Apache-2.0"
    assert plugin["version"] == version
    assert plugin["description"].strip()
    assert market["name"] == "curator"
    assert market["owner"] == {"name": "chd-atlas"}
    assert [(p["name"], p["source"]) for p in market["plugins"]] == [("curator", "./")]
    assert market["plugins"][0]["description"].strip()


def test_the_plugin_ships_exactly_these_skills() -> None:
    found = sorted(p.parent.name for p in (REPO / "skills").glob("*/SKILL.md"))
    assert found == sorted(SKILLS)
    assert all(path.is_file() for path in CURATOR_FILES)
    assert _rules().is_file()


@pytest.mark.parametrize("path", SKILL_FILES, ids=SKILLS)
def test_a_skill_has_its_frontmatter_its_sections_and_its_hand_offs(path: Path) -> None:
    text = _text(path)
    match = re.match(r"---\nname: (\S+)\ndescription: (.+)\n---\n", text)
    assert match is not None, "frontmatter must be exactly `name` then `description`"
    assert match.group(1) == path.parent.name
    assert match.group(2).startswith("Use when ")
    for heading in ("## Inputs", "## Steps", "## Done when", "## Never"):
        assert len(re.findall(rf"^{heading}$", text, flags=re.M)) == 1, heading
    assert len(text.splitlines()) <= LINE_LIMIT.get(path.parent.name, DEFAULT_LINE_LIMIT)
    assert "the atlas checkout's `curator/curator-rules.md`" in text
    # Every skill ends by validating and handing the work to the human, in the atlas.
    tail = text[text.rindex("## Done when") :]
    assert ".venv/bin/chd-atlas validate" in tail
    assert ".venv/bin/chd-atlas literature review <SYMBOL>" in tail


def test_every_curator_command_and_option_the_files_name_exists() -> None:
    commands = _commands()
    assert set(commands) == {
        "search",
        "abstracts",
        "add-publication",
        "diff",
        "normalise",
        "synthesis",
        "texts",
        "quotes",
        "batch",
        "merge",
        "compare",
        "assemble",
        "check-batch",
        "review-page",
        "review-decisions",
        "archive-page",
        "archive-decisions",
        "archive-state",
        "agreement",
        "archive-redact",
        "check-site",
        "ask",
        "read-requests",
        "triage-requests",
        "triage-combine",
        "triage-apply",
        "scratch-root",
        "export-state",
        "base",
        "package",
        "integrate",
        "job-script",
        "report",
        "site-init",
        "check-setup",
        "qualify",
    }
    allowed = set().union(*(_options(c) for c in commands.values()))
    allowed |= set().union(*ATLAS_COMMANDS.values()) | OTHER_OPTIONS
    named: set[str] = set()
    assert {*SKILL_FILES, README, _rules()} == set(_all_files())  # the rules file is read too
    for path in _all_files():
        text = _text(path)
        for line in _command_lines(text, "chd-curator "):
            for form in re.finditer(r"chd-curator (\S+)", line):
                name = form.group(1).strip("`.,;:)")
                assert name in commands, f"{path.name}: no command `chd-curator {name}`"
                named.add(name)
                rest = line.split(form.group(0), 1)[1]
                for option in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", rest):
                    if option in OTHER_OPTIONS | set().union(*ATLAS_COMMANDS.values()):
                        continue
                    assert option in _options(commands[name]), f"{path.name}: `{name}` {option}"
        for option in re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", text):
            assert option in allowed, f"{path.name}: {option}"
    # Each command a curator runs is taught somewhere, so a removed one is noticed.
    assert named == set(commands)


def test_every_atlas_command_the_files_name_is_pinned() -> None:
    named: set[str] = set()
    # The rules file is the atlas's and names `chd-atlas literature search` (line 26 when
    # measured), which is not in ATLAS_COMMANDS, so only curator's files are pinned here.
    # `test_every_curator_command_and_option_the_files_name_exists` reads the rules file too.
    for path in CURATOR_FILES:
        for line in _command_lines(_text(path), "chd-atlas "):
            for form in re.finditer(r"chd-atlas (?:literature )?([a-z][a-z-]*)", line):
                name = form.group(0).removeprefix("chd-atlas ")
                assert name in ATLAS_COMMANDS, f"{path.name}: unpinned `chd-atlas {name}`"
                named.add(name)
                rest = line.split(form.group(0), 1)[1]
                for option in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", rest):
                    assert option in ATLAS_COMMANDS[name] | OTHER_OPTIONS, (
                        f"{path.name}: `{name}` {option}"
                    )
    assert named == set(ATLAS_COMMANDS)


def test_every_code_the_skills_name_is_one_the_rules_cite() -> None:
    cited = set(re.findall(r"\b([A-Z]{2,6}\d{3})\b", _text(_rules())))
    assert {"LIT002", "LIT015"} <= cited, "the rules file cites no codes, so the check is vacuous"
    named: set[str] = set()
    for path in SKILL_FILES:
        for code in re.findall(r"\b([A-Z]{2,6}\d{3})\b", _text(path)):
            assert code in cited, f"{path.name}: {code} is not cited in curator-rules.md"
            named.add(code)
    assert named, "no skill names a code, so the check is vacuous"


def test_the_yaml_examples_hold_real_vocabulary_and_validate_against_the_schema() -> None:
    enums = _enum_values()
    by_field = {
        "design": enums["FindingDesign"],
        "methods": enums["DetectionMethod"],
        "count_unit": enums["ScreenUnit"],
        "variant_classes": enums["FindingVariantClass"],
        "comparator": enums["BurdenComparator"],
        "decision": enums["TriageDecision"],
        "reason": enums["ExclusionReason"],
        "syndromic": enums["SyndromicStatus"],
        "lesion_groups": enums["LesionGroup"],
        "review_status": enums["ReviewStatus"],
        "review_settled_by": enums["SettledBy"],
        "settled_by": enums["SettledBy"],
        "placement": enums["VariantPlacement"],
        "zygosity": enums["VariantZygosity"],
        "phase": enums["Phase"],
    }
    defs = _defs()
    validators = {
        name: Draft202012Validator({"$ref": f"#/$defs/{name}", "$defs": defs})
        for name in ("Finding", "TriageEntry")
    }
    unclear_validator = Draft202012Validator({"$ref": "#/$defs/Unclear", "$defs": defs})
    seen_fields: set[str] = set()
    for path in CURATOR_FILES:
        for block in _fenced_yaml(_text(path)):
            for key, value in _walk(block):
                assert key in _model_fields(), f"{path.name}: unknown field {key}"
                seen_fields.add(key)
                if key == "unclear":
                    for entry in value.values():
                        unclear_validator.validate(entry)
                    seen_fields |= {"reason", "settled_by"}
                if key in by_field:
                    values = value if isinstance(value, list) else [value]
                    assert set(values) <= by_field[key], f"{path.name}: {key}: {values}"
    findings, triage = skill_examples()
    assert findings and triage
    for record in findings:
        validators["Finding"].validate(record)
    for record in triage:
        validators["TriageEntry"].validate(record)
    # The examples cover both record kinds, so they are not vacuous.
    assert {"findings", "decision", "design", "locators"} <= seen_fields
    # ... and a placed variant and an `unclear` one with its reason and settler.
    assert {"variants", "placement", "unclear", "reason", "settled_by"} <= seen_fields
    unclear = [v for f in findings for v in f.get("variants", []) if v.get("zygosity") == "unclear"]
    assert [v["unclear"]["zygosity"]["settled_by"] for v in unclear] == ["atlas_model"]


def test_backticked_names_are_real_values_fields_or_options() -> None:
    known = _all_enum_values() | _model_fields() | _option_names()
    for path in _all_files():
        # Fenced blocks are checked structurally above.
        prose = re.sub(r"^[ ]*```.*?^[ ]*```", "", _text(path), flags=re.S | re.M)
        for token in re.findall(r"`([a-z]+(?:_[a-z]+)+)`", prose):
            assert token in known, f"{path.name}: `{token}` is not a value, field or option"


def test_a_paragraph_naming_count_unit_names_only_a_findings_units() -> None:
    # The rules once offered `individuals`, a burden-mirror unit a Finding refuses.
    # It is one word and a real value of another vocabulary, so the check above passed it.
    enums = _enum_values()
    units = BURDEN_COUNT_UNITS | set().union(*(v for n, v in enums.items() if n.endswith("Unit")))
    for path in _all_files():
        prose = re.sub(r"^[ ]*```.*?^[ ]*```", "", _text(path), flags=re.S | re.M)
        for paragraph in re.split(r"\n(?=\s*\n|\s*(?:- |\d+\. ))", prose):
            if "`count_unit`" in paragraph:
                named = set(re.findall(r"`([a-z_]+)`", paragraph)) & units
                assert named <= enums["ScreenUnit"], f"{path.name}: {sorted(named)}"


def test_every_study_type_the_files_name_exists_and_the_table_is_the_contract() -> None:
    study_types = _enum_values()["StudyType"]
    text = _text(REPO / "skills" / "literature-extract" / "SKILL.md")
    # A study cell is a backticked StudyType, or the one plain-text row that tells the
    # agent to stop and ask instead of guessing one.
    rows = re.findall(
        r"^\s*\| (`[^|]+?`(?: with `[^|]+?`(?: and [^|`]+?)?| otherwise)?) \| "
        r"(?:`([^|]+?)`|([^|`]+?)) \|$",
        text,
        re.M,
    )
    table = [(design.replace("`", ""), study or ask) for design, study, ask in rows]
    assert table == DESIGN_TO_STUDY_TYPE
    assert {study for _, study in table} <= study_types | {
        "ask the curator; no StudyType is guessed"
    }
    for path in _all_files():
        for study in re.findall(r"--study-type (\S+)", _text(path)):
            assert study.strip("`") in study_types | {"<StudyType>", "PMID:<n>=<type>"}, path.name


def test_the_skills_state_the_verified_rulings_literally() -> None:
    extract = _text(REPO / "skills" / "literature-extract" / "SKILL.md")
    verify = _text(REPO / "skills" / "literature-verify" / "SKILL.md")
    assert "local/literature/<SYMBOL>.verify.yaml" in verify
    assert "--mark-verified agent:literature-verify/<model>" in verify
    assert "curation/.id_registry.yaml" in extract
    assert "agent:literature-extract/<model>" in extract
    # A refused write exits 2 (not 1), and the skills must not say otherwise.
    search = _text(REPO / "skills" / "literature-search" / "SKILL.md")
    assert "or the file changed while the search ran)" in search
    assert "exit 2, a bad argument or a schema refusal" in extract
    # The variant rulings (spec 7.1, ruling D16') and the three-way rule (unclear spec 5.1).
    flat = " ".join(extract.split())
    assert "one entry per distinct variant per genotype context" in flat
    assert "`as_reported` is verbatim" in flat
    assert "never choose between the paper's own names" in flat
    assert "`unclear` with its reason" in flat
    # R-SWA-4: this rule is stated once, in the rules file, and the skill only points at it.
    assert "`not_stated` only when the paper is silent" in " ".join(_rules().read_text().split())
    assert "`not_stated` only when the paper is silent" not in flat
    assert "`not_stated` as the rules give it" in flat
    assert "chd-curator normalise <SYMBOL>" in extract
    assert "chd-atlas literature frame <SYMBOL>" in extract
    assert "--settled-by <full_text|authors|expert|atlas_model>" in extract
    assert "the file is damaged" not in search and "does not validate" not in extract
    # The verifier extracts variants blind and leaves the placed fields to `normalise`.
    flat_verify = " ".join(verify.split()).lower()
    assert "variants blind" in flat_verify
    assert "never copy a placement or a name from the first pass" in flat_verify
    assert (
        "leave `hgvs_c`, `grch38` and `normalisation` unset, and `hgvs_p` on a `mane`"
        in flat_verify
    )
    assert "`as_reported` (character for character)" in flat_verify
    # R-F2/F3/F4 restated: the second pass places by the paper's own position.
    assert "place each variant by where the paper puts it" in flat_verify
    assert "position beats naming" in flat_verify
    assert "a `c.` name printed without `c.` is `mane`" in flat_verify
    assert (
        "a notation-only fix goes in `reported` with `as_reported` kept as printed" in flat_verify
    )
    assert "only when the paper says something one value cannot hold" in flat_verify
    # The verifier writes `unknown`; the curator reads the field in the listing.
    # R-E1: both readings are compared before `normalise` places anything.
    assert "compared before `chd-curator normalise` places anything" in flat_verify
    # (the executable guard is test_contract's test of step 12 against the real validator)
    assert "approved content changed since approval" in flat
    assert "only a named person clears: never run `--approve`" in flat
    assert "once `chd-curator diff <SYMBOL> --against ... --mark-verified ...` has marked" in flat
    assert "the curator runs `chd-curator normalise <SYMBOL>`" in flat
    assert "`hgvs_p` on a `mane` variant" in flat
    assert "NP_852259.1:p.(Arg279Ter)" in flat
    assert "`review_settled_by: atlas_model`" in flat
    # R-F2: position beats naming; a position is never looked up.
    assert "whatever names it: a `c.`, an rsID, a `g.` position or a description" in flat
    assert "Position beats naming, and a position is never looked up" in flat
    assert (
        "`unplaced` for a variant named by an rsID or a `g.` name alone that the paper does not "
        "place" in flat
    )
    assert "or only by a `g.` name" not in flat
    assert (
        "that the paper does not place outside the exons (inside them, or of unstated position)"
        in flat
    )
    assert "Not a placement: if `validate` refuses a `reported.p` only for its notation" in flat
    # R-F3: a coding-DNA name printed without `c.` is a `c.` name.
    assert 'A name printed without `c.` ("456delC", "998G>T") is still a `c.` name' in flat
    assert "`normalise` decides; never mark it `unplaced`" in flat
    # R-F4: a notation-only refusal is fixed in `reported`, never a residue, position or base.
    assert "write the minimal fix in `reported` (capital `Ter`, ASCII `*`)" in flat
    assert "keep the printed text in `as_reported`" in flat
    assert "Never change a residue, position or base." in flat
    assert "`common_variant_association` names each variant it tested, with no `carriers`" in flat
    assert "it takes no settler" in flat
    # The rules a validator measures but no example here exercises: pinned as written.
    for phrase in (
        "`full_text`: only the abstract was read",
        "`authors`: the paper contradicts itself, or disagrees with the reference sequence",
        "`expert`: it needs a domain judgement the paper cannot supply",
        "`atlas_model`: the paper is clear and the atlas's record cannot hold it",
        "carries one identical `unclear.phase` entry on every member",
        "links are mutual, each is `heterozygous`",
        "is set exactly when `with` is",
        "set `hgvs_p` to that change on the protein",
        "`structural` for a CNV or chromosomal change, even written in `c.` notation",
        "each among the finding's",
        "within the exons +/-50 bp, with or without an rsID",
        "(`atlas_model` when its `p.` names no residue)",
    ):
        assert phrase in flat, phrase
    assert (
        "the curator resolves the differences, runs `chd-curator normalise <SYMBOL>`"
        in " ".join(verify.split())
    )
    assert "always set `shares_probands_with: unknown`" in verify
    assert "field in the `review` listing" in extract
    for path in _all_files():
        text = _text(path)
        assert not re.search(r"NCBI_API_KEY\s*=\s*\S", text), path.name
        assert not re.search(r"api_key\s*[=:]\s*\S", text), path.name


# Each pilot class ruling's key phrases (literal). The atlas's rules file must carry every one,
# whitespace-normalised, and the triage skill none of them (R-SWA-4: a rule is stated once, in
# the rules file, and the roles that triage cite it); reworded in one place, the other fails.
CLASS_RULINGS = {
    "negative screen included": [
        "a CHD cohort screened for the gene with no carrier",
        "`cohort_screen` with every carrier count 0",
    ],
    "single patient ruled out": [
        "a single patient or family in whom the gene was tested and ruled out, "
        "the cause lying elsewhere",
        "`no_finding_in_gene`",
    ],
    "cell, protein or in-silico work": [
        "Cell, protein or in-silico work on variants that reports no carrier of its own",
        "even when the variants came from patients in earlier papers",
        "`not_human_genetics`",
    ],
    "non-CHD trait": [
        "a trait that is not a congenital heart lesion",
        "(atrial fibrillation alone, adult heart structure, myocardial infarction)",
        "`not_chd`",
        "a review whose only new analysis is of",
    ],
}


@pytest.mark.parametrize("ruling", list(CLASS_RULINGS))
def test_the_rules_file_carries_each_pilot_class_ruling_and_the_triage_skill_does_not_restate_it(
    ruling: str,
) -> None:
    rules = " ".join(_rules().read_text().split()).lower()
    skill = " ".join((SKILL_FILES[1]).read_text().split()).lower()
    for phrase in CLASS_RULINGS[ruling]:
        needle = phrase.lower()
        assert needle in rules, f"{ruling}: the rules file no longer says {phrase!r}"
        assert needle not in skill, f"{ruling}: the triage skill restates {phrase!r}"


def test_the_triage_skill_pins_what_the_publication_types_line_shows() -> None:
    skill = " ".join(SKILL_FILES[1].read_text().split())
    assert "`Published Erratum`" in skill
    assert "the rules' reason table decides, not the type alone" in skill

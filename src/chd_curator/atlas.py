"""curator's only link to the atlas.

curator never imports ``chd_atlas``. It asks the atlas about a gene by running
``chd-atlas literature target`` / ``frame`` and it checks what it writes against the JSON
Schemas the atlas exports into ``<root>/schemas/``. It reads two of the atlas's mirror files
directly: ``mirrors/mane_transcripts.tsv`` here (a MANE protein's sequence, for ``normalise``'s
residue check) and ``mirrors/genes.tsv`` in ``reduce.py`` (a gene's names).
"""

from __future__ import annotations

import csv
import datetime
import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from jsonschema import Draft202012Validator, FormatChecker

TARGET_FORMAT: Final = 1
_TARGET_KEYS: Final = frozenset({"format", "gene", "published", "query", "symbol"})
FRAME_FORMAT: Final = 1
_FRAME_KEYS: Final = frozenset(
    {"format", "gene", "symbol", "transcript", "protein", "chrom", "strand"}
)
DIGESTS_FORMAT: Final = 1
_DIGESTS_KEYS: Final = frozenset({"format", "gene", "symbol", "literature_sha256", "findings"})
_FINDING_DIGESTS_KEYS: Final = frozenset(
    {"id", "finding_digest", "shown_digest", "approved", "verified", "approval_void"}
)
_TIMEOUT_SECONDS: Final = 300
_FORMAT_CHECKER: Final[FormatChecker] = FormatChecker()


@_FORMAT_CHECKER.checks("date-time", raises=ValueError)
def _is_date_time(value: object) -> bool:
    """RFC 3339 enough for the review page: ``fromisoformat`` (3.12 reads ``Z``), zone required.

    jsonschema's own ``date-time`` check needs ``rfc3339-validator``, which curator does not
    depend on; without any check ``"x"`` would pass the schema's ``format: date-time``.
    """
    if not isinstance(value, str):
        return True
    parsed = datetime.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("a date-time carries a UTC offset")
    return True


class AtlasError(Exception):
    """The atlas could not be asked, or its answer was not usable (exit 2 at the CLI)."""


@dataclass(frozen=True)
class Target:
    gene: str
    symbol: str
    published: bool
    query: str


@dataclass(frozen=True)
class Frame:
    """A gene's pinned MANE Select transcript and its protein, both versioned accessions."""

    gene: str
    symbol: str
    transcript: str
    protein: str
    strand: str  # "+" or "-": the gene's, which a listed `del<bases>` is read on

    def manifest_lines(self) -> list[str]:
        """The lines a reader's and the judge's manifest name the frame with. The models that read
        a manifest run no command, and guess a version nothing gives them (NP_... .1)."""
        return [
            f"MANE Select frame: transcript {self.transcript}, protein {self.protein}",
            "",
        ]


MANE_TRANSCRIPTS: Final = "mirrors/mane_transcripts.tsv"


def mane_protein_sequence(root: Path, protein: str) -> str:
    """The sequence of `protein` (a versioned RefSeq accession) in the atlas's MANE mirror, the
    sequence the atlas's LIT019 checks a kept ``hgvs_p`` against. :class:`AtlasError` naming the
    file when it cannot be read or holds no sequence for `protein`."""
    path = root / MANE_TRANSCRIPTS
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            rows = [
                r
                for r in csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
                if r.get("refseq_protein") == protein
            ]
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise AtlasError(
            f"{MANE_TRANSCRIPTS}: cannot be read for {protein}'s sequence: {exc}"
        ) from None
    sequences = {(r.get("protein_sequence") or "").strip() for r in rows}
    if len(sequences) != 1 or not next(iter(sequences)):
        raise AtlasError(
            f"{MANE_TRANSCRIPTS}: has no single sequence for {protein} ({len(rows)} row(s)); "
            "normalise's residue check needs one"
        )
    return sequences.pop()


@dataclass(frozen=True)
class FindingDigests:
    """One finding's digests as the atlas computes them; curator only compares them."""

    id: str
    finding_digest: str
    shown_digest: str
    approved: bool
    verified: bool
    approval_void: bool  # approved, and its approved_digest no longer matches (LIT015)


@dataclass(frozen=True)
class Digests:
    gene: str
    symbol: str
    literature_sha256: str
    findings: tuple[FindingDigests, ...]


def default_atlas_cli(root: Path) -> Path:
    return root / ".venv" / "bin" / "chd-atlas"


def _ask(root: Path, subcommand: str, symbol: str, atlas_cli: Path) -> dict[str, Any]:
    """Run ``chd-atlas literature <subcommand> <symbol>`` and return its one JSON object."""
    command = [str(atlas_cli), "literature", subcommand, symbol, "--root", str(root)]
    try:
        run = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        # The OS raises this for a missing file and also for an existing script whose
        # shebang interpreter is missing; only the first is "does not exist".
        if atlas_cli.exists():
            raise AtlasError(
                f"the atlas CLI {atlas_cli} exists but could not be run: {exc}"
            ) from exc
        raise AtlasError(
            f"the atlas CLI {atlas_cli} does not exist; set CHD_ATLAS_CLI or pass --atlas-cli"
        ) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AtlasError(f"the atlas CLI {atlas_cli} could not be run: {exc}") from exc
    if run.returncode != 0:
        message = run.stdout.strip() or run.stderr.strip() or f"exit {run.returncode}"
        message = message.removeprefix("error: ")
        raise AtlasError(f"the atlas refused {symbol!r}: {message}")
    try:
        answer = json.loads(run.stdout)
    except ValueError as exc:
        raise AtlasError(f"the atlas's answer is not JSON: {run.stdout[:200]!r}") from exc
    if not isinstance(answer, dict):
        raise AtlasError(f"the atlas's answer is not a JSON object: {run.stdout[:200]!r}")
    return answer


def run_validate(root: Path, atlas_cli: Path) -> tuple[int, str, str]:
    """Run ``chd-atlas validate --root <root>``: its exit code, stdout and stderr."""
    try:
        run = subprocess.run(
            [str(atlas_cli), "validate", "--root", str(root)],
            capture_output=True,
            text=True,
            check=False,
            timeout=_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AtlasError(f"the atlas CLI {atlas_cli} could not be run: {exc}") from exc
    return run.returncode, run.stdout, run.stderr


def _check_shape(answer: dict[str, Any], expected: frozenset[str], version: int) -> None:
    keys = set(answer)
    if keys != expected:
        raise AtlasError(
            f"the atlas's answer has unexpected keys: extra {sorted(keys - expected)}, "
            f"missing {sorted(expected - keys)}"
        )
    if answer["format"] != version or type(answer["format"]) is not int:
        raise AtlasError(
            f"the atlas answered format {answer['format']!r}; curator reads format {version}"
        )


def target(root: Path, symbol: str, atlas_cli: Path) -> Target:
    """Run the atlas's ``literature target`` command and validate its one-line answer."""
    answer = _ask(root, "target", symbol, atlas_cli)
    _check_shape(answer, _TARGET_KEYS, TARGET_FORMAT)
    if type(answer["published"]) is not bool:
        raise AtlasError(f"the atlas's published is not a boolean: {answer['published']!r}")
    for key in ("gene", "symbol", "query"):
        if not isinstance(answer[key], str):
            raise AtlasError(f"the atlas's {key} is not a string: {answer[key]!r}")
    return Target(answer["gene"], answer["symbol"], answer["published"], answer["query"])


def frame(root: Path, symbol: str, atlas_cli: Path) -> Frame:
    """Run ``literature frame``: the gene's pinned MANE Select transcript and protein."""
    answer = _ask(root, "frame", symbol, atlas_cli)
    _check_shape(answer, _FRAME_KEYS, FRAME_FORMAT)
    for key in sorted(_FRAME_KEYS - {"format"}):
        if not isinstance(answer[key], str) or not answer[key]:
            raise AtlasError(f"the atlas's {key} is not a non-empty string: {answer[key]!r}")
    if answer["strand"] not in ("+", "-"):
        raise AtlasError(f"the atlas's strand is not + or -: {answer['strand']!r}")
    return Frame(
        answer["gene"], answer["symbol"], answer["transcript"], answer["protein"], answer["strand"]
    )


def digests(root: Path, symbol: str, atlas_cli: Path) -> Digests:
    """Run ``literature digests``: each finding's digests and the file's sha256."""
    answer = _ask(root, "digests", symbol, atlas_cli)
    _check_shape(answer, _DIGESTS_KEYS, DIGESTS_FORMAT)
    for key in ("gene", "symbol", "literature_sha256"):
        if not isinstance(answer[key], str) or not answer[key]:
            raise AtlasError(f"the atlas's {key} is not a non-empty string: {answer[key]!r}")
    rows = answer["findings"]
    if not isinstance(rows, list):
        raise AtlasError(f"the atlas's findings is not a list: {rows!r}")
    findings: list[FindingDigests] = []
    for row in rows:
        if not isinstance(row, dict):
            raise AtlasError(f"a finding in the atlas's answer is not an object: {row!r}")
        if set(row) != _FINDING_DIGESTS_KEYS:
            raise AtlasError(
                f"a finding in the atlas's answer has unexpected keys: extra "
                f"{sorted(set(row) - _FINDING_DIGESTS_KEYS)}, missing "
                f"{sorted(_FINDING_DIGESTS_KEYS - set(row))}"
            )
        for key in ("id", "finding_digest", "shown_digest"):
            if not isinstance(row[key], str) or not row[key]:
                raise AtlasError(
                    f"the atlas's finding {key} is not a non-empty string: {row[key]!r}"
                )
        for key in ("approved", "verified", "approval_void"):
            if type(row[key]) is not bool:
                raise AtlasError(f"the atlas's finding {key} is not a boolean: {row[key]!r}")
        if any(f.id == row["id"] for f in findings):
            raise AtlasError(f"the atlas's answer lists finding {row['id']} twice")
        findings.append(
            FindingDigests(
                row["id"],
                row["finding_digest"],
                row["shown_digest"],
                row["approved"],
                row["verified"],
                row["approval_void"],
            )
        )
    return Digests(answer["gene"], answer["symbol"], answer["literature_sha256"], tuple(findings))


def schema_validator(root: Path, name: str) -> Draft202012Validator:
    """The validator for ``<root>/schemas/<name>.schema.json``, with formats checked.

    The exported schemas carry no ``$schema`` key, so the draft is chosen here; without
    the format checker an impossible date such as 2026-13-45 would pass.
    """
    path = root / "schemas" / f"{name}.schema.json"
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AtlasError(f"cannot read the atlas's exported schema {path}: {exc}") from exc
    return Draft202012Validator(schema, format_checker=_FORMAT_CHECKER)


def plain(data: Any) -> Any:
    """YAML-loaded data as plain ``dict``/``list`` values, dates as ISO strings."""
    if isinstance(data, Mapping):
        return {str(k): plain(v) for k, v in data.items()}
    if isinstance(data, list | tuple):
        return [plain(v) for v in data]
    if isinstance(data, datetime.date):
        return data.isoformat()
    return data

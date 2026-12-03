"""Reading copies of a supplement over the batch budget: its tables cut to the rows naming the gene.

``texts`` keeps every supplement whole, where it fetched it. But a whole supplement table can be
millions of bytes (an RNA-seq or proteomics sheet, one row per gene), more than a reader's context
holds, and ``ask`` then refuses the batch before any call: one such file used to stop a whole
gene's run. So ``batch`` gives a reader a *copy* of each supplement larger than the batch budget,
made here:

* every line that is not a table row stays (a sheet heading, a table footnote, prose);
* in each table (a run of consecutive rows, in ``convert.py``'s ``---row`` convention) the first
  ``HEAD_ROWS`` rows stay, where a title and a column header sit, and so does every later row
  that names the gene: one of ``gene_names`` as a whole word (no letter or digit on either side),
  in any case, so ``Tbx20`` and ``TBX20-AS1`` and ``ENSG00000164532.12`` name TBX20 and ``TBX200``
  does not;
* each run of rows left out becomes one ``[ROWS NOT SHOWN]`` line giving its count, and a first
  ``[REDUCED COPY]`` line names the original and says what was kept.

Kept rows are the original lines, byte for byte, so a quote from one is found by ``quotes`` in the
whole file. A text that would lose no row (prose, or a table whose every row past its head names
the gene) is not copied; the reader gets it whole, and a batch still too big is refused by ``ask``
as before.

``HEAD_ROWS`` is measured (2026-12-03, on the 133 converted supplements on the workstation: the
atlas's local texts and TBX20's run): of the 88 tables of 20 rows or more, the first row holding
at least 80% of the widest row's cells was row 1 in 72 and row 2 in 12; the other 4 were Word
files in which several tables run on as one, which this cut does not separate.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from chd_curator.convert import ROW_MARK
from chd_curator.run import Reduction

HEAD_ROWS: Final = 5
COPY_MARK: Final = "[REDUCED COPY] "
CUT_MARK: Final = "[ROWS NOT SHOWN] "
GENES_TSV: Final = "mirrors/genes.tsv"
# The columns of the atlas's gene mirror that name a gene, in the order the names are listed;
# aliases, previous symbols and UniProt accessions are each a `|`-separated list.
_NAME_COLUMNS: Final = ("symbol", "aliases", "prev_symbols", "ensembl_gene", "uniprot")


class ReduceError(Exception):
    """The gene's names cannot be read, so no copy can be made."""


@dataclass(frozen=True)
class Reduced:
    text: str
    rows: int  # table rows in the original
    kept: int  # table rows in the copy


def gene_names(root: Path, symbol: str) -> tuple[str, ...]:
    """Every name `symbol`'s row of the atlas's gene mirror gives the gene, each once: the
    symbol, its aliases, its previous symbols, its Ensembl gene id and its UniProt accessions."""
    path = root / GENES_TSV
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE))
            header = rows[0].keys() if rows else ()
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise ReduceError(f"{GENES_TSV}: cannot be read: {exc}") from None
    missing = [c for c in _NAME_COLUMNS if c not in header]
    if missing:
        raise ReduceError(f"{GENES_TSV}: has no column {missing[0]}")
    matches = [r for r in rows if r["symbol"] == symbol]
    if len(matches) != 1:
        raise ReduceError(
            f"{GENES_TSV}: has no row for {symbol}"
            if not matches
            else f"{GENES_TSV}: has {len(matches)} rows for {symbol}"
        )
    names: list[str] = []
    for column in _NAME_COLUMNS:
        for name in (matches[0][column] or "").split("|"):
            if name.strip() and name.strip() not in names:
                names.append(name.strip())
    return tuple(names)


def listed(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"


def _cut(count: int) -> str:
    return f"{CUT_MARK}{count} row{'' if count == 1 else 's'} naming none of the names above"


def reduce_text(text: str, names: Sequence[str], source: str) -> Reduced | None:
    """The reading copy of `text` (the supplement `source`, as a manifest names it), or None
    when it would lose no row."""
    if not names:
        raise ReduceError("no name to look for")
    pattern = re.compile(
        r"(?<![A-Za-z0-9])(?:"
        + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
        + r")(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    lines = text.split("\n")
    out: list[str] = []
    rows = kept = 0
    position = 0  # rows seen in the current table
    left_out = 0  # rows left out since the last line written
    i = 0
    while i < len(lines):
        if lines[i] != ROW_MARK:
            if left_out:
                out.append(_cut(left_out))
                left_out = 0
            out.append(lines[i])
            position = 0
            i += 1
            continue
        row = lines[i : i + 2]  # the mark and the row's cells (none for a mark ending the text)
        rows += 1
        if position < HEAD_ROWS or pattern.search(row[-1] if len(row) == 2 else ""):
            if left_out:
                out.append(_cut(left_out))
                left_out = 0
            out += row
            kept += 1
        else:
            left_out += 1
        position += 1
        i += 2
    if left_out:
        out.append(_cut(left_out))
    if kept == rows:
        return None
    first = (
        f"{COPY_MARK}of {source}, a supplement over the batch budget: each table's first "
        f"{HEAD_ROWS} rows and every row naming {listed(names)} (a whole word, any case) are "
        f"kept, {kept} of {rows} rows; a {CUT_MARK.strip()} line says how many rows were left "
        "out at that place."
    )
    return Reduced("\n".join([first, *out]), rows, kept)


def manifest_lines(reduction: Reduction, sized: bool) -> list[str]:
    """How a manifest names a reading copy: the copy as the paper's supplement (with its bytes
    when `sized`, as ``batch`` names every supplement), then the original it was cut from. The
    second line's key names no path or supplement, so ``read-requests`` sends only the copy."""
    size = f" ({reduction.copy_bytes} bytes)" if sized else ""
    return [
        f"- supplement: {reduction.copy}{size}",
        f"- reduced: from {reduction.supplement} ({reduction.source_bytes} bytes, over the batch "
        "budget)",
    ]

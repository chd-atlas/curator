"""Reading copies of a supplement over the batch budget: each table's head and the rows naming
the gene, every cut marked, and the gene's names read from the atlas's ``mirrors/genes.tsv``."""

from __future__ import annotations

from pathlib import Path

import pytest

from chd_curator.reduce import ReduceError, gene_names, reduce_text

NAMES = ("TBX5", "HOS", "ENSG00000089225", "Q99593")
SOURCE = "local/literature/texts/9/supplements/s1.txt"


def _rows(*cells: str) -> list[str]:
    return [line for c in cells for line in ("---row", c)]


def test_a_table_keeps_its_first_five_rows_and_the_rows_naming_the_gene_and_marks_each_cut() -> (
    None
):
    """Whole word, any case: `Tbx5` and `HOS-related` and a versioned Ensembl id name the gene;
    `Tbx50`, `XTBX5` and `Q995930` do not. A table no longer than its head is kept whole, and
    every line that is not a row (a sheet heading, a footnote) stays."""
    text = "\n".join(
        [
            "## Sheet: S1",
            *_rows(
                "Table S1. Expression",
                "ID | value | Gene.name",
                "r1 | 1 | Gata4",
                "r2 | 2 | Nkx2-5",
                "r3 | 3 | Hand1",
                "r4 | 4 | Tbx5",
                "r5 | 5 | Tbx50",
                "r6 | 6 | Mef2c",
                "r7 | 7 | HOS-related",
                "r8 | 8 | XTBX5",
                "r9 | 9 | ENSG00000089225.12",
                "r10 | 10 | Q995930",
            ),
            "[TABLE FOOTNOTE] a note",
            "## Sheet: S2",
            *_rows("a | b", "c | d"),
        ]
    )
    reduced = reduce_text(text, NAMES, SOURCE)
    assert reduced is not None
    assert (reduced.rows, reduced.kept) == (14, 10)
    assert reduced.text == "\n".join(
        [
            f"[REDUCED COPY] of {SOURCE}, a supplement over the batch budget: each table's first "
            "5 rows and every row naming TBX5, HOS, ENSG00000089225 or Q99593 (a whole word, "
            "any case) are kept, 10 of 14 rows; a [ROWS NOT SHOWN] line says how many rows were "
            "left out at that place.",
            "## Sheet: S1",
            *_rows(
                "Table S1. Expression",
                "ID | value | Gene.name",
                "r1 | 1 | Gata4",
                "r2 | 2 | Nkx2-5",
                "r3 | 3 | Hand1",
                "r4 | 4 | Tbx5",
            ),
            "[ROWS NOT SHOWN] 2 rows naming none of the names above",
            *_rows("r7 | 7 | HOS-related"),
            "[ROWS NOT SHOWN] 1 row naming none of the names above",
            *_rows("r9 | 9 | ENSG00000089225.12"),
            "[ROWS NOT SHOWN] 1 row naming none of the names above",
            "[TABLE FOOTNOTE] a note",
            "## Sheet: S2",
            *_rows("a | b", "c | d"),
        ]
    )


def test_a_text_that_would_lose_no_row_is_not_reduced() -> None:
    """Prose with no table, and a table whose every row past its head names the gene: there is
    nothing to leave out, so no copy is made and the reader is sent the file whole."""
    prose = "A supplementary note.\n" * 50
    rows = "\n".join(_rows(*[f"r{i} | TBX5" for i in range(20)]))
    assert reduce_text(prose, NAMES, SOURCE) is None
    assert reduce_text(rows, NAMES, SOURCE) is None


HEADER = "hgnc_id\tsymbol\tname\taliases\tprev_symbols\tensembl_gene\tncbi_gene\tlocus\tuniprot\n"


def _genes(root: Path, *rows: str) -> None:
    (root / "mirrors").mkdir()
    (root / "mirrors" / "genes.tsv").write_text(HEADER + "".join(r + "\n" for r in rows))


def test_gene_names_are_the_symbol_aliases_previous_symbols_ensembl_and_uniprot_ids(
    tmp_path: Path,
) -> None:
    _genes(
        tmp_path,
        "HGNC:11604\tTBX5\tT-box 5\t\tHOS\tENSG00000089225\t6910\t12q24.21\tQ99593",
        "HGNC:7976\tNR2F2\tnuclear receptor\tCOUP-TFII|SVP40|ARP1\tARP1|TFCOUP2\t"
        "ENSG00000185551\t7026\t15q26.2\tP24468|P24468",
    )
    assert gene_names(tmp_path, "TBX5") == NAMES
    assert gene_names(tmp_path, "NR2F2") == (
        "NR2F2",
        "COUP-TFII",
        "SVP40",
        "ARP1",
        "TFCOUP2",
        "ENSG00000185551",
        "P24468",
    )


def test_gene_names_refuse_a_missing_mirror_column_or_gene(tmp_path: Path) -> None:
    with pytest.raises(ReduceError, match=r"mirrors/genes.tsv: cannot be read"):
        gene_names(tmp_path, "TBX5")
    _genes(tmp_path, "HGNC:11604\tTBX5\tT-box 5\t\tHOS\tENSG00000089225\t6910\t12q24.21\tQ99593")
    with pytest.raises(ReduceError, match=r"mirrors/genes.tsv: has no row for GATA4"):
        gene_names(tmp_path, "GATA4")
    (tmp_path / "mirrors" / "genes.tsv").write_text("hgnc_id\tsymbol\nHGNC:11604\tTBX5\n")
    with pytest.raises(ReduceError, match=r"mirrors/genes.tsv: has no column aliases"):
        gene_names(tmp_path, "TBX5")

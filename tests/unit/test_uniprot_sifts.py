"""UniProt accessions come from SIFTS, never from an identical-sequence source chain.

Regression for the 2026-12-11 audit: no pipeline step set proteins.uniprot_acc, and the
April 2026 exact_propagation pass copied source-chain accessions (27% wrong organism/strain).
"""

from pyecod_prod.database.uniprot_sifts import (
    CORRECT, FILL, REPLACE, UNMAPPED_KEPT, UNMAPPED_NULL,
    SiftsChain, assign_uniprot_accessions, decide, parse_sifts,
)

SIFTS_TSV = [
    "# 2026/12/06 - 23:05 | PDB: 49.26 | UniProt: 2026.04\n",
    "PDB\tCHAIN\tSP_PRIMARY\tRES_BEG\tRES_END\tPDB_BEG\tPDB_END\tSP_BEG\tSP_END\n",
    "9o3y\tSS\tP62269\t1\t152\t1\t152\t1\t152\n",
    # chimera: two segments of P1 (60 res) beat one of P2 (50 res)
    "1abc\tA\tP2\t1\t50\t1\t50\t1\t50\n",
    "1abc\tA\tP1\t51\t80\t51\t80\t1\t30\n",
    "1abc\tA\tP1\t81\t110\t81\t110\t31\t60\n",
    # tie: alphabetical
    "2xyz\tB\tQ9\t1\t10\t1\t10\t1\t10\n",
    "2xyz\tB\tQ1\t11\t20\t11\t20\t1\t10\n",
    "3UPP\tC\tO1\t1\t5\t1\t5\t1\t5\n",
]


def test_parse_primary_by_coverage_and_tie():
    header, m = parse_sifts(SIFTS_TSV)
    assert header.startswith("# 2026/12/06")
    assert m[("1abc", "A")] == SiftsChain("P1", frozenset({"P1", "P2"}))
    assert m[("2xyz", "B")].primary == "Q1"
    assert ("3upp", "C") in m  # pdb ids lowercased
    assert ("9o3y", "SS") in m and len(m) == 4


def test_decide():
    c = SiftsChain("P1", frozenset({"P1", "P2"}))
    assert decide(None, c) == FILL
    assert decide("", c) == FILL
    assert decide("P2", c) == CORRECT  # a listed non-primary accession is kept
    assert decide("P1-2", c) == CORRECT  # isoform of a listed accession
    assert decide("P62272", c) == REPLACE
    assert decide(None, None) == UNMAPPED_NULL
    assert decide("X1", None) == UNMAPPED_KEPT  # unmapped chains are never touched


class _Cur:
    def __init__(self, rows):
        self.rows, self.executed = rows, []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class _Conn:
    def __init__(self, rows):
        self.cur, self.committed, self.rolled_back = _Cur(rows), False, False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


ROWS = [
    (1, "9o3y", "SS", "P62272"),  # wrong organism copied from a source chain -> replace
    (2, "1abc", "A", None),       # missing -> fill with coverage primary
    (3, "1abc", "B", None),       # not in SIFTS yet -> untouched
    (4, "2xyz", "B", "Q9"),       # listed -> kept
]


def test_assign_dry_run_rolls_back():
    _, m = parse_sifts(SIFTS_TSV)
    conn = _Conn(ROWS)
    counts, changes = assign_uniprot_accessions(conn, m, created_since="2026-12-01")
    assert counts == {CORRECT: 1, FILL: 1, REPLACE: 1, UNMAPPED_NULL: 1, UNMAPPED_KEPT: 0}
    assert changes == [(1, "9o3y_SS", "P62272", "P62269", REPLACE),
                       (2, "1abc_A", None, "P1", FILL)]
    select_sql, select_params = conn.cur.executed[0]
    assert "source_type = 'pdb'" in select_sql and select_params == ["2026-12-01"]
    _, upd_params = conn.cur.executed[1]
    assert upd_params == ([1, 2], ["P62269", "P1"])
    assert conn.rolled_back and not conn.committed


def test_assign_commit_and_pdb_selection():
    _, m = parse_sifts(SIFTS_TSV)
    conn = _Conn(ROWS)
    assign_uniprot_accessions(conn, m, pdb_ids=["9O3Y"], dry_run=False)
    assert conn.cur.executed[0][1] == [["9o3y"]]
    assert conn.committed and not conn.rolled_back


def test_no_update_when_nothing_changes():
    _, m = parse_sifts(SIFTS_TSV)
    conn = _Conn([(4, "2xyz", "B", "Q9")])
    counts, changes = assign_uniprot_accessions(conn, m, dry_run=False)
    assert changes == [] and len(conn.cur.executed) == 1


def test_check_mode_reads_only():
    _, m = parse_sifts(SIFTS_TSV)
    conn = _Conn(ROWS)
    counts, changes = assign_uniprot_accessions(conn, m, update=False)
    assert len(changes) == 2 and len(conn.cur.executed) == 1 and not conn.committed

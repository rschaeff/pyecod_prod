"""UniProt accessions for PDB chains: ``ecod_commons.proteins.uniprot_acc`` from SIFTS.

Exists because nothing in the pipeline set the field. Auto-accession and cluster
propagation insert PDB protein rows with uniprot_acc NULL. The only 2026 accessions came
from a one-off April 2026 "exact_propagation" pass, which copied the accession of an
identical-sequence source chain. 27% of those were wrong: the same sequence in another
organism or strain (e.g. 9o3y_SS got P62272, SIFTS says P62269). Audit and the
2026-12-11 backfill (~350k chains): /data/ecod/database_versions/v296.1/uniprot_sifts_backfill/.

Rule (same as the backfill):
  * The source is SIFTS pdb_chain_uniprot.tsv.gz (EBI). Never copy an accession from another
    chain, even one with an identical sequence.
  * A chain SIFTS maps to several accessions (chimeras, fusions) gets the one covering the
    most residues (sum of RES_END-RES_BEG+1 over segments). Ties go alphabetically.
  * An existing accession that SIFTS lists for the chain (or whose base accession, minus an
    isoform suffix, it lists) is kept.
  * Chains SIFTS does not map are left alone: new entries appear in SIFTS about a week
    after release, so re-run the step on later batches to pick them up.
"""

from __future__ import annotations

import collections
import gzip
import logging
import os
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

SIFTS_URL = (
    "https://ftp.ebi.ac.uk/pub/databases/msd/sifts/flatfiles/tsv/pdb_chain_uniprot.tsv.gz"
)

# counts keys, in report order
CORRECT, FILL, REPLACE, UNMAPPED_NULL, UNMAPPED_KEPT = (
    "correct", "fill", "replace", "unmapped_null", "unmapped_kept")
ACTIONS = (CORRECT, FILL, REPLACE, UNMAPPED_NULL, UNMAPPED_KEPT)


@dataclass(frozen=True)
class SiftsChain:
    primary: str
    accessions: FrozenSet[str]


def parse_sifts(lines: Iterable[str]) -> Tuple[str, Dict[Tuple[str, str], SiftsChain]]:
    """Parse pdb_chain_uniprot.tsv lines. Returns (build header, {(pdb_id, chain_id): chain})."""
    cov: Dict[Tuple[str, str], collections.Counter] = collections.defaultdict(collections.Counter)
    header = ""
    for line in lines:
        if line.startswith("#"):
            header = header or line.strip()
            continue
        f = line.rstrip("\n").split("\t")
        if len(f) < 5 or f[0] == "PDB":
            continue
        pdb_id, chain_id, acc = f[0].lower(), f[1], f[2]
        try:
            n = int(f[4]) - int(f[3]) + 1
        except ValueError:
            n = 0
        cov[(pdb_id, chain_id)][acc] += max(n, 0)
    mapping = {
        key: SiftsChain(
            primary=min(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[0],
            accessions=frozenset(cnt),
        )
        for key, cnt in cov.items()
    }
    return header, mapping


def load_sifts(path) -> Tuple[str, Dict[Tuple[str, str], SiftsChain]]:
    path = str(path)
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt") as f:
        header, mapping = parse_sifts(f)
    multi = sum(len(c.accessions) > 1 for c in mapping.values())
    logger.info(f"SIFTS {header or path}: {len(mapping):,} chains ({multi:,} multi-accession)")
    return header, mapping


def fetch_sifts(dest_dir, url: str = SIFTS_URL) -> Path:
    """Download the current SIFTS chain mapping to dest_dir/pdb_chain_uniprot_YYYYMMDD.tsv.gz."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"pdb_chain_uniprot_{date.today():%Y%m%d}.tsv.gz"
    if dest.exists():
        return dest
    tmp = dest.with_suffix(".part")
    with urllib.request.urlopen(url, timeout=300) as r, open(tmp, "wb") as out:
        while chunk := r.read(1 << 20):
            out.write(chunk)
    os.replace(tmp, dest)
    logger.info(f"Downloaded {url} -> {dest}")
    return dest


def decide(current: Optional[str], chain: Optional[SiftsChain]) -> str:
    """Classify one chain's accession against SIFTS (one of ACTIONS)."""
    if chain is None:
        return UNMAPPED_NULL if not current else UNMAPPED_KEPT
    if not current:
        return FILL
    if current in chain.accessions or current.split("-")[0] in chain.accessions:
        return CORRECT
    return REPLACE


def _select_sql(pdb_ids: Optional[Sequence[str]], created_since: Optional[str]):
    sql = ("SELECT id, pdb_id, chain_id, uniprot_acc FROM ecod_commons.proteins"
           " WHERE source_type = 'pdb'")
    params: list = []
    if pdb_ids is not None:
        sql += " AND pdb_id = ANY(%s)"
        params.append([p.lower() for p in pdb_ids])
    if created_since:
        sql += " AND created_date >= %s"
        params.append(created_since)
    return sql, params


_UPDATE_SQL = """
    UPDATE ecod_commons.proteins p SET uniprot_acc = v.acc
      FROM unnest(%s::int[], %s::text[]) AS v(id, acc)
     WHERE p.id = v.id AND p.source_type = 'pdb'
"""


def assign_uniprot_accessions(
    conn,
    sifts: Dict[Tuple[str, str], SiftsChain],
    *,
    pdb_ids: Optional[Sequence[str]] = None,
    created_since: Optional[str] = None,
    dry_run: bool = True,
    update: bool = True,
    chunk: int = 20000,
) -> Tuple[Dict[str, int], List[tuple]]:
    """Set uniprot_acc on the selected PDB protein rows from SIFTS.

    Selection: pdb_ids and/or created_since; neither means every PDB protein row.
    Returns (counts by action, changes as (protein_id, source, old_acc, new_acc, action)).
    One transaction: committed unless dry_run, else rolled back. update=False only classifies
    (a read-only check; nothing is written or locked).
    """
    sql, params = _select_sql(pdb_ids, created_since)
    cur = conn.cursor()
    counts = {a: 0 for a in ACTIONS}
    changes: List[tuple] = []
    try:
        cur.execute(sql, params)
        for pid, pdb_id, chain_id, acc in cur.fetchall():
            chain = sifts.get((pdb_id.lower(), chain_id))
            action = decide(acc, chain)
            counts[action] += 1
            if action in (FILL, REPLACE):
                changes.append((pid, f"{pdb_id.lower()}_{chain_id}", acc, chain.primary, action))
        for i in range(0, len(changes) if update else 0, chunk):
            part = changes[i:i + chunk]
            cur.execute(_UPDATE_SQL, ([c[0] for c in part], [c[3] for c in part]))
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
    return counts, changes

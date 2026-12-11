#!/usr/bin/env python3
"""
Check or assign UniProt accessions on PDB protein rows (ecod_commons.proteins.uniprot_acc)
from SIFTS. Rule and history: database/uniprot_sifts.py.

Run after accession and propagation for a batch, before the release sync. Neither
auto-accession nor cluster propagation sets uniprot_acc, so without this step new chains have
none. SIFTS maps new entries about a week after release, so also re-run it with
--created-since over the past few weeks to pick up chains that were unmapped last time.

  check   QC gate; exits 1 if any selected chain lacks the SIFTS accession or holds one SIFTS
          does not list for it.
  assign  set them. Dry run unless --commit. --changes writes old/new per row (for revert).

Usage:
    python scripts/assign_uniprot_from_sifts.py check  --download /data/ecod/sifts --created-since 2026-12-01
    python scripts/assign_uniprot_from_sifts.py assign --sifts pdb_chain_uniprot.tsv.gz \\
        --pdb-ids-file batch_pdbs.txt --changes changes.tsv [--commit]
    python scripts/assign_uniprot_from_sifts.py assign --download /data/ecod/sifts --all [--commit]
"""

import argparse
import logging
import os
import sys
from pathlib import Path

import psycopg2

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from pyecod_prod.database.uniprot_sifts import (  # noqa: E402
    ACTIONS, FILL, REPLACE, assign_uniprot_accessions, fetch_sifts, load_sifts,
)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

DB = dict(host="dione", port=45000, database="ecod_protein", user="ecod",
          password=os.environ.get("PGPASSWORD"))


def main():
    ap = argparse.ArgumentParser(description="Check or assign UniProt accessions from SIFTS")
    ap.add_argument("action", choices=["check", "assign"])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--sifts", help="local pdb_chain_uniprot.tsv(.gz)")
    src.add_argument("--download", metavar="DIR",
                     help="download today's SIFTS mapping into DIR (reused if already there)")
    ap.add_argument("--pdb-ids-file", help="one PDB id per line (a batch's entries)")
    ap.add_argument("--created-since", help="proteins.created_date >= DATE")
    ap.add_argument("--all", action="store_true", help="every PDB protein row")
    ap.add_argument("--changes", help="write changed rows (old/new accession) to this TSV")
    ap.add_argument("--commit", action="store_true", help="assign: write (default dry run)")
    args = ap.parse_args()

    pdb_ids = None
    if args.pdb_ids_file:
        pdb_ids = [l.split()[0] for l in open(args.pdb_ids_file) if l.strip()]
    if not (pdb_ids or args.created_since or args.all):
        ap.error("give --pdb-ids-file, --created-since and/or --all")
    if args.all and (pdb_ids or args.created_since):
        ap.error("--all cannot be combined with another selection")

    path = args.sifts or fetch_sifts(args.download)
    _, sifts = load_sifts(path)

    commit = args.action == "assign" and args.commit
    conn = psycopg2.connect(**DB)
    try:
        counts, changes = assign_uniprot_accessions(
            conn, sifts, pdb_ids=pdb_ids, created_since=args.created_since, dry_run=not commit,
            update=args.action == "assign")
    finally:
        conn.close()

    for k in ACTIONS:
        flag = "   FAIL" if args.action == "check" and counts[k] and k in (FILL, REPLACE) else ""
        logger.info(f"  {k:<14}{counts[k]:>9,}{flag}")
    if args.changes:
        with open(args.changes, "w") as out:
            out.write("protein_id\tsource_id\told_acc\tnew_acc\taction\n")
            for row in changes:
                out.write("\t".join("" if x is None else str(x) for x in row) + "\n")
        logger.info(f"Changes written to {args.changes}")
    if args.action == "check":
        if changes:
            logger.error(f"QC FAILED: {len(changes):,} chains lack their SIFTS accession")
            sys.exit(1)
        logger.info("QC passed")
    else:
        logger.info(f"{'COMMITTED' if commit else 'DRY RUN'}: {len(changes):,} rows")


if __name__ == "__main__":
    main()

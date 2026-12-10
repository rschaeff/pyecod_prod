"""Propagation must carry a T-group-only classification, and never write an unclassified domain.

get_representative_domains read f_group_assignments only, so a rep classified to T level
(t_group_only_assignments, no F row) came back with t_group None and members were given
domains with no classification. A rep whose f_group_id was malformed and had no t_group
did the same: q2_2026_v294 propagation left 7 such domains on dione.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pyecod_prod.database import cluster_propagation as cp  # noqa: E402
from test_propagation_idempotency import REP_DOMAIN, _QueueCursor, _propagator  # noqa: E402

T_ONLY = dict(REP_DOMAIN, f_group=None, t_group="2004.1.1", h_group="2004.1", x_group="2004")
NO_CLASS = dict(REP_DOMAIN, f_group="EPP00002397", t_group=None, h_group=None, x_group=None)
RANGES = [("B:1-100", "B:1-100")]



class TestRepresentativeQuery:
    def test_query_falls_back_to_t_group_only_assignments(self):
        cursor = _QueueCursor(fetchall=[])
        prop, _ = _propagator(cursor)
        prop.get_representative_domains("9abc", "A", "v_test")
        sql = cursor.executed[0]
        assert "t_group_only_assignments" in sql
        assert "COALESCE(fa.t_group_id, tg.t_group_id)" in sql
        assert "LIMIT 1" in sql  # several t-only rows per domain must not duplicate it

    def test_t_only_row_maps_to_t_group(self):
        row = (111, "e9abcA1", 222, "A:1-100", False, 0.9, None,
               None, "2004.1.1", "2004.1", "2004", None)
        prop, _ = _propagator(_QueueCursor(fetchall=[row]))
        [d] = prop.get_representative_domains("9abc", "A", "v_test")
        assert d["f_group"] is None and d["t_group"] == "2004.1.1"


class TestPropagateToMember:
    def test_t_only_rep_writes_t_group_only_assignment(self):
        cursor = _QueueCursor(fetchone=[(4242,), (0,), (999999,), (12345,)])
        prop, conn = _propagator(cursor)
        result = prop.propagate_to_member("9xyz", "B", [T_ONLY], "v_test",
                                          cp.PropagationTier.TIER1_AUTO, member_ranges=RANGES)
        assert result.success and result.domains_propagated == 1
        ins = cursor.inserts()
        assert any("t_group_only_assignments" in s for s in ins)
        assert not any("f_group_assignments" in s for s in ins)
        conn.commit.assert_called_once()

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_unclassified_rep_writes_nothing(self, dry_run):
        cursor = _QueueCursor(fetchone=[(4242,), (0,), (999999,), (12345,)])
        prop, conn = _propagator(cursor, dry_run=dry_run)
        result = prop.propagate_to_member("9xyz", "B", [REP_DOMAIN, NO_CLASS], "v_test",
                                          cp.PropagationTier.TIER1_AUTO,
                                          member_ranges=RANGES * 2)
        assert not result.success and result.domains_propagated == 0
        assert "222" in result.error
        assert cursor.executed == []
        conn.commit.assert_not_called()

    def test_malformed_f_group_with_t_group_falls_back(self):
        bad_f = dict(REP_DOMAIN, f_group="EPP00002397")
        cursor = _QueueCursor(fetchone=[(4242,), (0,), (999999,), (12345,)])
        prop, _ = _propagator(cursor)
        result = prop.propagate_to_member("9xyz", "B", [bad_f], "v_test",
                                          cp.PropagationTier.TIER1_AUTO, member_ranges=RANGES)
        assert result.success
        assert any("t_group_only_assignments" in s for s in cursor.inserts())

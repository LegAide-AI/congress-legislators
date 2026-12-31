"""Regression tests for Senate member names used by the committee scraper."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from committee_membership import build_senator_lookup

# A fixed copy, because senators leave legislators-current.yaml when their terms end.
DARLINE_GRAHAM = {
    "id": {"bioguide": "G000608"},
    "name": {"first": "Darline", "last": "Graham Nordone", "official_full": "Darline Graham"},
    "other_names": [{"last": "Graham"}],
    "terms": [{"type": "sen", "state": "SC", "start": "2026-07-14", "end": "2027-01-03"}],
}


class TestSenatorLookup(unittest.TestCase):
    def test_darline_graham_uses_senate_last_name(self):
        senators = build_senator_lookup([DARLINE_GRAHAM])

        self.assertIs(senators[("SC", "Graham")], DARLINE_GRAHAM)
        self.assertIs(senators[("SC", "Graham Nordone")], DARLINE_GRAHAM)


if __name__ == "__main__":
    unittest.main()

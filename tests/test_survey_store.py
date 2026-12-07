import tempfile
import unittest
from pathlib import Path
from qman.survey_store import read_snapshot, write_verified_snapshot

class SurveyStoreTests(unittest.TestCase):
    def test_fresh_and_stale_provenance(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "survey.json"
            write_verified_snapshot(p, records=[{"model": "example"}],
                                    source="https://example.org/models", verified_at=100)
            self.assertEqual(read_snapshot(p, now=105, max_age_seconds=10)["status"], "fresh")
            stale = read_snapshot(p, now=120, max_age_seconds=10)
            self.assertEqual(stale["status"], "stale")
            self.assertEqual(stale["data"]["verified_at_utc_epoch"], 100)
    def test_invalid_update_preserves_previous(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "survey.json"
            write_verified_snapshot(p, records=[], source="https://example.org", verified_at=100)
            before = p.read_bytes()
            with self.assertRaises(ValueError):
                write_verified_snapshot(p, records=[], source="unverified", verified_at=200)
            self.assertEqual(p.read_bytes(), before)

"""Regression tests for out-of-range recorded audit timestamps."""
import enum
import json
from pathlib import Path
import tempfile
import unittest

# Python 3.10 lacks the standard-library StrEnum added in 3.11.
if not hasattr(enum, "StrEnum"):
    class StrEnum(str, enum.Enum):
        def __str__(self):
            return self.value
    enum.StrEnum = StrEnum

from qman.consult_view import consult_resources, consultation_table
from qman.models import Account, Observation, Pool, Quality
from qman.store import Store


class AuditTimestampRangeTest(unittest.TestCase):
    def test_recorded_reset_rendering_is_readonly_and_unverified(self):
        for reset, rendered in ((1e30, "?"), (253402300800, "?"),
                                (1700005000, "11-14 23:36Z"), (None, "-")):
            with self.subTest(reset=reset), tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as tmp:
                path = Path(tmp) / "synthetic.sqlite"
                store = Store(path)
                try:
                    store.migrate()
                    store.add_provider("agy", "recorded", ())
                    store.put_account(Account("fixture", "agy", "fixture", (), (), (),
                                              enabled=False, authorized=False))
                    store.put_pool(Pool("fixture-pool", "fixture", (), "model_quota"))
                    store.observe(Observation("fixture-pool", 40, 100, reset, "manual_record",
                                              Quality.ESTIMATED, 1700000000, 300))
                finally:
                    store.close()
                before = path.read_bytes()
                readonly = Store(path, readonly=True)
                try:
                    result = consult_resources(readonly, provider="agy", profile="fixture",
                                               now=1700000002)
                    resource = result["resources"][0]
                    window = resource["windows"][0]
                    self.assertEqual(resource["quota_state"], "local_observation_unverified")
                    self.assertFalse(resource["identity_bound"])
                    self.assertFalse(resource["quota_read_current"])
                    self.assertFalse(result["dispatch_enabled"])
                    self.assertFalse(result["execution_authorized"])
                    self.assertIsNone(window["remaining_percent_current"])
                    self.assertEqual(json.loads(json.dumps(result))["resources"][0]["windows"][0]["resets_at_utc_epoch"], reset)
                    table = consultation_table(result)
                    row = next(line for line in table.splitlines() if line.startswith("agy "))
                    self.assertTrue(row.rstrip().endswith(f"{rendered:<12} yes"))
                finally:
                    readonly.close()
                self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

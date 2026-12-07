import unittest
from qman.model_inventory import inventory
from qman.models import Account

class FakeStore:
    def snapshot(self, *, now):
        return ([Account("writer", "claude", "writer", ("model-a",), (), (), enabled=False),
                 Account("work", "codex", "work", ("model-b",), (), ())], [], [], {})

class ModelInventoryTests(unittest.TestCase):
    def test_no_db_does_not_claim_catalog(self):
        result = inventory(provider="claude", now=100)
        self.assertFalse(result["model_eligibility_verified"])
        self.assertEqual(result["provider_catalog"][0]["status"], "not_collected")
        self.assertEqual(result["account_models"], [])

    def test_disabled_account_and_provider_scope(self):
        result = inventory(FakeStore(), provider="claude", now=100)
        self.assertEqual(len(result["account_models"]), 1)
        account = result["account_models"][0]
        self.assertEqual(account["operational_status"], "disabled_by_owner")
        self.assertFalse(account["access_verified"])

    def test_invalid_provider(self):
        with self.assertRaises(ValueError):
            inventory(provider="invalid")

if __name__ == "__main__":
    unittest.main()

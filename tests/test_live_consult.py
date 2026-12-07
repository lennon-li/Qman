import unittest
from unittest.mock import patch
import json
from pathlib import Path

import pytest

from qman.contract import validate
from qman.live_consult import consult_live

class LiveConsultTests(unittest.TestCase):
    def test_no_db_and_no_codex_refresh_without_consent(self):
        with patch('qman.live_consult.collect_profile') as collector, patch('qman.live_consult.native_quota', side_effect=ValueError('unavailable')):
            result = consult_live()
        collector.assert_not_called()
        self.assertFalse(result['database_used'])
        self.assertEqual({row['profile'] for row in result['agents']},
                         {'work', 'personal', 'research', 'review', 'assistant', 'writer', 'agy'})
        self.assertTrue(all(not row['live'] for row in result['agents']))

    def test_invalid_profile_rejected(self):
        with self.assertRaises(ValueError):
            consult_live(profile='../../secret')

    def test_no_sqlite_required(self):
        from qman.cli import main
        with patch('qman.live_consult.native_quota', side_effect=ValueError('unavailable')):
            self.assertEqual(main(['--db','/no/such/database','consult','--live','--provider','copilot']), 0)

@pytest.mark.parametrize("fraction, status", [(0.625, "ok"), (1.5, "unavailable")])
def test_agy_usage_uses_local_launcher_and_reports_group_windows(fraction, status):
    launcher = Path.home() / ".local/bin/agy"
    launcher.parent.mkdir(parents=True)
    payload = {
        "status": "SUCCESS", "conversation_id": "private-session",
        "command": {"name": "usage", "data": {"groups": [{"buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": fraction,
             "reset_time": "2027-01-01T00:00:00Z"},
            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1,
             "reset_time": "1970-01-01T00:00:00Z"},
        ]}]}},
    }
    launcher.write_text("#!/bin/sh\n"
                        '[ "$#:$1:$2" = 2:usage:--json ] || exit 1\n'
                        f"printf '%s\\n' '{json.dumps(payload)}'\n")
    launcher.chmod(0o700)

    result = consult_live(provider="agy", profile="agy")
    row, = result["resources"]
    assert validate(result) == []
    assert result["acquisition"]["attempted"] == 1
    assert row["status"] == status
    assert "private-session" not in json.dumps(result)
    if status == "ok":
        assert row["live"] is True and row["identity_bound"] is False
        assert row["quota_state"] == "client_reported_unverified"
        weekly, five_hour = row["windows"]
        assert weekly["bucket_id"] == "gemini-weekly"
        assert weekly["remaining_percent_at_observation"] == 62.5
        assert weekly["remaining_percent_current"] is None
        assert five_hour["resets_at_utc_epoch"] is None
    else:
        assert row["failure"]["reason"] == "malformed_response"
        assert row["windows"] == []


if __name__ == '__main__': unittest.main()

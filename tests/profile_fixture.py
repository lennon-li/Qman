"""Isolated provider labels and owner-plan fixtures for offline tests."""
from pathlib import Path


def write_profile_fixture(home):
    path = Path(home) / ".config/qman/config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('''
version = 1
[[profiles]]
id = "work"
provider = "codex"
home = "~/.codex"
[[profiles]]
id = "personal"
provider = "codex"
home = "~/.codex-personal"
[[profiles]]
id = "research"
provider = "codex"
home = "~/.codex-research"
[[profiles]]
id = "review"
provider = "codex"
home = "~/.codex-review"
[[profiles]]
id = "assistant"
provider = "copilot"
home = "~/.copilot-assistant"
executable = "~/.local/bin/assistant"
expected_login = "example-user"
[[profiles]]
id = "writer"
provider = "claude"
aliases = ["claude"]
[[profiles]]
id = "agy"
provider = "agy"
executable = "~/.local/bin/agy"

[[account_plan_facts]]
provider = "codex"
profile = "research"
plan_kind = "academic_research"
reset_windows = [{window = "weekly", duration_minutes = 10080}]
five_hour_window = false
source = "owner_reported"
confirmed_on = "2026-11-01"
provider_verified = false

[[account_plan_facts]]
provider = "copilot"
profile = "assistant"
plan_kind = "monthly_ai_credits"
reset_windows = [{window = "monthly"}]
five_hour_window = false
source = "owner_reported"
confirmed_on = "2026-11-01"
provider_verified = false
monthly_credit_allowance = {credits = 15000, native_bucket = "premium_interactions", native_limit_units = 15000, percentage_sufficient = true, absolute_balance_known = false}
''', encoding="utf-8")
    return path

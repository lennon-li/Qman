"""Audit regressions: billing SKU, payer, period, migration and account alias."""
import json
import sqlite3

import pytest

from qman.external_usage import (
    load_external_reports, load_external, parse_copilot_org,
    parse_copilot_user, parse_statusline, store_external
)
from qman.consult_view import consult_resources, consultation_table
from qman.models import Account
from qman.store import Store, MIGRATIONS

NOW = 1800000000


def report(principal="org-one", *, qty=9, month=10, product="Copilot",
           sku="Copilot AI Credits", unit="credits"):
    return {
        "organization": principal,
        "timePeriod": {"year": 2026, "month": month},
        "usageItems": [{
            "product": product, "sku": sku, "unitType": unit, "model": "GPT-X",
            "netQuantity": qty, "netAmount": "1.25", "grossAmount": "1.75"
        }],
    }


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "qman.sqlite"
    db = Store(path)
    db.migrate()
    yield db, path
    db.close()


def store_report(db, principal, month, now, qty=9):
    summary = parse_copilot_org(
        report(principal, month=month, qty=qty), principal, 2026, month)
    return store_external(
        db, provider="copilot", profile="assistant",
        source="github_org_ai_credit_usage",
        windows=[], billing=summary, now=now, stale_after=3600)


def test_noncredit_seat_is_not_summed_into_ai_credits(db):
    store, path = db
    billed = report(product="GitHub Copilot", sku="monthly seat", unit="users")
    billed["usageItems"].append(report()["usageItems"][0])
    parsed = parse_copilot_org(billed, "org-one", 2026, 10)
    assert parsed["usage_item_count"] == 1
    assert parsed["net_credit_quantity_reported"] == "9"
    assert parsed["net_billed_amount_usd_reported"] == "1.25"
    with pytest.raises(ValueError):
        parse_copilot_org(report(product="Copilot", sku="monthly seat",
                                 unit="users"), "org-one", 2026, 10)


def test_missing_billing_month_and_missing_numbers_never_become_zero(db):
    store, _ = db
    bad = report()
    bad["timePeriod"].pop("month")
    with pytest.raises(ValueError, match="month-verified"):
        parse_copilot_org(bad, "org-one", 2026, 10)
    for field in ("netQuantity", "netAmount", "grossAmount"):
        bad = report()
        bad["usageItems"][0].pop(field)
        with pytest.raises(ValueError, match="incomplete"):
            parse_copilot_org(bad, "org-one", 2026, 10)
        bad = report()
        bad["usageItems"][0][field] = None
        with pytest.raises(ValueError, match="incomplete"):
            parse_copilot_org(bad, "org-one", 2026, 10)
    # Empty usageItems means no billed usage rows; explicit zero is permitted.
    assert parse_copilot_org(
        {**report(), "usageItems": []}, "org-one", 2026, 10
    )["usage_item_count"] == 0


def test_identical_worker_profile_separate_billing_payers_and_periods(db):
    store, path = db
    assert store_report(store, "org-one", 10, NOW) == "applied"
    assert store_report(store, "org-two", 10, NOW+1, qty=22) == "applied"
    assert store_report(store, "org-one", 11, NOW+2, qty=33) == "applied"
    reports = load_external_reports(store, "copilot", "assistant", NOW+3)
    assert len(reports) == 3
    with pytest.raises(ValueError, match="multiple billing principals"):
        load_external(store, "copilot", "assistant", NOW+3)
    consulted = consult_resources(
        store, provider="copilot", profile="assistant", now=NOW+3
    )["resources"][0]
    assert consulted["quota_state"] == "billing_reports_multiple"
    assert consulted["cost"]["provider_report"] is None
    pays = consulted["cost"]["provider_reports"]
    assert {(p["principal"], p["period"]) for p in pays} == {
        ("org-one", "2026-10"), ("org-two", "2026-10"),
        ("org-one", "2026-11"),
    }
    assert {p["net_credits_used"] for p in pays} == {"9", "22", "33"}
    assert all(p["remaining_credits"] is None for p in pays)
    human = consultation_table(consult_resources(
        store, provider="copilot", profile="assistant", now=NOW+3))
    assert "org-one / 2026-10" in human
    assert "org-two / 2026-10" in human
    assert "org-one / 2026-11" in human
    assert "observed " in human and " / fresh;" in human


def test_older_report_cannot_rewrite_newer_for_same_principal(db):
    store, _ = db
    store_report(store, "org-one", 10, NOW+5, qty=40)
    assert store_report(store, "org-one", 10, NOW+3, qty=999) == "ignored_old"
    assert store_report(store, "org-two", 10, NOW+3, qty=10) == "applied"
    r = consult_resources(store, provider="copilot", now=NOW+6)["resources"][0]
    assert {p["net_credits_used"] for p in
            r["cost"]["provider_reports"]} == {"40", "10"}


def test_human_audit_expired_billing_explicitly_stale(db):
    store, _ = db
    store_report(store, "org-one", 10, NOW)
    output = consult_resources(store, provider="copilot", now=NOW+3601)
    p = output["resources"][0]["cost"]["provider_reports"][0]
    assert not p["fresh"]
    human = consultation_table(output)
    assert "org-one / 2026-10" in human and " / stale;" in human
    assert "remaining allowance unknown" in human


def test_personal_and_org_same_profile_never_conflate(db):
    store, _ = db
    store_report(store, "org-one", 10, NOW)
    personal = report("org-one")
    personal["user"] = "personal-user"
    personal.pop("organization")
    personal["usageItems"][0].update(
        product="Copilot AI Credits", sku="AI Credit", unitType="ai-credits")
    b = parse_copilot_user(personal, "personal-user", 2026, 10)
    store_external(store, provider="copilot", profile="assistant",
                   source="github_user_ai_credit_usage",
                   windows=[], billing=b, now=NOW+1)
    bills = consult_resources(store, provider="copilot",
                              profile="assistant", now=NOW+2)["resources"][0][
                                  "cost"]["provider_reports"]
    assert {(b["scope"], b["principal"]) for b in bills} == {
        ("personal_user", "personal-user"), ("organization", "org-one")}
    assert all(b["remaining_credits"] is None for b in bills)


def test_codex_registration_not_inferred_from_identity_binding(db):
    store, _ = db
    store.add_provider("codex", "mock")
    store.put_account(Account("personal", "codex", "Research Personal", (), (), ()))
    result = consult_resources(store, provider="codex",
                               profile="personal", now=NOW)
    personal = result["resources"][0]
    assert personal["display_name"] == "Research Personal"
    assert personal["account_registered"] is True
    assert personal["identity_bound"] is False
    research = consult_resources(store, provider="codex",
                             profile="research", now=NOW)["resources"][0]
    assert research["account_registered"] is False


def test_migration_retains_statuslines_and_quarantines_unattributed_copilot(tmp_path):
    filename = tmp_path / "old.sqlite"
    connection = sqlite3.connect(filename)
    try:
        connection.execute("CREATE TABLE schema_migration(version INTEGER PRIMARY KEY)")
        for n, statements in enumerate(MIGRATIONS[:-1], 1):
            for statement in statements:
                connection.execute(statement)
            connection.execute("INSERT INTO schema_migration VALUES (?)", (n,))
        from hashlib import sha256
        import json
        for provider, profile, source in (
            ("claude", "writer", "claude_statusline"),
            ("copilot", "assistant", "github_org_ai_credit_usage"),
        ):
            data = {"schema": 1, "provider": provider, "profile": profile,
                    "source": source, "observed_at": float(NOW),
                    "stale_after": 300.0, "windows": [], "billing": None}
            raw = json.dumps(data, sort_keys=True, separators=(",", ":"))
            connection.execute(
                "INSERT INTO external_usage VALUES (?,?,?,?,?,?,?)",
                (provider, profile, NOW, 300, source, raw,
                 sha256(raw.encode()).hexdigest()))
        connection.commit()
    finally:
        connection.close()
    store = Store(filename)
    try:
        store.migrate()
        assert load_external(store, "claude", "writer", NOW+1) is not None
        assert load_external_reports(store, "copilot", "assistant", NOW+1) == []
        assert store.db.execute(
            "SELECT count(*) FROM external_usage_legacy_unattributed"
        ).fetchone()[0] == 1
        assert store.db.execute(
            "SELECT count(*) FROM schema_migration"
        ).fetchone()[0] == len(MIGRATIONS)
    finally:
        store.close()


def test_foreign_provider_with_codex_profile_id_is_not_codex_registration(db):
    store, _ = db
    store.add_provider("claude", "local_statusline")
    store.put_account(Account("personal", "claude", "Claude called Personal", (), (), ()))
    res = consult_resources(store, provider="codex", profile="personal", now=NOW)[
        "resources"][0]
    assert res["account_registered"] is False
    assert res["identity_bound"] is False
    assert res["display_name"] != "Claude called Personal"
    assert res["quota_state"] == "unknown"

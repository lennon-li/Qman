"""Synthetic account bindings and ingestion; no native CLI or provider access."""
from dataclasses import replace
from hashlib import sha256
import json

import pytest

from qman.profiles import profile_ids

from qman import codex_monitor as m
from qman.cli import main
from qman.codex import normalize_codex_rate_limits
from qman.codex_collector import CollectionError, VerifiedRead
from qman.models import Account
from qman.store import Store

T = 1_800_000_000.0


def sample(profile="research", *, account=None, email=None, permission=True, at=T, used=25, ttl=300):
    identity = account or "backend-" + profile
    payload = {"accountId": identity, "ordinaryUsageAllowed": permission,
               "rateLimits": {}, "rateLimitsByLimitId": {"codex": {
                   "primary": {"usedPercent": used, "windowDurationMins": 300, "resetsAt": int(T+5000)},
                   "secondary": {"usedPercent": 45, "windowDurationMins": 10080, "resetsAt": int(T+9000)}}}}
    snapshot = normalize_codex_rate_limits(payload, input_kind="read", observed_at=at,
                                          stale_after=ttl, source="codex_app_server_0.163.0")
    return VerifiedRead(profile, identity, sha256((email or profile+"@example.test").encode()).hexdigest(), snapshot)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "qman.sqlite"
    store = Store(path)
    store.migrate()
    yield store, path
    store.close()


def test_all_profiles_bind_to_separate_monitor_only_accounts_and_preserve_windows(db, monkeypatch):
    store, _ = db
    monkeypatch.setattr(m, "collect_profile", lambda profile, **kwargs: sample(profile))
    monkeypatch.setattr(m.time, "time", lambda: T+1)
    result = m.collect(store, profile_ids("codex"), allow_managed_refresh=True, bind=True)
    assert result["all_succeeded"]
    rows = m.status(store, profile_ids("codex"), now=T+2)["accounts"]
    assert [r["profile"] for r in rows] == ["work", "personal", "research", "review"]
    assert all(r["identity_verified"] and r["current_quota_verified"] for r in rows)
    assert all(len(r["windows"]) == 2 for r in rows)
    assert rows[0]["windows"][1]["duration_mins"] == 10080
    assert rows[0]["windows"][1]["resets_at"] == T+9000
    for row in store.db.execute("SELECT data FROM account"):
        account = json.loads(row[0])
        assert account["authorized"] is False and account["enabled"] is False
        assert account["models"] == []
    for table in ("lease", "location", "pool", "observation", "event"):
        assert store.db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0
    persisted = "\n".join(store.db.iterdump())
    assert "@example.test" not in persisted and "backend-research" not in persisted
    assert "backend-work" not in persisted and "backend-personal" not in persisted
    assert "backend-review" not in persisted


def test_consent_and_initial_binding_required_before_network(db, monkeypatch):
    store, _ = db
    monkeypatch.setattr(m, "collect_profile", lambda *a, **kw: pytest.fail("client started"))
    with pytest.raises(CollectionError, match="consent"):
        m.collect(store, ("research",))
    result = m.collect(store, ("research",), allow_managed_refresh=True)
    assert result["results"][0]["reason"] == "binding_required"
    assert store.db.execute("SELECT count(*) FROM codex_account_state").fetchone()[0] == 0


@pytest.mark.parametrize("changes", [{"account": "other-backend"}, {"email": "other@example.test"}])
def test_identity_changes_cannot_rebind_even_with_bind_flag(db, changes):
    store, _ = db
    m.apply_read(store, sample(), bind=True, now=T+1)
    before = "\n".join(store.db.iterdump())
    with pytest.raises(CollectionError, match="account_mismatch"):
        m.apply_read(store, sample(at=T+2, **changes), bind=True, now=T+3)
    assert "\n".join(store.db.iterdump()) == before


def test_same_provider_identity_cannot_be_double_counted(db):
    store, _ = db
    m.apply_read(store, sample(), bind=True, now=T+1)
    with pytest.raises(CollectionError, match="duplicate_identity"):
        m.apply_read(store, sample("work", account="backend-research", email="research@example.test"), bind=True, now=T+1)
    assert store.db.execute("SELECT count(*) FROM account").fetchone()[0] == 1


def test_binding_and_ledger_are_one_atomic_transaction(db):
    store, _ = db
    read = sample()
    read = replace(read, snapshot=replace(read.snapshot, windows=(
        replace(read.snapshot.windows[0], source="bad-source"),)))
    with pytest.raises(ValueError):
        m.apply_read(store, read, bind=True, now=T+1)
    for table in ("provider", "account", "codex_profile_binding", "codex_account_state", "codex_collection_attempt"):
        assert store.db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0


@pytest.mark.parametrize("permission", [None, False, True])
def test_unknown_and_denied_permission_preserved(db, permission):
    store, _ = db
    m.apply_read(store, sample(permission=permission), bind=True, now=T+1)
    row = m.status(store, ("research",), now=T+2)["accounts"][0]
    assert row["permission"] is permission
    assert row["candidate_ready"] is (permission is True)
    assert row["current_quota_verified"] is True


def test_stale_data_and_delayed_response_do_not_gain_freshness(db):
    store, _ = db
    with pytest.raises(CollectionError, match="stale_read"):
        m.apply_read(store, sample(), bind=True, now=T+300)
    m.apply_read(store, sample(), bind=True, now=T+1)
    row = m.status(store, ("research",), now=T+300)["accounts"][0]
    assert row["current_quota_verified"] is False
    assert not row["fresh"] and not row["candidate_ready"]
    assert row["permission"] is None
    assert all(w["quota"] == "unknown" for w in row["windows"])
    assert row["windows"][0]["percent_used"] == 25


@pytest.mark.parametrize("reason,category", [("provider_error", "auth"), ("provider_error", "permission"),
                                          ("provider_error", "rate_limit"), ("transport_failed", "transport"),
                                          ("timeout", "transport"), ("provider_error", "unknown")])
def test_failed_collect_preserves_ledger_and_suppresses_previous_positive_status(db, monkeypatch, reason, category):
    store, _ = db
    m.apply_read(store, sample(), bind=True, now=T+1)
    previous = store.db.execute("SELECT state FROM codex_account_state").fetchone()[0]
    def fail(*args, **kwargs):
        raise CollectionError(reason, category)
    monkeypatch.setattr(m, "collect_profile", fail)
    monkeypatch.setattr(m.time, "time", lambda: T+2)
    result = m.collect(store, ("research",), allow_managed_refresh=True)
    assert not result["all_succeeded"]
    assert store.db.execute("SELECT state FROM codex_account_state").fetchone()[0] == previous
    row = m.status(store, ("research",), now=T+3)["accounts"][0]
    assert row["last_attempt"]["category"] == category
    assert not row["candidate_ready"] and not row["current_quota_verified"]
    assert row["windows"][0]["quota"] == "unknown"


def test_exhaustion_survives_failure_and_success_can_recover(db, monkeypatch):
    store, _ = db
    m.apply_read(store, sample(used=100), bind=True, now=T+1)
    monkeypatch.setattr(m, "collect_profile", lambda *a, **kw: (_ for _ in ()).throw(CollectionError("timeout", "transport")))
    monkeypatch.setattr(m.time, "time", lambda: T+2)
    m.collect(store, ("research",), allow_managed_refresh=True)
    assert m.status(store, ("research",), now=T+3)["accounts"][0]["state"] == "exhausted"
    m.apply_read(store, sample(at=T+4), now=T+5)
    assert m.status(store, ("research",), now=T+6)["accounts"][0]["candidate_ready"]


def test_existing_account_routing_flags_are_unchanged(db):
    store, _ = db
    store.add_provider("codex", "original", ("original-cap",))
    store.put_account(Account("research", "codex", "existing-research", ("model-a",), ("host",),
                              ("codex",), enabled=True, authorized=True))
    before = store.db.execute("SELECT data FROM account").fetchone()[0]
    provider = tuple(store.db.execute("SELECT * FROM provider").fetchone())
    m.apply_read(store, sample(), bind=True, now=T+1)
    assert store.db.execute("SELECT data FROM account").fetchone()[0] == before
    assert tuple(store.db.execute("SELECT * FROM provider").fetchone()) == provider


def test_unknown_local_provider_is_rejected_before_client(db, monkeypatch):
    store, _ = db
    store.add_provider("other", "other", ())
    store.put_account(Account("research", "other", "research", (), (), ()))
    monkeypatch.setattr(m, "collect_profile", lambda *a, **kw: pytest.fail("client started"))
    result = m.collect(store, ("research",), allow_managed_refresh=True, bind=True)
    assert result["results"][0]["reason"] == "account_not_codex"


def test_cli_collect_and_read_only_status(db, monkeypatch, capsys):
    store, path = db
    monkeypatch.setattr(m, "collect_profile", lambda profile, **kwargs: sample(profile))
    monkeypatch.setattr(m.time, "time", lambda: T+1)
    assert main(["--db", str(path), "codex", "collect", "--allow-managed-refresh", "--bind"]) == 0
    assert json.loads(capsys.readouterr().out)["all_succeeded"]
    before = "\n".join(store.db.iterdump())
    monkeypatch.setattr(m, "collect_profile", lambda *a, **kw: pytest.fail("status performed a live read"))
    assert main(["--db", str(path), "codex", "status"]) == 0
    output = capsys.readouterr().out
    assert [row["profile"] for row in json.loads(output)["accounts"]] == list(profile_ids("codex"))
    assert "backend-research" not in output and "@example.test" not in output
    assert "\n".join(store.db.iterdump()) == before


def test_status_missing_binding_is_unknown_and_does_not_register(db):
    store, _ = db
    result = m.status(store, ("research",), now=T)
    assert result["accounts"][0]["state"] == "unbound"
    assert not result["accounts"][0]["current_quota_verified"]
    assert store.db.execute("SELECT count(*) FROM account").fetchone()[0] == 0


def test_bound_account_mismatch_is_recorded_without_replacing_the_identity(db, monkeypatch):
    store, _ = db
    m.apply_read(store, sample(), bind=True, now=T+1)
    before = tuple(store.db.execute("SELECT * FROM codex_profile_binding").fetchone())
    monkeypatch.setattr(m, "collect_profile", lambda *args, **kwargs: sample(account="wrong", at=T+2))
    monkeypatch.setattr(m.time, "time", lambda: T+3)
    result = m.collect(store, ("research",), allow_managed_refresh=True, bind=True)
    assert result["results"][0]["reason"] == "account_mismatch"
    assert tuple(store.db.execute("SELECT * FROM codex_profile_binding").fetchone()) == before
    row = m.status(store, ("research",), now=T+4)["accounts"][0]
    assert not row["current_quota_verified"]
    assert row["windows"][0]["percent_used"] == 25


def test_corrupt_binding_cannot_supply_identity(db):
    store, _ = db
    m.apply_read(store, sample(), bind=True, now=T+1)
    store.db.execute("UPDATE codex_profile_binding SET provider_digest=?", ("0"*64,))
    with pytest.raises(ValueError, match="invalid Codex profile binding"):
        m.status(store, ("research",), now=T+2)

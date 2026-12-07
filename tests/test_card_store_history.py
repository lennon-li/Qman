import hashlib
import json
import os

import pytest

from qman.card_store import update_file
from qman.model_cards import load_model_cards, MAX_MODEL_CARDS_BYTES


def test_card_update_keeps_private_content_addressed_previous_snapshot(tmp_path):
    target = tmp_path / "model-cards.json"
    original = json.dumps(load_model_cards()).encode()
    target.write_bytes(original)

    def update(cards):
        cards["as_of"] = "2026-11-27"
        return cards, {"status": "updated"}

    assert update_file(target, update)["status"] == "updated"
    backup = tmp_path / "card-history" / (hashlib.sha256(original).hexdigest() + ".json")
    assert backup.read_bytes() == original
    assert backup.stat().st_mode & 0o077 == 0
    assert backup.parent.stat().st_mode & 0o077 == 0


def test_rejects_symlinked_history_directory_without_changing_catalog(tmp_path):
    target = tmp_path / "model-cards.json"
    original = json.dumps(load_model_cards()).encode()
    target.write_bytes(original)
    (tmp_path / "card-history").symlink_to(tmp_path, target_is_directory=True)

    def update(cards):
        cards["as_of"] = "2026-11-27"
        return cards, {}

    with pytest.raises(ValueError):
        update_file(target, update)
    assert target.read_bytes() == original


def test_unchanged_cards_do_not_create_history(tmp_path):
    target = tmp_path / "model-cards.json"
    target.write_text(json.dumps(load_model_cards()))
    update_file(target, lambda cards: (cards, {}))
    assert not (tmp_path / "card-history").exists()


def test_oversized_catalog_is_rejected_before_update(tmp_path, monkeypatch):
    target = tmp_path / "model-cards.json"
    target.write_bytes(b"x" * (MAX_MODEL_CARDS_BYTES + 1))
    monkeypatch.setattr(type(target), "read_bytes", lambda self: (_ for _ in ()).throw(
        AssertionError("unbounded read is forbidden")))
    with pytest.raises(ValueError):
        update_file(target, lambda cards: (cards, {}))
    assert not (tmp_path / "card-history").exists()


def test_interrupted_history_write_does_not_poison_later_refresh(tmp_path, monkeypatch):
    target = tmp_path / "model-cards.json"
    original = json.dumps(load_model_cards()).encode()
    target.write_bytes(original)
    real_fsync = os.fsync
    calls = 0

    def interrupted(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk interrupted")
        return real_fsync(fd)

    def update(cards):
        cards["as_of"] = "2026-11-27"
        return cards, {}

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupted)
        with pytest.raises(OSError):
            update_file(target, update)
    assert target.read_bytes() == original
    history = tmp_path / "card-history"
    assert not list(history.glob("*.json"))
    update_file(target, update)
    assert list(history.glob("*.json"))

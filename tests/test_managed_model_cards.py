import json
from pathlib import Path

import pytest

from qman.model_cards import card_reference, default_model_cards_path, load_model_cards


def test_managed_cards_are_consumed_by_default_without_mutating_package(tmp_path, monkeypatch):
    packaged = load_model_cards()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    target = tmp_path / ".local/state/qman/model-cards.json"
    target.parent.mkdir(parents=True, mode=0o700)
    target.parent.parent.chmod(0o700)
    target.parent.parent.parent.chmod(0o700)
    target.parent.chmod(0o700)
    payload = dict(packaged)
    payload["as_of"] = "2026-11-27"
    target.write_text(json.dumps(payload))
    target.chmod(0o600)
    assert default_model_cards_path() == target
    assert load_model_cards()["as_of"] == "2026-11-27"
    assert card_reference()["source_scope"] == "qman_managed"


def test_invalid_managed_catalog_does_not_silently_fall_back(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    target = tmp_path / ".local/state/qman/model-cards.json"
    target.parent.mkdir(parents=True, mode=0o700)
    target.parent.parent.chmod(0o700)
    target.parent.parent.parent.chmod(0o700)
    target.parent.chmod(0o700)
    target.write_text("bad json")
    target.chmod(0o600)
    with pytest.raises(ValueError):
        load_model_cards()


def test_untrusted_managed_catalog_permissions_are_rejected(tmp_path, monkeypatch):
    packaged = load_model_cards()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    target = tmp_path / ".local/state/qman/model-cards.json"
    target.parent.mkdir(parents=True, mode=0o700)
    target.parent.parent.chmod(0o700)
    target.parent.parent.parent.chmod(0o700)
    target.parent.chmod(0o777)
    target.write_text(json.dumps(packaged))
    target.chmod(0o600)
    with pytest.raises(ValueError):
        load_model_cards()

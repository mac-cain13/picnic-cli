"""Config tests: auth_key precedence, rotation persistence, JWT helpers, races."""

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
from support import make_jwt

from picnic_cli import config


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    monkeypatch.delenv("PICNIC_AUTH_KEY", raising=False)


# ── auth_key resolution: session file is the home; --auth-key overrides ───────
def test_flag_beats_session():
    config.save_session({"auth_key": "SESSION"})
    settings = config.resolve_settings({"auth_key": "FLAG"})
    assert (settings.auth_key, settings.auth_source) == ("FLAG", "flag")


def test_session_is_the_source():
    config.save_session({"auth_key": "ROTATED"})
    settings = config.resolve_settings({})
    assert (settings.auth_key, settings.auth_source) == ("ROTATED", "session")


def test_env_var_is_ignored_for_auth(monkeypatch):
    """PICNIC_AUTH_KEY was removed — the token lives only in the session file."""
    monkeypatch.setenv("PICNIC_AUTH_KEY", "ENV")
    settings = config.resolve_settings({})
    assert (settings.auth_key, settings.auth_source) == (None, "none")


def test_none_when_no_auth_anywhere():
    settings = config.resolve_settings({})
    assert (settings.auth_key, settings.auth_source) == (None, "none")


# ── Rotation persistence merges, never clobbers non-auth fields ───────────────
def test_persist_rotated_auth_preserves_other_fields():
    config.save_session({"auth_key": "OLD", "user_id": "u1", "country": "NL"})
    config.persist_rotated_auth("NEW")
    stored = config.load_session()
    assert stored["auth_key"] == "NEW"
    assert stored["user_id"] == "u1" and stored["country"] == "NL"
    assert "auth_rotated_at" in stored


def test_clear_auth_drops_key_and_rotation_stamp():
    config.save_session({"auth_key": "K", "auth_rotated_at": "x", "user_id": "u1"})
    config.clear_auth()
    stored = config.load_session()
    assert "auth_key" not in stored and "auth_rotated_at" not in stored
    assert stored["user_id"] == "u1"


# ── Read-only JWT helpers (observability only) ───────────────────────────────
def test_jwt_helpers_decode_claims():
    exp = int((datetime.now(timezone.utc) + timedelta(days=100)).timestamp())
    token = make_jwt(exp=exp)
    assert config.jwt_claims(token)["exp"] == exp
    assert abs(config.auth_days_left(token) - 100) < 1
    assert config.auth_expiry(token).year >= 2026


@pytest.mark.parametrize("junk", [None, "", "not-a-jwt", "a.b", "a.!!!.c"])
def test_jwt_helpers_are_safe_on_garbage(junk):
    assert config.jwt_claims(junk) == {}
    assert config.auth_expiry(junk) is None
    assert config.auth_days_left(junk) is None


# ── Concurrent writers can't corrupt the session file ────────────────────────
def test_concurrent_saves_never_corrupt(tmp_path):
    config.save_session({"auth_key": "SEED", "user_id": "u1"})
    errors = []

    def writer(i):
        try:
            for _ in range(40):
                config.save_session({"auth_key": f"T{i}", "user_id": "u1"})
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def reader():
        for _ in range(200):
            data = config.load_session()
            # A torn read would surface as {} or a dict missing user_id.
            if data and "auth_key" in data and data.get("user_id") != "u1":
                errors.append(AssertionError(f"torn read: {data!r}"))

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(12)]
    threads += [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    final = config.load_session()
    assert final["user_id"] == "u1" and final["auth_key"].startswith("T")

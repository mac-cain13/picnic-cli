"""Route-contract tests — the endpoint knowledge, locked down.

Each case drives a real command function with a recording FakeSession and
asserts the exact (method, path, body, picnic) it would send. If a route
regresses, exactly one line here fails and points at the fix in commands.py.
"""

import hashlib
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from support import FakeResponse, FakeSession, make_jwt, make_settings

from picnic_cli import commands, config
from picnic_cli.commands import Args
from picnic_cli.http import PicnicError

# name, argv, method, path, body, picnic
CASES = [
    # App
    ("bootstrap", [], "GET", "/bootstrap", None, False),
    ("page", ["home_page_root"], "GET", "/pages/home_page_root", None, True),
    ("deeplink", ["picnic://x"], "POST", "/deeplink/resolve", {"url": "picnic://x"}, True),
    # User
    ("user", [], "GET", "/user", None, False),
    ("user-info", [], "GET", "/user-info", None, False),
    ("profile", [], "GET", "/profile-menu?fetch_mgm=true", None, True),
    ("feedback", ["hi there"], "POST", "/user/suggestion", {"suggestion": "hi there"}, False),
    # Catalog
    ("search", ["affligem blond"], "GET",
     "/pages/search-page-results?search_term=affligem%20blond", None, True),
    ("suggest", ["melk"], "GET", "/suggest?search_term=melk", None, False),
    ("product", ["s1001"], "GET",
     "/pages/product-details-page-root?id=s1001&show_category_action=true"
     "&show_remove_from_purchases_page_action=true", None, True),
    ("article", ["s1001"], "GET", "/articles/s1001", None, False),
    # Cart
    ("cart", [], "GET", "/cart", None, True),
    ("cart-add", ["s1001"], "POST", "/cart/add_product",
     {"product_id": "s1001", "count": 1}, True),
    ("cart-add", ["s1001", "3"], "POST", "/cart/add_product",
     {"product_id": "s1001", "count": 3}, True),
    ("cart-add-many", ["s1:2", "s2:1"], "POST", "/cart/products/add",
     {"s1": 2, "s2": 1}, True),
    ("cart-remove", ["s1001", "2"], "POST", "/cart/remove_product",
     {"product_id": "s1001", "count": 2}, True),
    ("cart-clear", [], "POST", "/cart/clear", None, True),
    ("cart-remove-group", ["g1"], "POST", "/cart/remove_group", {"group_id": "g1"}, True),
    ("slots", [], "GET", "/cart/delivery_slots", None, False),
    ("set-slot", ["slot9"], "POST", "/cart/set_delivery_slot", {"slot_id": "slot9"}, True),
    ("min-order", [], "GET", "/user-slot-minimum-order-value/minimum", None, True),
    ("order-status", ["o1"], "GET", "/cart/checkout/order/o1/status", None, False),
    ("confirm-order", ["o1"], "POST", "/cart/checkout/order/o1/confirm", None, False),
    ("reorder", ["o1", "o2"], "POST", "/cart/add_orders", ["o1", "o2"], True),
    # Delivery
    ("deliveries", [], "POST", "/deliveries/summary", [], False),
    ("deliveries", ["CURRENT", "COMPLETED"], "POST", "/deliveries/summary",
     ["CURRENT", "COMPLETED"], False),
    ("delivery", ["d1"], "GET", "/deliveries/d1", None, False),
    ("delivery-position", ["d1"], "GET", "/deliveries/d1/position", None, True),
    ("delivery-scenario", ["d1"], "GET", "/deliveries/d1/scenario", None, True),
    ("delivery-cancel", ["d1"], "POST", "/order/delivery/d1/cancel", None, False),
    ("delivery-rate", ["d1", "8"], "POST", "/deliveries/d1/rating", {"rating": 8}, False),
    ("delivery-invoice", ["d1"], "POST", "/deliveries/d1/resend_invoice_email", None, False),
    # Payment
    ("payment-profile", [], "GET", "/payment-profile", None, True),
    ("wallet", [], "POST", "/wallet/transactions", {"page_number": 1}, False),
    ("wallet", ["2"], "POST", "/wallet/transactions", {"page_number": 2}, False),
    ("wallet-tx", ["w1"], "GET", "/wallet/transactions/w1", None, False),
    # Consent
    ("consent-settings", [], "GET", "/consents/settings-page", None, False),
    ("consent-settings", ["--general"], "GET", "/consents/general/settings-page", None, False),
    ("consents-general", [], "GET", "/consents/general", None, False),
    # Content
    ("faq", [], "GET", "/content/faq", None, True),
    ("search-empty-state", [], "GET", "/content/search_empty_state", None, True),
    # Customer service
    ("cs-contact", [], "GET", "/cs-contact-info", None, True),
    ("messages", [], "GET", "/messages", None, True),
    ("messages", ["--position", "MESSAGE_BAR,OVERLAY"], "GET",
     "/messages?display_position=MESSAGE_BAR&display_position=OVERLAY", None, True),
    ("reminders", [], "GET", "/reminders", None, True),
    ("parcels", [], "GET", "/parcels", None, True),
    # Recipe
    ("recipes-page", [], "GET", "/pages/meals-page-root", None, True),
    ("cookbook", [], "GET", "/pages/cookbook-page-content", None, True),
    ("recipe", ["r1"], "GET",
     "/pages/selling-group-details-page?selling_group_id=r1", None, True),
    ("meal-assign", ["sg1", "--day", "0", "--portions", "4"], "POST",
     "/pages/task/assign-selling-group-to-basket",
     {"payload": {"selling_group_id": "sg1", "day_offset": 0, "portions": 4}}, True),
    ("meal-assign", ["sg1"], "POST", "/pages/task/assign-selling-group-to-basket",
     {"payload": {"selling_group_id": "sg1"}}, True),
    ("meal-portions", ["sg1", "2", "4"], "POST",
     "/pages/task/update-selling-group-number-of-portions-task",
     {"payload": {"selling_group_id": "sg1", "day_offset": 2, "portions": 4}}, True),
    ("meal-remove", ["sg1"], "POST", "/pages/task/remove-selling-group-from-basket",
     {"payload": {"selling_group_id": "sg1"}}, True),
    # Store / referral
    ("my-store", [], "GET", "/my_store?depth=0", None, False),
    ("my-store", ["2"], "GET", "/my_store?depth=2", None, False),
    ("mgm", [], "GET", "/mgm", None, False),
    # Auth (request-based)
    ("generate-2fa", [], "POST", "/user/2fa/generate", {"channel": "SMS"}, True),
    ("generate-2fa", ["EMAIL"], "POST", "/user/2fa/generate", {"channel": "EMAIL"}, True),
    ("phone-generate", ["+31600"], "POST", "/user/phone_verification/generate",
     {"phone_number": "+31600"}, False),
    ("phone-verify", ["+31600", "123"], "POST", "/user/phone_verification/verify",
     {"otp": "123", "phone_number": "+31600"}, False),
    # Generic escape hatch
    ("raw", ["get", "/foo"], "GET", "/foo", None, False),
    ("raw", ["POST", "/foo", "--body", '{"a": 1}', "--picnic"], "POST", "/foo",
     {"a": 1}, True),
]


@pytest.mark.parametrize("name,argv,method,path,body,picnic", CASES,
                         ids=[f"{c[0]}:{'|'.join(c[1])}" for c in CASES])
def test_route_contract(name, argv, method, path, body, picnic):
    session = FakeSession()
    commands.COMMANDS[name](session, Args(argv))
    assert session.call == {"method": method, "path": path, "body": body,
                            "picnic": picnic, "extra_headers": None}


def test_recipe_save_sends_timestamp():
    session = FakeSession()
    commands.COMMANDS["recipe-save"](session, Args(["r1"]))
    call = session.call
    assert call["path"] == "/pages/task/recipe-saving"
    assert call["picnic"] is True
    payload = call["body"]["payload"]
    assert payload["recipe_id"] == "r1"
    assert isinstance(payload["saved_at"], str) and payload["saved_at"]


def test_recipe_unsave_sends_null_timestamp():
    session = FakeSession()
    commands.COMMANDS["recipe-unsave"](session, Args(["r1"]))
    assert session.call["body"] == {"payload": {"recipe_id": "r1", "saved_at": None}}


def test_recipe_save_timestamp_matches_js_toisostring():
    session = FakeSession()
    commands.COMMANDS["recipe-save"](session, Args(["r1"]))
    saved_at = session.call["body"]["payload"]["saved_at"]
    # e.g. 2026-07-02T12:34:56.789Z — millisecond precision, trailing Z, no offset.
    assert saved_at.endswith("Z")
    assert "+00:00" not in saved_at
    assert saved_at.count(".") == 1 and len(saved_at.split(".")[1]) == 4  # 'mmmZ'


# ── Commands that read response headers / persist the session ────────────────
def test_login_hashes_password_and_stores_key(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    session = FakeSession(
        response={"user_id": "u1", "second_factor_authentication_required": False},
        send_response=FakeResponse(
            {"user_id": "u1", "second_factor_authentication_required": False},
            headers={"x-picnic-auth": "AUTHKEY"}))
    data = commands.COMMANDS["login"](session, Args(["me@x.nl", "hunter2"]))

    assert session.call["path"] == "/user/login"
    assert session.call["body"] == {
        "key": "me@x.nl",
        "secret": hashlib.md5(b"hunter2").hexdigest(),
        "client_id": config.CLIENT_ID,
    }
    assert session.settings.auth_key == "AUTHKEY"
    assert config.load_session()["auth_key"] == "AUTHKEY"
    assert data["user_id"] == "u1"


def test_login_password_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    monkeypatch.setenv("PICNIC_PASSWORD", "fromenv")
    session = FakeSession(send_response=FakeResponse({}, headers={"x-picnic-auth": "K"}))
    commands.COMMANDS["login"](session, Args(["me@x.nl"]))
    assert session.call["body"]["secret"] == hashlib.md5(b"fromenv").hexdigest()


def test_login_missing_password_is_usage_error(monkeypatch):
    monkeypatch.delenv("PICNIC_PASSWORD", raising=False)
    with pytest.raises(PicnicError) as excinfo:
        commands.COMMANDS["login"](FakeSession(), Args(["me@x.nl"]))
    assert excinfo.value.code == "usage"
    assert excinfo.value.exit_code == 2


def test_login_no_auth_key_without_2fa_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    session = FakeSession(send_response=FakeResponse(
        {"second_factor_authentication_required": False}, headers={}))
    with pytest.raises(PicnicError) as excinfo:
        commands.COMMANDS["login"](session, Args(["me@x.nl", "pw"]))
    assert excinfo.value.code == "login_failed"
    assert excinfo.value.exit_code == 3
    assert "auth_key" not in config.load_session()


def test_login_2fa_required_without_key_does_not_raise(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    session = FakeSession(send_response=FakeResponse(
        {"second_factor_authentication_required": True}, headers={}))
    data = commands.COMMANDS["login"](session, Args(["me@x.nl", "pw"]))
    assert data["second_factor_authentication_required"] is True
    assert session.settings.auth_key is None  # key arrives later via verify-2fa


def test_verify_2fa_stores_upgraded_key(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    session = FakeSession(send_response=FakeResponse(None, headers={"x-picnic-auth": "UP"}))
    result = commands.COMMANDS["verify-2fa"](session, Args(["999111"]))
    assert session.call == {"method": "POST", "path": "/user/2fa/verify",
                            "body": {"otp": "999111"}, "picnic": True,
                            "extra_headers": None}
    assert session.settings.auth_key == "UP"
    assert config.load_session()["auth_key"] == "UP"
    assert result == {"status": "ok", "authenticated": True}


def test_verify_2fa_without_key_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    session = FakeSession(send_response=FakeResponse(None, headers={}))
    with pytest.raises(PicnicError) as excinfo:
        commands.COMMANDS["verify-2fa"](session, Args(["1"]))
    assert excinfo.value.code == "login_failed"


def test_logout_clears_local_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    config.save_session({"auth_key": "OLD", "user_id": "u1"})
    session = FakeSession(response=None)
    result = commands.COMMANDS["logout"](session, Args([]))
    assert session.call["path"] == "/user/logout"
    assert "auth_key" not in config.load_session()
    assert result == {"status": "logged_out"}


def test_logout_clears_local_auth_even_when_server_rejects(tmp_path, monkeypatch):
    """A dead key the server 401s on must still be dropped locally."""
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    config.save_session({"auth_key": "DEAD", "user_id": "u1"})

    class Failing:
        settings = make_settings(auth_key="DEAD")

        def request(self, *a, **k):
            raise PicnicError("unauthorized", "no", status=401, exit_code=3)

    result = commands.COMMANDS["logout"](Failing(), Args([]))
    assert "auth_key" not in config.load_session()
    assert result == {"status": "logged_out"}


def test_image_writes_file(tmp_path):
    out = tmp_path / "img.png"
    session = FakeSession(send_response=FakeResponse(
        body=b"PNGBYTES", headers={"Content-Type": "image/png"}))
    result = commands.COMMANDS["image"](
        session, Args(["img123", "small", "--out", str(out)]))
    assert out.read_bytes() == b"PNGBYTES"
    assert result == {"path": str(out), "bytes": 8, "content_type": "image/png"}
    assert session.call["path"].endswith("/static/images/img123/small.png")
    assert "/api/" not in session.call["path"]


def test_image_default_returns_data_uri():
    session = FakeSession(send_response=FakeResponse(body=b"PNG"))
    result = commands.COMMANDS["image"](session, Args(["img123"]))
    assert result.startswith("data:image/png;base64,")
    assert session.call["path"].endswith("/static/images/img123/medium.png")


def test_cs_contact_public_uses_public_api(monkeypatch):
    session = FakeSession(send_response=FakeResponse({"email": "x"}))
    commands.COMMANDS["cs-contact-public"](session, Args(["DE"]))
    assert "/public-api/" in session.call["path"]
    assert session.call["extra_headers"] == {"picnic-country": "DE"}


def test_raw_no_auth_strips_key():
    session = FakeSession(make_settings(auth_key="SECRET"))
    commands.COMMANDS["raw"](session, Args(["GET", "/x", "--no-auth"]))
    assert session.settings.auth_key is None


def test_whoami_reports_status_without_leaking_key(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    config.save_session({"auth_key": "SECRETKEY", "user_id": "u1"})
    session = FakeSession(make_settings(auth_key="SECRETKEY"))
    result = commands.COMMANDS["whoami"](session, Args([]))
    assert result["authenticated"] is True
    assert result["user_id"] == "u1"
    assert {"country", "api_version", "url", "session_file"} <= result.keys()
    # The raw key must never appear in the output.
    assert "SECRETKEY" not in json.dumps(result)


def test_whoami_reports_token_runway(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    exp = int((datetime.now(timezone.utc) + timedelta(days=100)).timestamp())
    token = make_jwt(exp=exp)
    config.save_session({"auth_key": token, "user_id": "u1",
                         "auth_rotated_at": "2026-07-02T00:00:00Z"})
    session = FakeSession(make_settings(auth_key=token))
    session.settings.auth_source = "session"
    result = commands.COMMANDS["whoami"](session, Args([]))
    assert result["auth_source"] == "session"
    assert 98 <= result["auth_days_left"] <= 100
    assert result["auth_expires"].endswith("Z")
    assert result["auth_rotated_at"] == "2026-07-02T00:00:00Z"
    assert token not in json.dumps(result)          # still never leaks the token


def test_logout_disables_rotation_capture(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    config.save_session({"auth_key": "OLD"})
    session = FakeSession(response=None)
    session.persist_rotations = True
    commands.COMMANDS["logout"](session, Args([]))
    assert session.persist_rotations is False       # sign-out never re-captures


def test_auth_import_seeds_session_from_arg(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    exp = int((datetime.now(timezone.utc) + timedelta(days=180)).timestamp())
    token = make_jwt(exp=exp)
    result = commands.COMMANDS["auth-import"](FakeSession(), Args([token]))
    assert config.load_session()["auth_key"] == token   # lands in the session file
    assert result["auth_source"] == "session"
    assert 178 <= result["auth_days_left"] <= 180


def test_auth_import_reads_stdin_when_no_arg(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    monkeypatch.setattr("sys.stdin", io.StringIO("TOKENXYZ\n"))
    commands.COMMANDS["auth-import"](FakeSession(), Args([]))
    assert config.load_session()["auth_key"] == "TOKENXYZ"


def test_auth_import_requires_a_token(tmp_path, monkeypatch):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    with pytest.raises(PicnicError) as exc:
        commands.COMMANDS["auth-import"](FakeSession(), Args([]))
    assert exc.value.exit_code == 2


# ── Args parser edge cases ───────────────────────────────────────────────────
def test_args_equals_form_option():
    args = Args(["--body={\"a\":1}"])
    assert args.opt("body") == '{"a":1}'


def test_args_missing_required_positional():
    with pytest.raises(PicnicError) as excinfo:
        Args([]).pos(0, "thing")
    assert excinfo.value.code == "usage"


def test_cart_add_many_rejects_bad_pair():
    with pytest.raises(PicnicError) as excinfo:
        commands.COMMANDS["cart-add-many"](FakeSession(), Args(["s1"]))
    assert excinfo.value.code == "usage"

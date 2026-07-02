"""Transport tests: request construction, header signing, error mapping."""

import json

import pytest
from support import (FakeHTTPResponse, http_error, make_settings, opener_raising,
                     opener_returning)

from picnic_cli import config
from picnic_cli.http import PicnicError, PicnicSession, parse_body


def _session(**overrides):
    return PicnicSession(make_settings(**overrides))


# ── URL construction ────────────────────────────────────────────────────────
def test_relative_path_is_prefixed_with_base_url():
    req = _session().build_request("GET", "/cart")
    assert req.full_url == (
        "https://storefront-prod.nl.picnicinternational.com/api/15/cart")


def test_path_without_leading_slash_still_joins():
    req = _session().build_request("GET", "cart")
    assert req.full_url.endswith("/api/15/cart")


def test_absolute_url_is_used_verbatim():
    req = _session().build_request("GET", "https://cdn.example/x.png")
    assert req.full_url == "https://cdn.example/x.png"


def test_country_changes_host_and_language():
    session = _session(country="DE")
    req = session.build_request("GET", "/cart")
    assert "storefront-prod.de." in req.full_url
    assert req.headers["Accept-language"] == "de"


# ── Headers ─────────────────────────────────────────────────────────────────
def test_base_headers_have_no_auth_when_unauthenticated():
    req = _session().build_request("GET", "/cart")
    assert "x-picnic-auth" not in {k.lower(): v for k, v in req.headers.items()}
    assert req.headers["User-agent"] == "okhttp/4.9.0"


def test_auth_header_present_when_key_set():
    req = _session(auth_key="KEY123").build_request("GET", "/cart")
    assert req.headers["X-picnic-auth"] == "KEY123"


def test_picnic_headers_only_when_requested():
    plain = _session().build_request("GET", "/cart")
    assert "X-picnic-agent" not in plain.headers
    with_picnic = _session().build_request("GET", "/cart", picnic=True)
    assert with_picnic.headers["X-picnic-agent"] == config.DEFAULT_AGENT
    assert with_picnic.headers["X-picnic-did"] == config.DEFAULT_DEVICE_ID


def test_extra_headers_merge_in():
    req = _session().build_request("GET", "/x", extra_headers={"picnic-country": "NL"})
    assert req.headers["Picnic-country"] == "NL"


# ── Body ────────────────────────────────────────────────────────────────────
def test_body_is_json_encoded_bytes():
    req = _session().build_request("POST", "/x", body={"a": 1})
    assert req.method == "POST"
    assert json.loads(req.data) == {"a": 1}


def test_no_body_means_no_data():
    req = _session().build_request("POST", "/x")
    assert req.data is None


# ── parse_body (non-lossy decoding) ─────────────────────────────────────────
@pytest.mark.parametrize("raw,expected", [
    (b"", None),
    (b"   ", None),
    (b'{"a": 1}', {"a": 1}),
    (b'"just a string"', "just a string"),
    (b"not json at all", "not json at all"),
])
def test_parse_body(raw, expected):
    assert parse_body(raw) == expected


# ── send() success + failure paths ──────────────────────────────────────────
def test_send_returns_parsed_json():
    session = PicnicSession(make_settings(),
                            opener=opener_returning(b'{"ok": true}'))
    assert session.request("GET", "/x") == {"ok": True}


def test_send_reads_status_and_headers():
    session = PicnicSession(make_settings(),
                            opener=opener_returning(b"{}", 200,
                                                    {"x-picnic-auth": "NEW"}))
    resp = session.send("GET", "/x")
    assert resp.status == 200
    assert resp.headers.get("x-picnic-auth") == "NEW"


@pytest.mark.parametrize("status,code,exit_code", [
    (401, "unauthorized", 3),
    (403, "forbidden", 1),
    (404, "not_found", 1),
    (500, "http_error", 1),
])
def test_http_error_mapping(status, code, exit_code):
    err = http_error("http://x", status,
                     body=b'{"error":{"message":"boom"}}')
    session = PicnicSession(make_settings(), opener=opener_raising(err))
    with pytest.raises(PicnicError) as excinfo:
        session.request("GET", "/x")
    problem = excinfo.value
    assert problem.code == code
    assert problem.status == status
    assert problem.exit_code == exit_code
    assert problem.message == "boom"
    assert problem.response == {"error": {"message": "boom"}}


def test_network_error_maps_to_exit_4():
    import urllib.error
    session = PicnicSession(make_settings(),
                            opener=opener_raising(urllib.error.URLError("nope")))
    with pytest.raises(PicnicError) as excinfo:
        session.request("GET", "/x")
    assert excinfo.value.code == "network_error"
    assert excinfo.value.exit_code == 4


def test_timeout_maps_to_exit_4():
    import socket
    import urllib.error
    err = urllib.error.URLError(socket.timeout("slow"))
    session = PicnicSession(make_settings(), opener=opener_raising(err))
    with pytest.raises(PicnicError) as excinfo:
        session.request("GET", "/x")
    assert excinfo.value.code == "timeout"
    assert excinfo.value.exit_code == 4


def test_bare_timeout_from_read_maps_to_exit_4():
    """urllib only wraps the connect phase; a read-phase timeout is raised bare."""
    import socket
    session = PicnicSession(make_settings(),
                            opener=opener_raising(socket.timeout("read")))
    with pytest.raises(PicnicError) as excinfo:
        session.request("GET", "/x")
    assert excinfo.value.code == "timeout"
    assert excinfo.value.exit_code == 4


def test_bare_oserror_maps_to_network_error():
    session = PicnicSession(make_settings(),
                            opener=opener_raising(ConnectionResetError("reset")))
    with pytest.raises(PicnicError) as excinfo:
        session.request("GET", "/x")
    assert excinfo.value.code == "network_error"
    assert excinfo.value.exit_code == 4


def test_error_to_dict_shape():
    err = PicnicError("unauthorized", "no", status=401, response={"x": 1})
    assert err.to_dict() == {
        "error": {"code": "unauthorized", "message": "no",
                  "status": 401, "response": {"x": 1}}}


# ── Token-rotation capture ───────────────────────────────────────────────────
def _capturing_session(monkeypatch, tmp_path, presented="OLD", returned_header="NEW"):
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    config.save_session({"auth_key": presented, "user_id": "u1"})
    headers = {"x-picnic-auth": returned_header} if returned_header else {}
    session = PicnicSession(make_settings(auth_key=presented),
                            opener=opener_returning(b"{}", 200, headers))
    session.persist_rotations = True
    return session


def test_rotation_captured_and_persisted(monkeypatch, tmp_path):
    session = _capturing_session(monkeypatch, tmp_path)
    session.request("GET", "/cart")  # cache None → live → capture
    assert session.settings.auth_key == "NEW"           # in-process update
    stored = config.load_session()
    assert stored["auth_key"] == "NEW"
    assert stored["user_id"] == "u1"                     # merge preserved
    assert "auth_rotated_at" in stored


def test_no_capture_when_gate_off(monkeypatch, tmp_path):
    session = _capturing_session(monkeypatch, tmp_path)
    session.persist_rotations = False
    session.request("GET", "/cart")
    assert session.settings.auth_key == "OLD"
    assert config.load_session()["auth_key"] == "OLD"


def test_no_capture_when_no_token_presented(monkeypatch, tmp_path):
    # raw --no-auth sets auth_key None; a rotation header must be ignored.
    session = _capturing_session(monkeypatch, tmp_path)
    session.settings.auth_key = None
    assert session.request("GET", "/x") == {}
    assert config.load_session()["auth_key"] == "OLD"    # unchanged on disk


def test_no_capture_when_header_absent(monkeypatch, tmp_path):
    session = _capturing_session(monkeypatch, tmp_path, returned_header=None)
    session.request("GET", "/cart")
    assert session.settings.auth_key == "OLD"


def test_no_capture_when_header_equals_presented(monkeypatch, tmp_path):
    session = _capturing_session(monkeypatch, tmp_path, returned_header="OLD")
    assert session.capture_rotation(session.send("GET", "/x")) is False


def test_capture_swallows_persist_error(monkeypatch, tmp_path):
    session = _capturing_session(monkeypatch, tmp_path)

    def boom(_token):
        raise OSError("disk full")

    monkeypatch.setattr(config, "persist_rotated_auth", boom)
    assert session.request("GET", "/cart") == {}        # command still succeeds
    assert session.settings.auth_key == "NEW"           # in-process update still applied


def test_cache_hit_does_not_capture(monkeypatch, tmp_path):
    from picnic_cli.cache import Cache

    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    config.save_session({"auth_key": "OLD", "user_id": "u1"})
    calls = []

    def opener(request, timeout=None):
        calls.append(request.full_url)
        return FakeHTTPResponse(b'{"x": 1}', 200, {"x-picnic-auth": "NEW"})

    session = PicnicSession(make_settings(auth_key="OLD"), opener=opener)
    session.cache = Cache(str(tmp_path / "cache"))
    session.persist_rotations = True
    session.request("GET", "/pages/foo")   # miss → live → capture
    session.request("GET", "/pages/foo")   # hit → no network, no capture
    assert len(calls) == 1
    assert config.load_session()["auth_key"] == "NEW"

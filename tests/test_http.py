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
    (403, "unauthorized", 3),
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

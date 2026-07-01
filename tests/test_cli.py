"""End-to-end dispatch tests: the machine contract and non-lossy passthrough."""

import json

import pytest
from support import http_error, load_fixture

from picnic_cli import cli


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """No real session file, no ambient auth key leaking into requests."""
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    monkeypatch.delenv("PICNIC_AUTH_KEY", raising=False)
    monkeypatch.delenv("PICNIC_PASSWORD", raising=False)


def _patch_transport(monkeypatch, body=b"{}", status=200, headers=None, error=None):
    import urllib.request

    def fake_urlopen(request, timeout=None):
        if error is not None:
            raise error
        from support import FakeHTTPResponse
        return FakeHTTPResponse(body, status, headers or {})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def test_success_prints_single_json_value(monkeypatch, capsys):
    _patch_transport(monkeypatch, body=b'{"cart_id": "c1"}')
    code = cli.main(["cart"])
    out = capsys.readouterr().out
    assert code == 0
    assert json.loads(out) == {"cart_id": "c1"}
    assert out.endswith("\n")  # one value, terminated by a single newline


def test_search_is_non_lossy(monkeypatch, capsys):
    """The whole raw search page survives — promo & context fields included."""
    fixture = load_fixture("search-page-results.json")
    _patch_transport(monkeypatch, body=json.dumps(fixture).encode("utf-8"))
    code = cli.main(["search", "affligem"])
    printed = json.loads(capsys.readouterr().out)
    assert code == 0
    assert printed == fixture  # deep equality: nothing dropped or reshaped


def test_search_preserves_promo_and_unicode(monkeypatch, capsys):
    fixture = load_fixture("search-page-results.json")
    _patch_transport(monkeypatch, body=json.dumps(fixture).encode("utf-8"))
    cli.main(["search", "affligem"])
    raw = capsys.readouterr().out
    assert "BundelBonus" in raw           # promo decorator kept
    assert "Crème fraîche" in raw         # unicode not \u-escaped (ensure_ascii=False)
    assert "promotions" in raw            # a field the old wrapper's JSONPath dropped


def test_http_error_contract(monkeypatch, capsys):
    err = http_error("http://x", 401, body=b'{"error":{"message":"nope"}}')
    _patch_transport(monkeypatch, error=err)
    code = cli.main(["cart"])
    captured = capsys.readouterr()
    assert code == 3
    payload = json.loads(captured.out)
    assert payload["error"]["code"] == "unauthorized"
    assert payload["error"]["status"] == 401
    # stderr is a diagnostic only; stdout stays pure JSON.
    assert captured.err.startswith("picnic: unauthorized:")


def test_unknown_command_is_usage_error(capsys):
    code = cli.main(["frobnicate"])
    assert code == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "unknown_command"


def test_missing_arg_is_usage_error(capsys):
    code = cli.main(["delivery"])
    assert code == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "usage"


def test_compact_output_is_single_line(monkeypatch, capsys):
    _patch_transport(monkeypatch, body=b'{"a": 1, "b": 2}')
    cli.main(["-c", "cart"])
    out = capsys.readouterr().out.strip()
    assert out == '{"a":1,"b":2}'


def test_global_country_override_changes_host(monkeypatch, capsys):
    seen = {}

    import urllib.request
    from support import FakeHTTPResponse

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        return FakeHTTPResponse(b"{}", 200, {})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    cli.main(["--country", "DE", "cart"])
    assert "storefront-prod.de." in seen["url"]


def test_auth_key_override_sets_header(monkeypatch):
    seen = {}

    import urllib.request
    from support import FakeHTTPResponse

    def fake_urlopen(request, timeout=None):
        seen["headers"] = dict(request.headers)
        return FakeHTTPResponse(b"{}", 200, {})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    cli.main(["--auth-key", "MYKEY", "cart"])
    assert seen["headers"].get("X-picnic-auth") == "MYKEY"


def test_commands_listing_is_json(capsys):
    code = cli.main(["commands"])
    assert code == 0
    listing = json.loads(capsys.readouterr().out)
    names = {entry["name"] for entry in listing}
    assert {"login", "search", "cart", "raw"} <= names
    assert all({"name", "group", "summary"} <= entry.keys() for entry in listing)


def test_no_args_emits_json_usage_error(capsys):
    code = cli.main([])
    captured = capsys.readouterr()
    assert code == 2
    # stdout stays a single JSON value even on the no-command path.
    assert json.loads(captured.out)["error"]["code"] == "usage"
    assert "Usage: picnic" not in captured.out
    assert "picnic help" in captured.err


def test_help_exits_0(capsys):
    code = cli.main(["help"])
    assert code == 0
    assert "Usage: picnic" in capsys.readouterr().out


def test_invalid_timeout_is_usage_error_not_traceback(capsys):
    code = cli.main(["--timeout", "abc", "cart"])
    captured = capsys.readouterr()
    assert code == 2
    assert json.loads(captured.out)["error"]["code"] == "usage"


def test_missing_body_file_is_io_error(capsys, tmp_path):
    missing = str(tmp_path / "nope.json")
    code = cli.main(["raw", "POST", "/x", "--body-file", missing])
    captured = capsys.readouterr()
    assert code == 2
    assert json.loads(captured.out)["error"]["code"] == "io_error"


def test_read_phase_timeout_maps_to_exit_4(monkeypatch, capsys):
    """A timeout while reading the body (bare socket.timeout) must map, not leak."""
    import socket
    import urllib.request

    class TimeoutOnRead:
        status = 200
        headers = {}

        def read(self):
            raise socket.timeout("read timed out")

        def getcode(self):
            return 200

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda request, timeout=None: TimeoutOnRead())
    code = cli.main(["cart"])
    captured = capsys.readouterr()
    assert code == 4
    assert json.loads(captured.out)["error"]["code"] == "timeout"

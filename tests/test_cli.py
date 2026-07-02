"""End-to-end dispatch tests: the machine contract and non-lossy passthrough."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from support import http_error, load_fixture, make_jwt

from picnic_cli import cache, cli, config


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """No real session file, no ambient auth key, cache redirected to a tmp dir."""
    monkeypatch.setenv("PICNIC_SESSION", str(tmp_path / "session.json"))
    monkeypatch.delenv("PICNIC_AUTH_KEY", raising=False)
    monkeypatch.delenv("PICNIC_PASSWORD", raising=False)
    monkeypatch.setattr(cache, "default_dir", lambda: str(tmp_path / "cache"))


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


def test_rotation_captured_during_normal_use(monkeypatch):
    config.save_session({"auth_key": "OLD"})            # session-authoritative seed
    _patch_transport(monkeypatch, headers={"x-picnic-auth": "NEW"})
    assert cli.main(["cart"]) == 0
    assert config.load_session()["auth_key"] == "NEW"   # rotation persisted by use alone


def test_auth_key_override_is_not_persisted(monkeypatch):
    _patch_transport(monkeypatch, headers={"x-picnic-auth": "NEW"})
    assert cli.main(["--auth-key", "MYKEY", "cart"]) == 0
    assert "auth_key" not in config.load_session()      # a forced token never rotates the session


def test_expiring_token_warns_on_stderr(monkeypatch, capsys):
    exp = int((datetime.now(timezone.utc) + timedelta(days=10)).timestamp())
    config.save_session({"auth_key": make_jwt(exp=exp)})
    _patch_transport(monkeypatch)                        # no rotation header
    assert cli.main(["cart"]) == 0                       # warning never changes the exit code
    assert "WARNING auth token expires" in capsys.readouterr().err


def test_healthy_token_does_not_warn(monkeypatch, capsys):
    exp = int((datetime.now(timezone.utc) + timedelta(days=120)).timestamp())
    config.save_session({"auth_key": make_jwt(exp=exp)})
    _patch_transport(monkeypatch)
    cli.main(["cart"])
    assert "WARNING" not in capsys.readouterr().err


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


def test_help_flag_after_command_shows_help_and_runs_nothing(monkeypatch, capsys):
    """`picnic cart-clear --help` must show help, NOT send the mutation."""
    import urllib.request
    from support import FakeHTTPResponse

    calls = []

    def fake(request, timeout=None):
        calls.append(request.full_url)
        return FakeHTTPResponse(b"{}", 200, {})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    code = cli.main(["cart-clear", "--help"])
    assert code == 0
    assert "Usage: picnic" in capsys.readouterr().out
    assert calls == []  # the network was never touched


def test_global_flags_are_position_independent():
    # Boolean global flags are recognised after the command too.
    _, flags, rest = cli._parse_global(["cart-clear", "--help"])
    assert "help" in flags and rest == ["cart-clear"]
    _, flags, rest = cli._parse_global(["search", "foo", "--no-cache"])
    assert "no-cache" in flags and rest == ["search", "foo"]
    _, flags, rest = cli._parse_global(["cart", "-v"])
    assert "verbose" in flags and rest == ["cart"]
    # Value options still lead.
    overrides, _, rest = cli._parse_global(["--country", "DE", "cart"])
    assert overrides == {"country": "DE"} and rest == ["cart"]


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

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda request, timeout=None: TimeoutOnRead())
    code = cli.main(["cart"])
    captured = capsys.readouterr()
    assert code == 4
    assert json.loads(captured.out)["error"]["code"] == "timeout"

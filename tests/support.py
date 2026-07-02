"""Test doubles and helpers — no network, no real session file."""

import base64
import io
import json
import os
import urllib.error

from picnic_cli import config

_MISSING = object()


def make_jwt(exp, iat=None, sub="u1"):
    """A syntactically valid JWT carrying the given claims (signature is bogus).

    `exp`/`iat` are unix seconds. Used to exercise the read-only claim helpers
    and the runway warning without a real token.
    """
    def seg(obj):
        raw = json.dumps(obj).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    claims = {k: v for k, v in {"exp": exp, "iat": iat, "sub": sub}.items() if v is not None}
    return f"{seg({'alg': 'RS256'})}.{seg(claims)}.{seg({'sig': 'x'})}"


def make_settings(**overrides):
    """A Settings object with the real default device/agent."""
    values = {
        "country": "NL",
        "api_version": "15",
        "auth_key": None,
        "url": None,
        "device_id": config.DEFAULT_DEVICE_ID,
        "agent": config.DEFAULT_AGENT,
        "timeout": 30.0,
    }
    values.update(overrides)
    return config.Settings(**values)


def load_fixture(name):
    path = os.path.join(os.path.dirname(__file__), "fixtures", name)
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


class Headers:
    """Case-insensitive header lookup, like http.client.HTTPMessage."""

    def __init__(self, mapping=None):
        self._data = {k.lower(): v for k, v in (mapping or {}).items()}

    def get(self, key, default=None):
        return self._data.get(key.lower(), default)


class FakeResponse:
    """Stands in for http.Response in command-level tests (session.send)."""

    def __init__(self, value=None, headers=None, body=b"", status=200):
        self._value = value
        self.headers = Headers(headers)
        self.body = body
        self.status = status

    def json(self):
        return self._value


class FakeSession:
    """Records request/send calls so command route-contracts can be asserted."""

    def __init__(self, settings=None, response=_MISSING, send_response=None):
        self.settings = settings or make_settings()
        self.calls = []
        self._response = {"ok": True} if response is _MISSING else response
        self._send_response = send_response

    def _record(self, method, path, body, picnic, extra_headers):
        self.calls.append({
            "method": method, "path": path, "body": body,
            "picnic": picnic, "extra_headers": extra_headers,
        })

    def request(self, method, path, body=None, picnic=False, extra_headers=None):
        self._record(method, path, body, picnic, extra_headers)
        return self._response

    def send(self, method, path, body=None, picnic=False, extra_headers=None):
        self._record(method, path, body, picnic, extra_headers)
        return self._send_response or FakeResponse(self._response)

    @property
    def call(self):
        """The single recorded call (convenience for one-shot commands)."""
        assert len(self.calls) == 1, f"expected 1 call, got {len(self.calls)}"
        return self.calls[0]


class FakeHTTPResponse:
    """Stands in for a urllib response object (opener return value)."""

    def __init__(self, body=b"", status=200, headers=None):
        self._body = body
        self.status = status
        self.headers = Headers(headers)

    def read(self):
        return self._body


def opener_returning(body=b"", status=200, headers=None):
    """An opener callable that always returns the given response."""
    def opener(request, timeout=None):
        return FakeHTTPResponse(body, status, headers)
    return opener


def opener_raising(error):
    def opener(request, timeout=None):
        raise error
    return opener


def http_error(url, code, body=b"", headers=None):
    return urllib.error.HTTPError(url, code, "reason", headers or {}, io.BytesIO(body))

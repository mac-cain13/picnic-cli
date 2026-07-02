"""HTTP transport for the Picnic API — stdlib `urllib` only.

Owns request construction (URL, auth + picnic headers, JSON body) and turns
upstream responses and errors into the machine contract the CLI prints. It
does no response modelling: a successful body is returned as parsed JSON, or
as raw text when it is not JSON. Nothing is trimmed.
"""

import json
import socket
import sys
import urllib.error
import urllib.request

from . import cache, config


class PicnicError(Exception):
    """A CLI error carrying a machine-readable `code` and a process exit code.

    `to_dict()` produces the `{"error": ...}` value printed to stdout on failure.
    """

    def __init__(self, code, message, status=None, response=None, exit_code=1):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.response = response
        self.exit_code = exit_code

    def to_dict(self):
        error = {"code": self.code, "message": self.message}
        if self.status is not None:
            error["status"] = self.status
        if self.response is not None:
            error["response"] = self.response
        return {"error": error}


class Response:
    """A raw HTTP response: status, headers, and undecoded body bytes."""

    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers  # http.client.HTTPMessage (case-insensitive .get)
        self.body = body        # bytes

    def json(self):
        """Parse the body as JSON, or return raw text / None. Never lossy."""
        return parse_body(self.body)


class PicnicSession:
    """Sends signed requests to the Picnic API for one CLI invocation."""

    def __init__(self, settings, opener=None):
        self.settings = settings
        # `opener(request, timeout)` is injectable for tests; defaults to urllib.
        self._opener = opener or urllib.request.urlopen
        self.verbose = False
        # Set by cli.main. `cache` None ⇒ caching off (the default, e.g. tests);
        # `no_cache` True ⇒ skip cache reads but still refresh on a live fetch.
        self.cache = None
        self.no_cache = False
        # `persist_rotations` True ⇒ capture server-rotated auth tokens to the
        # session file (see capture_rotation). cli.main turns it on unless a
        # --auth-key override is in play; logout turns it off for its own call.
        self.persist_rotations = False

    # ── Headers ──────────────────────────────────────────────────────────
    def base_headers(self):
        settings = self.settings
        headers = {
            "User-Agent": "okhttp/4.9.0",
            "Content-Type": "application/json; charset=UTF-8",
            "Accept-Language": config.ACCEPT_LANGUAGE.get(settings.country, "nl"),
        }
        if settings.auth_key:
            headers["x-picnic-auth"] = settings.auth_key
        return headers

    def picnic_headers(self):
        return {
            "x-picnic-agent": self.settings.agent,
            "x-picnic-did": self.settings.device_id,
        }

    def _url(self, path):
        """Absolute URL for a path (passes absolute URLs through unchanged)."""
        if path.startswith(("http://", "https://")):
            return path
        return self.settings.url + (path if path.startswith("/") else "/" + path)

    # ── Request building (pure — unit-tested without network) ────────────
    def build_request(self, method, path, body=None, picnic=False, extra_headers=None):
        """Construct a urllib Request with the right URL, headers and JSON body."""
        url = self._url(path)
        headers = self.base_headers()
        if picnic:
            headers.update(self.picnic_headers())
        if extra_headers:
            headers.update(extra_headers)

        data = None if body is None else json.dumps(body).encode("utf-8")
        return urllib.request.Request(url, data=data, method=method, headers=headers)

    # ── Execution ────────────────────────────────────────────────────────
    def send(self, method, path, body=None, picnic=False, extra_headers=None):
        """Perform the request and return a Response, raising PicnicError on failure."""
        request = self.build_request(method, path, body, picnic, extra_headers)
        if self.verbose:
            sys.stderr.write(f"picnic → {method} {request.full_url}\n")
        try:
            raw_response = self._opener(request, timeout=self.settings.timeout)
            body_bytes = raw_response.read()
            status = raw_response.status
            headers = raw_response.headers
            if self.verbose:
                sys.stderr.write(f"picnic ← {status}\n")
            return Response(status, headers, body_bytes)
        except urllib.error.HTTPError as error:
            body_bytes = error.read()
            if self.verbose:
                sys.stderr.write(f"picnic ← {error.code}\n")
            raise _http_error(error.code, error.reason, body_bytes)
        except urllib.error.URLError as error:
            # Connect/send-phase failures arrive wrapped in URLError.
            reason = error.reason
            if isinstance(reason, socket.timeout):
                raise self._timeout_error()
            raise PicnicError("network_error", f"could not reach Picnic: {reason}",
                              exit_code=4)
        except socket.timeout:
            # A timeout while awaiting/reading the response is raised bare
            # (urllib only wraps the connect phase) — map it too.
            raise self._timeout_error()
        except OSError as error:
            # Any other transport-level failure (e.g. connection reset while
            # reading the body). URLError/HTTPError are handled above.
            raise PicnicError("network_error", f"could not reach Picnic: {error}",
                              exit_code=4)

    def _timeout_error(self):
        return PicnicError(
            "timeout",
            f"request timed out after {self.settings.timeout}s",
            exit_code=4,
        )

    def request(self, method, path, body=None, picnic=False):
        """Send and return the parsed JSON value, using the cache when eligible."""
        if self.cache is None or not cache.cacheable(method, path):
            response = self.send(method, path, body, picnic)
            self.capture_rotation(response)
            return response.json()

        url = self._url(path)
        if not self.no_cache:
            hit = self.cache.load(method, url, body)
            if hit is not None:
                sys.stderr.write(
                    f"picnic: from cache — generated {hit.cached_at} "
                    f"({cache.human_age(hit.age_seconds)} ago); --no-cache for live\n")
                return hit.body  # a cache hit never touches the network → no rotation

        response = self.send(method, path, body, picnic)
        self.capture_rotation(response)
        value = response.json()
        ttl = cache.ttl_seconds(path, value)
        if ttl != 0:  # ttl 0 ⇒ an in-progress record — don't cache
            try:
                self.cache.store(method, url, body, value, response.status, ttl)
            except OSError:
                pass  # a cache write must never break the command
        return value

    def capture_rotation(self, response):
        """Persist a server-rotated auth token from a live response, if offered.

        Picnic rotates lazily — only a token that has aged past its threshold
        gets a fresh `x-picnic-auth` header back — so this is a no-op on almost
        every call. Gated by `persist_rotations` (off for logout / a --auth-key
        override) and skipped when no token was presented (e.g. `raw --no-auth`).
        Any rotated token is independently valid, so a persist failure or a
        concurrent writer can never harm correctness. Returns True if captured.
        """
        if not self.persist_rotations or not self.settings.auth_key:
            return False
        token = response.headers.get("x-picnic-auth")
        if not token or token == self.settings.auth_key:
            return False
        self.settings.auth_key = token  # use the fresh token for the rest of this process
        if self.verbose:
            sys.stderr.write("picnic: captured a rotated auth token\n")
        try:
            config.persist_rotated_auth(token)
        except OSError:
            pass  # persisting the token must never break the command
        return True


# ── Body decoding & error mapping ───────────────────────────────────────────
def parse_body(body_bytes):
    """Decode bytes to a JSON value, falling back to raw text, then None."""
    if not body_bytes:
        return None
    text = body_bytes.decode("utf-8", errors="replace")
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        # Some endpoints return a bare string / HTML — keep it verbatim.
        return text


def _http_error(status, reason, body_bytes):
    """Map an upstream non-2xx response into a PicnicError with a stable code."""
    response = parse_body(body_bytes)
    message = reason or "HTTP error"
    if isinstance(response, dict):
        upstream = response.get("error")
        if isinstance(upstream, dict) and upstream.get("message"):
            message = upstream["message"]

    if status == 401:
        # Bad/expired auth. (Picnic also uses 422 "User is not authenticated".)
        code, exit_code = "unauthorized", 3
    elif status == 403:
        # Forbidden — NOT an auth-expiry signal; seen for rate-limiting/throttle
        # on the picnic-header endpoints. Re-login won't help; back off instead.
        code, exit_code = "forbidden", 1
    elif status == 404:
        code, exit_code = "not_found", 1
    else:
        code, exit_code = "http_error", 1
    return PicnicError(code, message, status=status, response=response, exit_code=exit_code)

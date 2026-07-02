"""Configuration and session persistence for picnic-cli.

Settings precedence (highest first): CLI global flag, environment variable,
session file, built-in default. `auth_key` is the ONE exception: it has no env
var and comes only from `--auth-key` (a one-shot debug override) or the session
file, which is its home. The session token self-refreshes via rotation (see
http.capture_rotation), so it stays alive without a re-login. The base URL,
device id and agent string mirror the values used by the `picnic-api` TS
wrapper so the CLI talks to production out of the box. When a default here
stops working, this is the first file to check.
"""

import base64
import json
import os
import tempfile
from datetime import datetime, timezone

# ── Built-in defaults (mirror ../picnic-api: http-client.ts) ────────────────
DEFAULT_COUNTRY = "NL"
DEFAULT_API_VERSION = "15"
DEFAULT_DEVICE_ID = "3C417201548B2E3B"
DEFAULT_AGENT = "30100;1.228.1-15480;"
DEFAULT_TIMEOUT = 30.0
CLIENT_ID = 30100  # sent as `client_id` in the login body

# `Accept-Language` header per country (../picnic-api: http-client.ts).
ACCEPT_LANGUAGE = {"NL": "nl", "DE": "de", "FR": "fr"}


def base_url(country, api_version):
    """Derive the storefront API base URL for a country + API version."""
    return (
        f"https://storefront-prod.{country.lower()}"
        f".picnicinternational.com/api/{api_version}"
    )


# ── Session file (holds the auth key between shell calls) ────────────────────
def session_path():
    """Absolute path of the session file.

    Overridable with $PICNIC_SESSION; otherwise lives under the XDG config dir.
    """
    override = os.environ.get("PICNIC_SESSION")
    if override:
        return override
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "picnic-cli", "session.json")


def load_session():
    """Return the stored session dict, or {} when there is none / it is corrupt."""
    try:
        with open(session_path(), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, ValueError, OSError):
        return {}


def save_session(data):
    """Write the session dict to disk (0600, holds the auth key). Returns the path.

    Token rotation (see http.PicnicSession.capture_rotation) makes every live
    command a potential concurrent writer, so staging goes through a
    per-process-unique temp file: two parallel `picnic` processes can never
    share a temp inode and tear each other's write. `os.replace` is an atomic
    rename, so any concurrent reader sees a whole old or whole new file.
    """
    path = session_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # mkstemp creates the temp 0600, in the target dir (same filesystem → atomic rename).
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".session-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)  # never leave an orphaned token-bearing temp file
        except OSError:
            pass
        raise
    return path


def update_session(**fields):
    """Merge non-None fields into the stored session and persist it."""
    data = load_session()
    data.update({key: value for key, value in fields.items() if value is not None})
    save_session(data)
    return data


def clear_auth():
    """Remove the stored auth key (used by logout)."""
    data = load_session()
    data.pop("auth_key", None)
    data.pop("auth_rotated_at", None)
    save_session(data)
    return data


def persist_rotated_auth(token):
    """Persist a server-rotated auth key (and when) to the session file.

    Merges, so `user_id`/`country` survive. No expiry comparison: every rotated
    token is independently valid, so last-writer-wins across concurrent writers
    is safe (see the rotation notes in docs/token-rotation-findings.md).
    """
    return update_session(auth_key=token, auth_rotated_at=_now_iso())


# ── JWT inspection (READ-ONLY, observability only — never an auth decision) ──
def jwt_claims(token):
    """Decode a JWT's claims without verifying the signature.

    Returns {} on anything unexpected. Deliberately never used to *choose* a
    token (resolution is format-blind); a token-format change degrades only the
    `whoami` telemetry, never correctness.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def auth_expiry(token):
    """The token's expiry as a UTC datetime, or None if undecodable."""
    exp = jwt_claims(token).get("exp") if token else None
    return datetime.fromtimestamp(exp, timezone.utc) if isinstance(exp, (int, float)) else None


def auth_days_left(token):
    """Days until the token expires (float), or None if undecodable."""
    exp = auth_expiry(token)
    return (exp - datetime.now(timezone.utc)).total_seconds() / 86400 if exp else None


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# ── Resolved settings for a single invocation ───────────────────────────────
class Settings:
    """Immutable-ish bundle of everything a request needs to be built."""

    def __init__(self, country, api_version, auth_key, url, device_id, agent, timeout,
                 auth_source="none"):
        self.country = country
        self.api_version = api_version
        self.auth_key = auth_key
        self.auth_source = auth_source  # flag | session | none — for whoami
        self.url = url or base_url(country, api_version)
        self.device_id = device_id
        self.agent = agent
        self.timeout = timeout


def resolve_settings(overrides=None):
    """Layer CLI overrides > env vars > session file > defaults into Settings."""
    overrides = overrides or {}
    session = load_session()

    def pick(key, env_var, default):
        if overrides.get(key) is not None:
            return overrides[key]
        if os.environ.get(env_var):
            return os.environ[env_var]
        if session.get(key) is not None:
            return session[key]
        return default

    country = str(pick("country", "PICNIC_COUNTRY", DEFAULT_COUNTRY)).upper()
    api_version = str(pick("api_version", "PICNIC_API_VERSION", DEFAULT_API_VERSION))
    # The auth token lives ONLY in the session file — there is no env var for it.
    # The session file self-refreshes via rotation, so the token stays alive
    # without a re-login; bootstrap a new machine with `login` or `auth-import`.
    # `--auth-key` is a one-shot debug override. Resolution never decodes the
    # token, so it survives any future token-format change.
    if overrides.get("auth_key") is not None:
        auth_key, auth_source = overrides["auth_key"], "flag"
    elif session.get("auth_key"):
        auth_key, auth_source = session["auth_key"], "session"
    else:
        auth_key, auth_source = None, "none"
    url = pick("url", "PICNIC_URL", None)
    device_id = pick("device_id", "PICNIC_DEVICE_ID", DEFAULT_DEVICE_ID)
    agent = pick("agent", "PICNIC_AGENT", DEFAULT_AGENT)
    raw_timeout = pick("timeout", "PICNIC_TIMEOUT", DEFAULT_TIMEOUT)
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        raise ValueError(f"invalid timeout {raw_timeout!r} (must be a number of seconds)")
    return Settings(country, api_version, auth_key, url, device_id, agent, timeout,
                    auth_source=auth_source)

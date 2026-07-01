"""Configuration and session persistence for picnic-cli.

Settings precedence (highest first): CLI global flag, environment variable,
session file, built-in default. The base URL, device id and agent string
mirror the values used by the `picnic-api` TS wrapper so the CLI talks to
production out of the box. When a default here stops working, this is the
first file to check.
"""

import json
import os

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
    """Write the session dict to disk (0600, holds the auth key). Returns the path."""
    path = session_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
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
    save_session(data)
    return data


# ── Resolved settings for a single invocation ───────────────────────────────
class Settings:
    """Immutable-ish bundle of everything a request needs to be built."""

    def __init__(self, country, api_version, auth_key, url, device_id, agent, timeout):
        self.country = country
        self.api_version = api_version
        self.auth_key = auth_key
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
    auth_key = pick("auth_key", "PICNIC_AUTH_KEY", None)
    url = pick("url", "PICNIC_URL", None)
    device_id = pick("device_id", "PICNIC_DEVICE_ID", DEFAULT_DEVICE_ID)
    agent = pick("agent", "PICNIC_AGENT", DEFAULT_AGENT)
    raw_timeout = (
        overrides.get("timeout") or os.environ.get("PICNIC_TIMEOUT") or DEFAULT_TIMEOUT
    )
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        raise ValueError(f"invalid timeout {raw_timeout!r} (must be a number of seconds)")
    return Settings(country, api_version, auth_key, url, device_id, agent, timeout)

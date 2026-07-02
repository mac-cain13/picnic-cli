"""On-disk response cache for slow-changing reads.

Lives in `<repo>/cache/` (gitignored) so it's trivial to inspect — `ls cache/`,
`cat cache/<file>`, `rm -rf cache/*` to clear. There are no cache subcommands;
the directory is the interface.

Three fixed classes, decided by request path:
  * volatile  — never cached (cart, slots, live tracking, messages, mutations)
  * slow      — cached SLOW_TTL (products, search, pages, history index)
  * immutable — cached forever (a terminal delivery / a wallet transaction)

One entry per (method, url, body). The stored `body` is the raw upstream value,
verbatim — a hit prints byte-for-byte what a live call would have.
"""

import hashlib
import json
import os
import re
from datetime import datetime, timezone

SLOW_TTL = 6 * 3600  # seconds
_TERMINAL = {"COMPLETED", "CANCELLED", "FINISHED"}
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_dir():
    """The cache directory: `<repo>/cache/`."""
    return os.path.join(_REPO_ROOT, "cache")


# ── Policy ───────────────────────────────────────────────────────────────────
def cacheable(method, path):
    """Reads we cache: any GET plus the two read-only POSTs, when not volatile."""
    base = path.split("?", 1)[0]
    if _volatile(base):
        return False
    return method == "GET" or base in ("/deliveries/summary", "/wallet/transactions")


def _volatile(base):
    return (
        base == "/cart"
        or base.startswith("/cart/delivery_slots")
        or base.startswith("/user-slot-minimum-order-value")
        or base.startswith("/messages")
        or base.endswith("/position")
        or base.endswith("/scenario")
    )


def ttl_seconds(path, value):
    """Freshness for a response: `None` = forever, `0` = don't cache, else SLOW_TTL.

    A delivery or order-status record is cached forever once terminal and not
    cached at all while in progress — you poll it *because* it changes. A wallet
    transaction never changes. Everything else is slow.
    """
    base = path.split("?", 1)[0]
    if re.fullmatch(r"/wallet/transactions/[^/]+", base):
        return None
    is_delivery_detail = (bool(re.fullmatch(r"/deliveries/[^/]+", base))
                          and isinstance(value, dict))  # excludes the summary list
    is_order_status = bool(re.fullmatch(r"/cart/checkout/order/[^/]+/status", base))
    if is_delivery_detail or is_order_status:
        status = value.get("status") if isinstance(value, dict) else None
        return None if status in _TERMINAL else 0
    return SLOW_TTL


# ── Store ────────────────────────────────────────────────────────────────────
class Hit:
    """A valid cache hit: the stored body plus how old it is."""

    def __init__(self, body, cached_at, age_seconds):
        self.body = body
        self.cached_at = cached_at
        self.age_seconds = age_seconds


class Cache:
    """Read/write cache entries under a directory. Robust to missing/corrupt files."""

    def __init__(self, directory):
        self.directory = directory

    def load(self, method, url, body=None):
        """Return a valid Hit, or None on miss / expiry / corruption."""
        try:
            with open(self._path(method, url, body), encoding="utf-8") as handle:
                entry = json.load(handle)
        except (FileNotFoundError, ValueError, OSError):
            return None
        cached_at = entry.get("cached_at", "")
        ttl = entry.get("ttl_seconds")
        try:
            stored = datetime.fromisoformat(cached_at.replace("Z", "+00:00"))
        except ValueError:
            return None
        age = (datetime.now(timezone.utc) - stored).total_seconds()
        if ttl is not None and age >= ttl:
            return None
        return Hit(entry.get("body"), cached_at, age)

    def store(self, method, url, body, value, status, ttl):
        """Write an entry atomically. Caller ignores OSError (never break a command)."""
        entry = {
            "cached_at": _now_iso(),
            "method": method,
            "url": url,
            "ttl_seconds": ttl,
            "status": status,
            "body": value,
        }
        path = self._path(method, url, body)
        os.makedirs(self.directory, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(entry, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    def _path(self, method, url, body):
        canonical = "" if body is None else json.dumps(body, sort_keys=True,
                                                       separators=(",", ":"))
        digest = hashlib.sha256(
            f"{method}\n{url}\n{canonical}".encode("utf-8")).hexdigest()[:12]
        return os.path.join(self.directory, f"{_slug(url)}_{digest}.json")


# ── Helpers ──────────────────────────────────────────────────────────────────
def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _slug(url):
    """A human-readable filename stem from the request path (query dropped)."""
    path = url.split("://", 1)[-1]
    path = path.split("/", 1)[1] if "/" in path else ""  # drop host
    path = path.split("?", 1)[0]                          # drop query
    path = re.sub(r"^api/\d+/", "", path)                 # drop /api/<ver>/
    path = re.sub(r"[^A-Za-z0-9]+", "-", path).strip("-").lower()
    return (path or "root")[:60]


def human_age(seconds):
    """'45s' / '12m' / '2h14m' / '3d04h' — for the freshness line."""
    whole = int(seconds)
    if whole < 60:
        return f"{whole}s"
    minutes, _ = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h{minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours:02d}h"

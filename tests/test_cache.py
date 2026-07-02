"""Cache tests: policy classification, TTL, and the read-through in send()."""

import json

import pytest
from support import make_settings

from picnic_cli import cache
from picnic_cli.cache import Cache
from picnic_cli.http import PicnicSession


# ── Policy ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("method,path,expected", [
    ("GET", "/pages/search-page-results?search_term=melk", True),
    ("GET", "/articles/s1", True),
    ("GET", "/user", True),
    ("GET", "/deliveries/abc", True),
    ("POST", "/deliveries/summary", True),      # read-only POST
    ("POST", "/wallet/transactions", True),     # read-only POST
    ("GET", "/cart", False),                    # volatile
    ("GET", "/cart/delivery_slots", False),     # volatile
    ("GET", "/user-slot-minimum-order-value/minimum", False),
    ("GET", "/deliveries/abc/position", False),
    ("GET", "/deliveries/abc/scenario", False),
    ("GET", "/messages", False),
    ("POST", "/cart/add_product", False),       # mutation
    ("POST", "/user/login", False),             # mutation
])
def test_cacheable(method, path, expected):
    assert cache.cacheable(method, path) is expected


@pytest.mark.parametrize("path,value,expected", [
    ("/deliveries/abc", {"status": "COMPLETED"}, None),       # terminal → forever
    ("/deliveries/abc", {"status": "CANCELLED"}, None),
    ("/deliveries/abc", {"status": "CURRENT"}, 0),            # in progress → don't cache
    ("/deliveries/summary", [{"status": "COMPLETED"}], cache.SLOW_TTL),  # list, not a detail
    ("/wallet/transactions/t1", {"amount": 1}, None),
    ("/wallet/transactions", [{"id": "t1"}], cache.SLOW_TTL),
    ("/cart/checkout/order/o1/status", {"status": "FINISHED"}, None),
    ("/cart/checkout/order/o1/status", {"status": "PENDING"}, 0),  # poll live until terminal
    ("/pages/search-page-results?q=x", {"body": {}}, cache.SLOW_TTL),
])
def test_ttl_seconds(path, value, expected):
    assert cache.ttl_seconds(path, value) == expected


# ── Store round-trip ─────────────────────────────────────────────────────────
def test_store_and_load_roundtrip_is_non_lossy(tmp_path):
    c = Cache(str(tmp_path))
    value = {"name": "Crème fraîche", "price": 129, "nested": [1, {"a": True}]}
    c.store("GET", "https://x/api/15/articles/s1", None, value, 200, cache.SLOW_TTL)
    hit = c.load("GET", "https://x/api/15/articles/s1", None)
    assert hit is not None
    assert hit.body == value          # deep-equal, nothing dropped
    assert hit.age_seconds < 5


def test_miss_returns_none(tmp_path):
    assert Cache(str(tmp_path)).load("GET", "https://x/api/15/user", None) is None


def test_expired_slow_entry_is_a_miss(tmp_path):
    c = Cache(str(tmp_path))
    path = c._path("GET", "https://x/api/15/user", None)
    entry = {"cached_at": "2000-01-01T00:00:00Z", "ttl_seconds": cache.SLOW_TTL,
             "body": {"old": True}}
    with open(path, "w") as handle:
        json.dump(entry, handle)
    assert c.load("GET", "https://x/api/15/user", None) is None


def test_immutable_entry_never_expires(tmp_path):
    c = Cache(str(tmp_path))
    path = c._path("GET", "https://x/api/15/deliveries/d1", None)
    entry = {"cached_at": "2000-01-01T00:00:00Z", "ttl_seconds": None,
             "body": {"status": "COMPLETED"}}
    with open(path, "w") as handle:
        json.dump(entry, handle)
    hit = c.load("GET", "https://x/api/15/deliveries/d1", None)
    assert hit is not None and hit.body == {"status": "COMPLETED"}


def test_corrupt_entry_is_a_miss(tmp_path):
    c = Cache(str(tmp_path))
    with open(c._path("GET", "https://x/api/15/user", None), "w") as handle:
        handle.write("{not json")
    assert c.load("GET", "https://x/api/15/user", None) is None


def test_body_is_part_of_the_key(tmp_path):
    """The two deliveries filters must not collide."""
    c = Cache(str(tmp_path))
    c.store("POST", "https://x/api/15/deliveries/summary", [], {"all": True}, 200, cache.SLOW_TTL)
    c.store("POST", "https://x/api/15/deliveries/summary", ["CURRENT"], {"cur": True}, 200, cache.SLOW_TTL)
    assert c.load("POST", "https://x/api/15/deliveries/summary", []).body == {"all": True}
    assert c.load("POST", "https://x/api/15/deliveries/summary", ["CURRENT"]).body == {"cur": True}


# ── Read-through in the session ──────────────────────────────────────────────
def _counting_opener(counter, body=b'{"x": 1}'):
    from support import FakeHTTPResponse

    def opener(request, timeout=None):
        counter.append(request.full_url)
        return FakeHTTPResponse(body, 200, {})
    return opener


def _session(tmp_path, counter):
    session = PicnicSession(make_settings(), opener=_counting_opener(counter))
    session.cache = Cache(str(tmp_path / "cache"))
    return session


def test_second_read_served_from_cache(tmp_path, capsys):
    calls = []
    session = _session(tmp_path, calls)
    assert session.request("GET", "/pages/foo") == {"x": 1}   # miss → live → store
    assert session.request("GET", "/pages/foo") == {"x": 1}   # hit
    assert len(calls) == 1                                    # network hit once
    assert "from cache" in capsys.readouterr().err            # freshness line on stderr


def test_volatile_never_cached(tmp_path):
    calls = []
    session = _session(tmp_path, calls)
    session.request("GET", "/cart")
    session.request("GET", "/cart")
    assert len(calls) == 2                                    # always live


def test_in_progress_delivery_polled_live(tmp_path):
    calls = []
    session = PicnicSession(make_settings(),
                            opener=_counting_opener(calls, b'{"status": "CURRENT"}'))
    session.cache = Cache(str(tmp_path / "cache"))
    session.request("GET", "/deliveries/d1")
    session.request("GET", "/deliveries/d1")
    assert len(calls) == 2                                    # not cached while in progress


def test_completed_delivery_cached_forever(tmp_path):
    calls = []
    session = PicnicSession(make_settings(),
                            opener=_counting_opener(calls, b'{"status": "COMPLETED"}'))
    session.cache = Cache(str(tmp_path / "cache"))
    session.request("GET", "/deliveries/d1")
    session.request("GET", "/deliveries/d1")
    assert len(calls) == 1                                    # terminal → cached


def test_no_cache_forces_live_and_refreshes(tmp_path):
    calls = []
    session = _session(tmp_path, calls)
    session.request("GET", "/pages/foo")                      # store
    session.no_cache = True
    session.request("GET", "/pages/foo")                      # bypass read, refetch
    assert len(calls) == 2


def test_cache_disabled_when_none(tmp_path):
    calls = []
    session = PicnicSession(make_settings(), opener=_counting_opener(calls))
    # session.cache stays None (the default)
    session.request("GET", "/pages/foo")
    session.request("GET", "/pages/foo")
    assert len(calls) == 2


def test_hit_output_is_byte_identical(tmp_path):
    calls = []
    body = json.dumps({"promo": "BundelBonus", "naam": "Café"}).encode("utf-8")
    session = PicnicSession(make_settings(), opener=_counting_opener(calls, body))
    session.cache = Cache(str(tmp_path / "cache"))
    live = session.request("GET", "/pages/foo")
    cached = session.request("GET", "/pages/foo")
    assert live == cached == {"promo": "BundelBonus", "naam": "Café"}

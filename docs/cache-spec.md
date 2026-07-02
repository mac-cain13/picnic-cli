# picnic-cli — response cache (spec)

## Idea

Most reads change slowly (past orders never change; products/search are stable for
hours). Cache those on disk so repeated calls are instant and don't hammer the API
(which also avoids the rate-limiting that bursts trigger). Three classes, fixed
behaviour, **one flag**.

| Class | Cached for | Examples |
|---|---|---|
| **volatile** | never (always live) | cart, delivery slots, min-order, live tracking, messages, **every mutation** |
| **slow** | 6 h (fixed) | search, product, pages, `deliveries` summary, user/profile, payment-profile, … |
| **immutable** | forever | a `COMPLETED`/`CANCELLED` delivery, a wallet transaction — history can't change |

A cacheable read within its TTL is served from disk. A slow entry past 6 h is
refetched (and the cache updated). `--no-cache` always fetches live and refreshes
the stored copy. Every served-from-cache response reports **when it was generated**
so the agent can judge freshness and re-run with `--no-cache` if it wants live data.

### Why this is safe against stale prices/discounts
The 6 h TTL is a hard bound — slow data is **never served older than 6 h**,
automatically, without the agent having to remember to check. The only thing cached
longer is immutable history, which by definition can't change. Need guaranteed-live
data? `--no-cache`.

## The cache directory

`<repo>/cache/` — inside the checkout, **gitignored**. Not a hidden dotdir: `ls cache/`
shows what's cached and every file is readable JSON. To clear it: `rm -rf cache/*`.
There are **no cache subcommands** — the directory *is* the interface.

Each entry is `<slug>_<hash>.json`, where `<slug>` is derived from the path (e.g.
`deliveries-ggwekoicyq`) so the folder is scannable by eye and `<hash>` disambiguates
query params:

```json
{
  "cached_at": "2026-07-02T10:00:00Z",
  "method": "GET",
  "url": ".../api/15/deliveries/ggwekoicyq",
  "ttl_seconds": null,          // null = forever (immutable); 21600 = slow (6 h)
  "status": 200,
  "body": { ... raw upstream JSON, verbatim ... }
}
```

The body is the exact upstream value (nothing trimmed), so a hit prints byte-for-byte
what a live call would have.

## Behaviour

On a **cacheable** read:
1. Unless `--no-cache`, look for a matching entry. If it exists and is still valid
   (`ttl_seconds` is null, or `age < ttl_seconds`) → **serve it** and print the
   freshness line to stderr.
2. Otherwise fetch live; on success, write the entry and serve it.

On **volatile** paths and all **mutations**: never read or write the cache — behaviour
is exactly as today.

`--no-cache`: skip step 1 (always fetch live); the fresh result still replaces the
stored copy.

Immutable-vs-slow is decided **when storing**, by a tiny predicate on the response:
`/deliveries/{id}` with `status ∈ {COMPLETED, CANCELLED}` → `ttl_seconds: null`, else
6 h; `/wallet/transactions/{id}` → null. On read we just honour the entry's stored TTL.

## Freshness signal

Served-from-cache responses print one line to **stderr**; stdout stays the raw JSON,
unchanged:

```
picnic: from cache — generated 2026-07-02T10:00:00Z (2h14m ago); --no-cache for live
```

Live fetches print nothing extra. The same `cached_at` is in the cache file.

> **One open decision:** the freshness line is on **stderr** to keep stdout a pure,
> non-lossy JSON value (so `… | jq` is unaffected). The hard 6 h TTL — not this line —
> is what actually prevents stale-data blindness, so stderr is enough. If you'd rather
> the timestamp be *inside* stdout, the only way is to wrap the response
> (`{"cached_at":…, "data":…}`), which changes every `jq` path. I recommend stderr;
> easy to flip.

## Classes by request path

- **volatile (never):** `/cart`, `/cart/delivery_slots`, `/user-slot-minimum-order-value/*`,
  `/deliveries/*/position`, `/deliveries/*/scenario`, `/messages`, and every mutation
  (`POST`/`PUT`/`DELETE` that changes state, incl. login/2fa).
- **immutable (forever):** `/deliveries/{id}` when terminal, `/wallet/transactions/{id}`,
  terminal `/cart/checkout/order/{id}/status`.
- **slow (6 h):** every other read — `/pages/*`, `/suggest`, `/articles/*`, `/bootstrap`,
  `/deliveries/summary`, `/wallet/transactions`, `/user`, `/user-info`, `/profile-menu`,
  `/payment-profile`, `/content/*`, `/consents*`, `/cs-contact-info`, `/mgm`, `/my_store`,
  `/parcels`, `/reminders`.

Default for an unlisted path: a read (`GET`, or the `deliveries`/`wallet` read-POSTs) →
slow; anything else → not cached.

## Flag & config

- `--no-cache` (global flag) — fetch live, refresh the stored copy. That's the only knob.
- TTLs are fixed in code (slow = 6 h, immutable = forever). Not configurable.
- Cache dir is fixed at `<repo>/cache/`.

## Implementation (thin)

- `picnic_cli/cache.py` (~60 lines): `cacheable(method, path)`, `ttl_seconds(path, body)`,
  `entry_path(method, url)`, `load(...)`, `store(...)`. Atomic writes (temp + `os.replace`),
  corrupt/missing entry → treated as a miss.
- `PicnicSession.request()` gains the read-through: classify → try cache → else
  `send()` + store. `send()` (used by login/2fa/image) stays uncached.
- `--no-cache` flows through `cli._parse_global` into the session; the freshness line is
  printed by the session/cli on a hit.
- Add `cache/` to `.gitignore`.

## Deliberately NOT included (add later only if it proves needed)

`--refresh`, `--max-age`, `--offline`, `--no-store`, `--cache-meta`, cache subcommands,
configurable TTL / cache-dir env vars, per-account namespacing, ETag/conditional requests,
LRU eviction. The directory is inspectable and `rm`-able; that's enough. **Single-account
assumption:** entries aren't namespaced by account, so after logging in as a different
user, clear the cache (`rm -rf cache/*`). Easy to add namespacing later if it's ever needed.

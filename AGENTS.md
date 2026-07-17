# Agent guide — running and repairing picnic-cli

You (an agent) drive grocery shopping through this CLI. Picnic's API is
undocumented and **changes without notice**, so the job is not just to *use*
this tool but to **notice when it breaks, read it, fix it, and verify** — all
through shell calls. This file is the map for that loop.

## Run it

```bash
./picnic help            # grouped command list
./picnic commands        # same, as JSON (parse this)
./picnic <command> ...   # one JSON value on stdout
```

`./picnic` is the only entrypoint you need — the **checkout is the runtime**, so
any edit you make to `picnic_cli/*.py` takes effect on the next call, with no
build step. (Users may put a `picnic` command on their `PATH` via
`uv tool install --editable .`; that's editable too, so it still runs this
checkout's code — you never need to reinstall after an edit.) Don't do a
*non-editable* `pip install` — a copied snapshot would hide your edits.

## The contract you can rely on

- **stdout** = exactly one JSON value. On success it's the raw upstream data. On
  failure it's `{"error": {"code": ..., "message": ..., "status": ...,
  "response": ...}}`.
- **stderr** = diagnostics only (one-line error summary; `-v` adds request traces).
- **exit code** = `0` ok · `1` upstream HTTP error · `2` usage · `3` auth · `4` network.

Branch on `error.code`, not on prose. `unauthorized` (or exit 3) means
re-authenticate; `usage` means you called it wrong; `not_found` / `http_error`
usually means the **route changed** — time to repair.

## Auth stays alive on its own

The auth key is a 180-day JWT that Picnic **rotates**: each response to an aged
token carries a fresh one, and the CLI captures it to the session file
automatically. So **normal use keeps you logged in forever** — you should rarely
need `login` (it needs SMS 2FA). Notes:

- The token lives **only in the session file** — there is no `PICNIC_AUTH_KEY`
  env var. Bootstrap with `login`, or seed an existing token straight in:
  `echo "<token>" | ./picnic auth-import`. `--auth-key` is a one-shot debug
  override (never persisted).
- `./picnic whoami` shows `auth_source` / `auth_days_left` — use it to confirm
  the session token and how much runway is left. The key is never printed.
  Commands warn on stderr under 30 days.
- Only a full **>180-day idle** gap forces a re-`login`. If you see
  `unauthorized` (exit 3), that (or a revoked key) is why. Full details:
  [docs/token-rotation.md](./docs/token-rotation.md).

## Repairing a broken command

Every command is a ~3-line function in `picnic_cli/commands.py` that mirrors the
matching method in the reference wrapper at
`../picnic-api/src/domains/<domain>/service.ts`. To fix a route:

1. **Locate it.** `grep -n "<command-name>" picnic_cli/commands.py`. Each
   function's docstring cites which domain it came from.
2. **Compare with the reference.** Open the matching `service.ts` method. Check
   the HTTP method, the path, the request body shape, and whether it passes
   `true` as the 4th `sendRequest` arg — that flag maps to `picnic=True` here
   (the `x-picnic-agent`/`x-picnic-did` headers).
3. **Confirm against the live API before editing.** Use the escape hatch so you
   don't have to guess:
   ```bash
   ./picnic -v raw GET /the/new/path --picnic
   ./picnic -v raw POST /the/path --body '{"...":"..."}' --picnic
   ```
   `-v` prints the exact method + URL to stderr. Iterate here until it returns
   what you expect.
4. **Edit the one function** to match, then **lock it with a test**: add or
   update the case in `tests/test_commands.py::CASES` (the route-contract
   table). That table *is* the endpoint knowledge — keep it truthful.
5. **Verify** (below).

If Picnic added a route nobody mapped yet, you don't need to touch the code at
all — `raw` reaches it. Add a named command only once it's worth the ergonomics.

Tracking down new routes (including PML/Fusion "task" endpoints embedded in page
responses) is documented in `../picnic-api/AGENTS.md`.

## Where each concern lives

| File | Responsibility | Fix here when… |
| --- | --- | --- |
| `commands.py` | one function per endpoint (path/body/flags) | a specific command 404s or sends the wrong body |
| `http.py` | urllib transport, auth + picnic headers, error mapping | auth header name changes, or error codes need tuning |
| `config.py` | defaults (base URL, device id, agent), settings, session file | the base URL / device / agent string goes stale |
| `cli.py` | arg parsing + stdout/stderr/exit contract | output format or global flags need changing |

The constants most likely to rot as Picnic's app moves on are in `config.py`:
`DEFAULT_API_VERSION`, `DEFAULT_DEVICE_ID`, `DEFAULT_AGENT`, and `base_url()`.
The auth flow (md5 of the password, `x-picnic-auth` header) lives in
`commands.cmd_login` and `http.PicnicSession`.

## Verify a fix

```bash
python3 -m pytest                       # offline: route contracts + output contract
./picnic -v <command> ...               # live: hit production and read stdout
```

`pytest` is dev-only (never a runtime dep). If it isn't installed, run it in a
throwaway env, e.g. `uv run --with pytest -- pytest` or a `python3 -m venv`.

For a live check that needs no account, `./picnic cs-contact-public NL` hits a
public endpoint and proves the transport works end-to-end.

## Recording fixtures

Real recordings make the best regression guards. Save an upstream JSON response
(from a live call, or a trace the user captured from the iOS app) into
`tests/fixtures/`, then assert non-lossy passthrough the way
`tests/test_cli.py::test_search_is_non_lossy` does — deep-equal the printed
output to the fixture so a future change can't silently drop fields.

## House rules

- Keep commands **thin**: build a path/body, call `session.request(...)`, return
  the result. No response modelling, no field filtering — ever.
- Mutations (`cart-add`, `cart-clear`, `set-slot`, `confirm-order`,
  `delivery-cancel`, …) hit the real account. Only call them when the task calls
  for it; there is no dry-run.
- **Don't burst.** Picnic rate-limits: a rapid run of requests (especially the
  `--picnic`-header endpoints like `cart`, `search`, `profile`) starts returning
  `403` / `error.code: "forbidden"`, then recovers after ~30s. Space calls out
  and back off on `forbidden` — it is NOT an auth problem, so re-login won't help.
  (The cache below is the main defence: it turns repeated reads into local reads.)
- **Cache.** Slow reads are cached in `cache/` (gitignored, inspectable). A cache
  hit prints `picnic: from cache — generated <ts> (<age> ago); …` to stderr; the
  `<ts>`/age tells you whether it's fresh enough. Pass `--no-cache` for live data
  (it also refreshes the entry). Volatile reads (cart, slots, tracking) and every
  mutation are never cached. `raw` is always live. Classes/TTLs live in `cache.py`
  and [docs/cache-spec.md](./docs/cache-spec.md); if a route's freshness is wrong,
  edit the policy there. When self-repairing a route, prefer `raw` (always live).
- When you change a route, update its test case in the same commit.

# picnic-cli

An **unofficial** command-line interface to Picnic's HTTP/JSON API, built for AI agents.

## Requirements

`python3` (3.12+). That's it.

## Quick start

```bash
# Authenticate (stores the auth key under ~/.config/picnic-cli/session.json).
export PICNIC_PASSWORD='your-password'
./picnic login you@example.com
# If 2FA is required, the login response says so:
./picnic generate-2fa SMS
./picnic verify-2fa 123456

# Now use it.
./picnic search "affligem blond"        # raw search page (incl. promos)
./picnic cart                           # current cart
./picnic cart-add s1234567 2            # add 2× a product
./picnic slots                          # delivery slots
./picnic deliveries CURRENT             # in-flight deliveries

# Discover the whole surface:
./picnic help                           # human-readable, grouped
./picnic commands                       # the same as a JSON array
```

Every command prints one JSON value, so pipe straight into `jq`:

```bash
./picnic cart | jq '.items[].display_price'
./picnic -c deliveries | jq '.[0].delivery_id'      # -c = compact, single line
```

## The machine contract

| Channel | Content |
| --- | --- |
| **stdout** | Exactly one JSON value — the data on success, `{"error": {...}}` on failure. |
| **stderr** | Diagnostics only (a one-line error summary; request traces with `-v`). |

**Exit codes:** `0` ok · `1` upstream HTTP error · `2` usage error · `3` auth
(unauthorized / login failed) · `4` network / timeout.

**Error codes** (the `error.code` field): `usage`, `unknown_command`,
`unauthorized`, `not_found`, `http_error`, `login_failed`, `network_error`,
`timeout`. On an HTTP error the full upstream body is preserved under
`error.response`.

```jsonc
// ./picnic cart   (not logged in)  → exit 3
{
  "error": {
    "code": "unauthorized",
    "message": "Could not authenticate user",
    "status": 401,
    "response": { "error": { "code": "AUTH_ERROR", "message": "..." } }
  }
}
```

## The escape hatch

Any endpoint — mapped or not — is reachable with `raw`:

```bash
./picnic raw GET /cart --picnic
./picnic raw POST /cart/add_product --body '{"product_id":"s123","count":1}' --picnic
./picnic raw GET /my_store?depth=0
echo '{"channel":"SMS"}' | ./picnic raw POST /user/2fa/generate --body-file - --picnic
```

`--picnic` adds the `x-picnic-agent`/`x-picnic-did` headers some routes need;
`--no-auth` drops the auth header for public endpoints.

## Configuration

Precedence: **CLI flag → environment variable → session file → default.**

| Setting | Flag | Env | Default |
| --- | --- | --- | --- |
| Country | `--country` | `PICNIC_COUNTRY` | `NL` (also `DE`, `FR`) |
| API version | `--api-version` | `PICNIC_API_VERSION` | `15` |
| Auth key | `--auth-key` | `PICNIC_AUTH_KEY` | from session file |
| Base URL | `--url` | `PICNIC_URL` | derived from country + version |
| Device id | `--device-id` | `PICNIC_DEVICE_ID` | `3C417201548B2E3B` |
| Agent | `--agent` | `PICNIC_AGENT` | `30100;1.228.1-15480;` |
| Timeout (s) | `--timeout` | `PICNIC_TIMEOUT` | `30` |
| Session file | — | `PICNIC_SESSION` | `~/.config/picnic-cli/session.json` |
| Password (login) | — | `PICNIC_PASSWORD` | — |

`./picnic whoami` shows the resolved session at a glance.

## Layout

```
picnic              # bash shim → python3 -m picnic_cli
picnic_cli/
  config.py         # settings resolution + session persistence + defaults
  http.py           # urllib transport, header signing, error → contract
  commands.py       # the command surface — one small function per endpoint
  cli.py            # arg dispatch + the stdout/stderr/exit contract
tests/              # pytest + recorded JSON fixtures
```

Each file reads in under a minute — that's a feature, because when a route
breaks an agent has to locate and fix it fast. Start in `commands.py`.

## Tests

```bash
python3 -m pytest        # needs pytest (dev-only; not a runtime dependency)
```

Fixtures live in `tests/fixtures/`. To add a real recording, drop the upstream
JSON there and assert non-lossy passthrough — see `test_cli.py`.

## Principles

1. **No build, no deploy.** The git checkout *is* the runtime. Run it via the
   `./picnic` shim → `python3`. Nothing is ever installed into site-packages.
2. **Stdlib-only.** `urllib` + `json`, zero runtime dependencies. Clone and run.
3. **Raw & non-lossy.** stdout is the upstream JSON, untrimmed. Responses are
   never modelled or filtered — `search` returns the whole search page, promos
   and all (the old wrapper dropped them).
4. **Machine contract.** stdout is exactly one JSON value; stderr is diagnostics
   only; errors come back as `{"error": {...}}` with a stable `code`.

## Credits, disclaimer & license

This unofficial picnic-cli is not affiliated with Picnic in any way. 

There is absolutely no warranty in whatever way on this tool. The Picnic API is undocumented and Picnic can change it without notice breaking this tool.

Picnic-cli is based on the [picnic-api](https://github.com/MRVDH/picnic-api) project from @MRVDH and released under the MIT license.
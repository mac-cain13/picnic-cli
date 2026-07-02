"""CLI dispatch and the machine contract.

Contract:
  * stdout is exactly one JSON value — the data on success, or
    `{"error": {...}}` on failure. Nothing else goes to stdout.
  * stderr carries diagnostics only (a one-line error summary, --verbose traces).
  * exit code: 0 ok · 1 upstream error · 2 usage · 3 auth · 4 network.

Global options come before the command:
  picnic [--country CC] [--api-version V] [--auth-key K] [--url U]
         [--device-id D] [--agent A] [--timeout S] [-c|--compact]
         [-v|--verbose] <command> [args...]
"""

import json
import sys

from . import cache, commands, config, http

GLOBAL_VALUE_OPTS = {
    "country", "api-version", "auth-key", "url", "device-id", "agent", "timeout",
}
# Boolean global flags are recognised anywhere on the line (an agent may put
# --help or --no-cache after the command). Crucially this means `picnic
# <mutation> --help` shows help instead of running the mutation.
BOOL_FLAGS = {
    "-h": "help", "--help": "help",
    "-c": "compact", "--compact": "compact",
    "-v": "verbose", "--verbose": "verbose",
    "--no-cache": "no-cache",
}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    overrides, gflags, rest = _parse_global(argv)
    compact = "compact" in gflags

    if "help" in gflags:
        _print_help()
        return 0
    if not rest:
        # Keep stdout a single JSON value on every failure path; the hint on
        # stderr points a human at `picnic help`.
        return _fail(http.PicnicError("usage", "no command given (try `picnic help`)",
                                      exit_code=2), compact)

    name, cmd_argv = rest[0], rest[1:]
    if name == "help":
        _print_help()
        return 0
    if name == "commands":
        _emit(_commands_json(), compact)
        return 0

    function = commands.COMMANDS.get(name)
    if function is None:
        return _fail(http.PicnicError("unknown_command",
                                      f"unknown command: {name} (try `picnic help`)",
                                      exit_code=2), compact)

    try:
        settings = config.resolve_settings(overrides)
        _warn_if_expiring(settings.auth_key)
        session = http.PicnicSession(settings)
        session.verbose = "verbose" in gflags
        session.cache = cache.Cache(cache.default_dir())
        session.no_cache = "no-cache" in gflags
        # Capture server-rotated tokens during normal use — but not when the
        # user forces a specific token with --auth-key (don't clobber the real
        # session with a rotation of a debug token).
        session.persist_rotations = "auth_key" not in overrides
        value = function(session, commands.Args(cmd_argv))
    except http.PicnicError as error:
        return _fail(error, compact)
    except ValueError as error:
        # Bad --body JSON, an int() on a non-number arg, or a bad --timeout.
        return _fail(http.PicnicError("usage", str(error), exit_code=2), compact)
    except OSError as error:
        # Local file I/O (--body-file / image --out). Transport OSErrors are
        # already mapped to PicnicError inside PicnicSession.send().
        return _fail(http.PicnicError("io_error", str(error), exit_code=2), compact)

    _emit(value, compact)
    return 0


# ── Global option parsing ────────────────────────────────────────────────────
def _parse_global(argv):
    """Pull out global flags/options; return (value-overrides, flags, command+args).

    Boolean flags (BOOL_FLAGS) are recognised anywhere. Value options
    (--country X, --timeout S) precede the command.
    """
    flags, rest = set(), []
    for token in argv:
        if token in BOOL_FLAGS:
            flags.add(BOOL_FLAGS[token])
        else:
            rest.append(token)

    overrides, index = {}, 0
    while index < len(rest) and rest[index].startswith("--"):
        name, sep, value = rest[index][2:].partition("=")
        if name not in GLOBAL_VALUE_OPTS:
            break  # unknown leading option → let command dispatch report it
        if not sep:
            index += 1
            value = rest[index] if index < len(rest) else None
        overrides[name.replace("-", "_")] = value
        index += 1
    return overrides, flags, rest[index:]


# ── Auth runway warning ──────────────────────────────────────────────────────
def _warn_if_expiring(auth_key):
    """Nudge to stderr (exit stays 0) when the token is within 30 days of expiry.

    Normal use keeps the token rotated to ~180 days, so this only fires after a
    long stretch of near-disuse — the cue to run `login` before the hard cliff.
    """
    days = config.auth_days_left(auth_key) if auth_key else None
    if days is not None and days < 30:
        sys.stderr.write(f"picnic: WARNING auth token expires in {int(days)} days — "
                         f"re-run `login` to refresh\n")


# ── Output ───────────────────────────────────────────────────────────────────
def _emit(value, compact):
    text = json.dumps(value, ensure_ascii=False,
                      indent=None if compact else 2,
                      separators=(",", ":") if compact else None)
    try:
        sys.stdout.write(text + "\n")
    except BrokenPipeError:  # piped into `head` etc.
        sys.stdout = None


def _fail(error, compact):
    _emit(error.to_dict(), compact)
    sys.stderr.write(f"picnic: {error.code}: {error.message}\n")
    return error.exit_code


# ── Help ─────────────────────────────────────────────────────────────────────
def _summary(function):
    doc = (function.__doc__ or "").strip().splitlines()
    return doc[0].strip() if doc else ""


def _commands_json():
    return [
        {"name": name, "group": function.group, "summary": _summary(function)}
        for name, function in commands.COMMANDS.items()
    ]


def _print_help():
    out = sys.stdout
    out.write("picnic — unofficial CLI for Picnic's API (stdout = one JSON value)\n\n")
    out.write("Usage: picnic [global-opts] <command> [args...]\n\n")
    out.write("Global: --country --api-version --auth-key --url --device-id "
              "--agent --timeout --no-cache -c/--compact -v/--verbose\n")
    out.write("Env:    PICNIC_PASSWORD PICNIC_COUNTRY PICNIC_API_VERSION "
              "PICNIC_URL PICNIC_SESSION PICNIC_TIMEOUT\n")
    out.write("Token:  lives in the session file and self-refreshes; seed it "
              "with `login` or `auth-import`\n\n")
    last_group = None
    for name, function in commands.COMMANDS.items():
        if function.group != last_group:
            out.write(f"\n{function.group}:\n")
            last_group = function.group
        out.write(f"  {name:<20} {_summary(function)}\n")
    out.write("\n`picnic commands` prints this surface as JSON.\n")

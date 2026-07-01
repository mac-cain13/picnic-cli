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

from . import commands, config, http

GLOBAL_VALUE_OPTS = {
    "country", "api-version", "auth-key", "url", "device-id", "agent", "timeout",
}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    overrides, gflags, rest = _parse_global(argv)
    compact = "compact" in gflags

    if "version" in gflags:
        print("picnic-cli — the git checkout is the runtime (unversioned)")
        return 0
    if "help" in gflags:
        _print_help()
        return 0
    if not rest:
        # Keep stdout a single JSON value on every failure path; the hint on
        # stderr points a human at `picnic help`.
        return _fail(http.PicnicError("usage", "no command given (try `picnic help`)",
                                      exit_code=2), compact)

    name, cmd_argv = rest[0], rest[1:]
    if name in ("help", "--help"):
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
        session = http.PicnicSession(settings)
        session.verbose = "verbose" in gflags
        value = function(session, commands.Args(cmd_argv))
    except http.PicnicError as error:
        return _fail(error, compact)
    except (ValueError, KeyError) as error:
        # Bad --body JSON, an int() on a non-number arg, or a bad --timeout.
        return _fail(http.PicnicError("usage", str(error), exit_code=2), compact)
    except OSError as error:
        # Local file I/O (--body-file / image --out). Transport OSErrors are
        # already mapped to PicnicError inside PicnicSession.send().
        return _fail(http.PicnicError("io_error", str(error), exit_code=2), compact)

    _emit(value, compact)
    return 0


# ── Global option parsing (everything up to the first non-option token) ──────
def _parse_global(argv):
    overrides, flags = {}, set()
    index = 0
    while index < len(argv):
        token = argv[index]
        if not token.startswith("-"):
            break
        if token in ("-h", "--help"):
            flags.add("help")
        elif token in ("-c", "--compact"):
            flags.add("compact")
        elif token in ("-v", "--verbose"):
            flags.add("verbose")
        elif token == "--version":
            flags.add("version")
        elif token.startswith("--"):
            name, sep, value = token[2:].partition("=")
            if name in GLOBAL_VALUE_OPTS:
                if not sep:
                    index += 1
                    value = argv[index] if index < len(argv) else None
                overrides[name.replace("-", "_")] = value
            else:
                break  # unknown global option → stop; let command dispatch report it
        else:
            break
        index += 1
    return overrides, flags, argv[index:]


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
        {"name": name, "group": group, "summary": _summary(function)}
        for group, name, function in commands.REGISTRY
    ]


def _print_help():
    out = sys.stdout
    out.write("picnic — unofficial CLI for Picnic's API (stdout = one JSON value)\n\n")
    out.write("Usage: picnic [global-opts] <command> [args...]\n\n")
    out.write("Global: --country --api-version --auth-key --url --device-id "
              "--agent --timeout -c/--compact -v/--verbose\n")
    out.write("Env:    PICNIC_AUTH_KEY PICNIC_PASSWORD PICNIC_COUNTRY "
              "PICNIC_API_VERSION PICNIC_URL PICNIC_SESSION PICNIC_TIMEOUT\n\n")
    last_group = None
    for group, name, function in commands.REGISTRY:
        if group != last_group:
            out.write(f"\n{group}:\n")
            last_group = group
        out.write(f"  {name:<20} {_summary(function)}\n")
    out.write("\n`picnic commands` prints this surface as JSON.\n")

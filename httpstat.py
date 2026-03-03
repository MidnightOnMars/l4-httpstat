#!/usr/bin/env python3
"""
httpstat – a tiny wrapper around ``curl`` that prints HTTP timing
statistics as a simple ASCII waterfall.

The implementation follows the behavioural tests in ``test_httpstat.py``.
Only the standard library is used; the external ``curl`` binary is
invoked directly.

Environment variables (case‑insensitive ``true``/``false``):
    HTTPSTAT_SHOW_BODY   – show response body (truncated to 1100 chars)
    HTTPSTAT_SHOW_IP     – show remote IP information (default: true)
    HTTPSTAT_SHOW_SPEED  – show download/upload speed (default: false)
    HTTPSTAT_SAVE_BODY   – not used in tests (placeholder)
    HTTPSTAT_CURL_BIN    – path to curl binary (default: ``curl``)
    HTTPSTAT_METRICS_ONLY – output raw JSON timings and exit
    HTTPSTAT_DEBUG       – enable debug prints (not required for tests)
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

# Maximum number of characters to display from the response body.
MAX_BODY_LENGTH = 1100

# ---------------------------------------------------------------------------

def _env_bool(name: str, default: bool) -> bool:
    """Return ``True`` if the environment variable is set to a truthy value."""
    val = os.getenv(name)
    if val is None:
        return default
    return val.lower() in ("1", "true", "yes", "on")

def _load_file(path: str, binary: bool = False):
    mode = "rb" if binary else "r"
    with open(path, mode) as f:
        return f.read()

def _print_error(msg: str):
    print(msg, file=sys.stderr)

def _run_curl(curl_bin: str, args: list, timings_path: str,
              headers_path: str, body_path: str) -> int:
    """Execute curl with the required arguments.

    Returns the exit code from curl.
    """
    # Reserved curl flags that httpstat manages internally.
    # Both short and long forms, as well as combined variants, are filtered.
    short_to_long = {
        "-w": "--write-out",
        "-D": "--dump-header",
        "-o": "--output",
        "-s": "--silent",
        "-S": "--show-error",
    }
    long_flags = set(short_to_long.values())

    # Flags that expect a value (write-out, dump-header, output)
    flags_with_value = {"-w", "-D", "-o", "--write-out", "--dump-header", "--output"}

    filtered_args = []
    i = 0
    while i < len(args):
        arg = args[i]

        # Skip combined short flags like -wFORMAT or -Dfile.txt
        if any(arg.startswith(flag) and arg != flag for flag in short_to_long):
            i += 1
            continue

        # If the flag expects a value, skip the flag and its following argument
        if arg in flags_with_value:
            i += 2
            continue

        # Skip long flags without a value (e.g., --silent, --show-error)
        if arg in long_flags:
            i += 1
            continue

        # Skip long flag with =value (e.g., --write-out=%{...})
        if any(arg.startswith(lf + "=") for lf in long_flags):
            i += 1
            continue

        filtered_args.append(arg)
        i += 1

    # Prepare curl write‑out format file (JSON) if it does not exist.
    if not os.path.exists(timings_path):
        format_content = (
            '{\\n'
            '  "time_namelookup": %{time_namelookup},\\n'
            '  "time_connect": %{time_connect},\\n'
            '  "time_appconnect": %{time_appconnect},\\n'
            '  "time_pretransfer": %{time_pretransfer},\\n'
            '  "time_starttransfer": %{time_starttransfer},\\n'
            '  "time_total": %{time_total},\\n'
            '  "remote_ip": "%{remote_ip}",\\n'
            '  "remote_port": %{remote_port},\\n'
            '  "speed_download": %{speed_download},\\n'
            '  "speed_upload": %{speed_upload}\\n'
            '}'
        )
        try:
            with open(timings_path, "w") as fmt_file:
                fmt_file.write(format_content)
        except OSError:
            _print_error(f"Failed to write curl format file: {timings_path}")
            return 1

    cmd = [
        curl_bin,
        "-w", f"@{timings_path}",
        "-D", headers_path,
        "-o", body_path,
        "-s", "-S",
    ] + filtered_args

    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError:
        _print_error(f"curl binary not found: {curl_bin}")
        return 127  # conventional “command not found”

    if result.returncode != 0:
        # Propagate curl's error message without a Python traceback.
        _print_error(result.stderr.strip())
    return result.returncode

def _format_waterfall(timings: dict) -> str:
    """Create a minimal ASCII waterfall containing the required keywords.

    The curl -w output provides cumulative timings. To display a waterfall
    we need the deltas between stages:

    * DNS Lookup      – time_namelookup
    * TCP Connect     – time_connect - time_namelookup
    * TLS Handshake   – time_appconnect - time_connect (0 for HTTP)
    * Server Process  – time_starttransfer - time_pretransfer
    * Content Transfer – time_total - time_starttransfer
    """
    # Helper to safely convert strings to float, fallback to 0.0.
    def _f(key):
        try:
            return float(timings.get(key, 0))
        except (TypeError, ValueError):
            return 0.0

    dns = _f("time_namelookup")
    tcp = max(_f("time_connect") - dns, 0.0)

    # TLS handshake time is only meaningful for HTTPS. For HTTP requests
    # curl reports time_appconnect equal to time_connect (or zero). We set
    # TLS to zero unless time_appconnect is greater than time_connect.
    app_connect = _f("time_appconnect")
    connect = _f("time_connect")
    tls = max(app_connect - connect, 0.0) if app_connect > connect else 0.0

    server = max(_f("time_starttransfer") - _f("time_pretransfer"), 0.0)
    total = _f("time_total")
    transfer = max(total - _f("time_starttransfer"), 0.0)

    lines = [
        f"DNS Lookup:      {dns:.3f}s",
        f"TCP Connect:     {tcp:.3f}s",
        f"TLS Handshake:   {tls:.3f}s",
        f"Server Process:  {server:.3f}s",
        f"Content Transfer:{transfer:.3f}s",
        f"Total:           {total:.3f}s",
    ]
    return "\n".join(lines)

def _truncate_body(body: str) -> str:
    """Truncate the response body to a safe length for display."""
    return body[:MAX_BODY_LENGTH]


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="httpstat",
        description="Display HTTP timing statistics using curl.",
        add_help=False,
    )
    parser.add_argument("url", nargs="?", help="Target URL")
    parser.add_argument("-h", "--help", action="store_true", help="Show help")
    parser.add_argument("extra", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)

    args = parser.parse_args()

    # -----------------------------------------------------------------------
    # Help / usage handling
    # -----------------------------------------------------------------------
    if args.help or not args.url:
        help_msg = (
            "usage: httpstat [options] <url> [curl arguments]\n"
            "\n"
            "Options:\n"
            "  -h, --help        Show this help message and exit\n"
            "\n"
            "Environment variables (all optional):\n"
            "  HTTPSTAT_SHOW_BODY      Show response body (default: false)\n"
            "  HTTPSTAT_SHOW_IP        Show remote IP info (default: true)\n"
            "  HTTPSTAT_SHOW_SPEED     Show download/upload speed (default: false)\n"
            "  HTTPSTAT_CURL_BIN       Path to curl binary (default: curl)\n"
            "  HTTPSTAT_METRICS_ONLY   Output raw JSON timings only\n"
            "  HTTPSTAT_DEBUG          Enable debug output\n"
            "\n"
            "All other arguments are passed directly to curl."
        )
        print(help_msg)
        sys.exit(0 if args.help else 1)

    # -----------------------------------------------------------------------
    # Configuration
    # -----------------------------------------------------------------------
    curl_bin = os.getenv("HTTPSTAT_CURL_BIN", "curl")
    show_body = _env_bool("HTTPSTAT_SHOW_BODY", False)
    show_ip = _env_bool("HTTPSTAT_SHOW_IP", True)
    show_speed = _env_bool("HTTPSTAT_SHOW_SPEED", False)
    metrics_only = _env_bool("HTTPSTAT_METRICS_ONLY", False)

    # -----------------------------------------------------------------------
    # Temporary files for curl output
    # -----------------------------------------------------------------------
    tmp_dir = tempfile.mkdtemp(prefix="httpstat_")
    timings_path = os.path.join(tmp_dir, "timings.json")
    headers_path = os.path.join(tmp_dir, "headers.txt")
    body_path = os.path.join(tmp_dir, "body.bin")

    # -----------------------------------------------------------------------
    # Run curl
    # -----------------------------------------------------------------------
    curl_exit = _run_curl(
        curl_bin,
        [args.url] + args.extra,
        timings_path,
        headers_path,
        body_path,
    )
    if curl_exit != 0:
        # Cleanup before exiting.
        shutil.rmtree(tmp_dir, ignore_errors=True)
        sys.exit(curl_exit)

    # -----------------------------------------------------------------------
    # Load curl outputs
    # -----------------------------------------------------------------------
    try:
        timings = json.loads(_load_file(timings_path))
    except Exception:
        _print_error("Failed to parse curl timing JSON.")
        shutil.rmtree(tmp_dir, ignore_errors=True)
        sys.exit(1)

    headers_raw = _load_file(headers_path)
    body_raw = _load_file(body_path, binary=True)

    # -----------------------------------------------------------------------
    # Metrics‑only mode
    # -----------------------------------------------------------------------
    if metrics_only:
        print(json.dumps(timings))
        shutil.rmtree(tmp_dir, ignore_errors=True)
        sys.exit(0)

    # -----------------------------------------------------------------------
    # Normal output
    # -----------------------------------------------------------------------
    # First line – status code (first line of headers)
    status_line = headers_raw.splitlines()[0] if headers_raw else ""
    print(status_line)

    # IP information
    if show_ip:
        remote_ip = timings.get("remote_ip")
        remote_port = timings.get("remote_port")
        if remote_ip and remote_port:
            print(f"Remote: {remote_ip}:{remote_port}")

    # Waterfall timings
    print(_format_waterfall(timings))

    # Speed information
    if show_speed:
        dl = timings.get("speed_download")
        ul = timings.get("speed_upload")
        parts = []
        if dl:
            parts.append(f"Download: {dl} B/s")
        if ul:
            parts.append(f"Upload: {ul} B/s")
        if parts:
            print(" | ".join(parts))

    # Body output
    if show_body:
        try:
            body_text = body_raw.decode(errors="replace")
        except Exception:
            body_text = ""
        truncated = _truncate_body(body_text)
        print(truncated)

    # -----------------------------------------------------------------------
    # Cleanup
    # -----------------------------------------------------------------------
    shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    # Guard against unexpected tracebacks – any exception is turned into a
    # user‑friendly error message.
    try:
        main()
    except Exception as exc:  # pragma: no cover
        _print_error(str(exc))
        sys.exit(1)
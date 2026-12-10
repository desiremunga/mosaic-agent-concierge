#!/usr/bin/env python
"""Watchdog for the public preview tunnel.

THE PROBLEM THIS SOLVES
-----------------------
The public link is a Cloudflare Quick Tunnel. Two things kill it:

  1. The `cloudflared` process dies (a closed console, a logoff, a
     crash). Then the link is simply gone.
  2. The process stays alive but the TUNNEL REGISTRATION is revoked
     server-side - the log fills with `Unauthorized: Tunnel not found`
     while the process keeps retrying against a registration that no
     longer exists. This is what happened on 2026-12-06: the process was
     still running, but the hostname it had published had been retired.

Case 2 is the nastier one, because "is the process alive?" is the wrong
question to ask. The right question is "does the published URL still
answer?".

THE WRINKLE WITH A QUICK TUNNEL
-------------------------------
A Quick Tunnel's hostname is RANDOMISED PER LAUNCH. When the tunnel has
to be replaced, the new one has a DIFFERENT name, so the old link is
dead for good and there is nothing to "restore". This watchdog therefore
does not try to preserve a hostname - it keeps A tunnel alive, and it
records the CURRENT hostname in two places the operator can read:

    run/tunnel-state.json   - machine readable, with the checked_at time
    run/PUBLIC-URL.txt      - a single line, for a human to open

The API watchdog (`concierge_watchdog.py`) looks after the service; this
one looks after the tunnel that publishes it. A tunnel in front of a
dead service is a 502, and a live service behind a dead tunnel is
unreachable, so both are needed.

WHAT IT NEVER DOES
------------------
It never binds 0.0.0.0 and never publishes the privileged machine
surface. The tunnel points at the AUTHENTICATED web surface
(127.0.0.1:8811) only. The machine surface (8810) checks no session and
is fully privileged, so publishing it would hand that privilege to
anyone holding the link.

Usage:
    .venv/Scripts/python.exe scripts/tunnel_watchdog.py           check and repair
    .venv/Scripts/python.exe scripts/tunnel_watchdog.py --status  report only
    .venv/Scripts/python.exe scripts/tunnel_watchdog.py --restart replace it now
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

CLOUDFLARED = ROOT / "tools" / "cloudflared.exe"
# The AUTHENTICATED web surface. Never 8810.
TARGET = "http://127.0.0.1:8811"
LOG_PATH = ROOT / "run" / "tunnel.log"
STATE_PATH = ROOT / "run" / "tunnel-state.json"
URL_PATH = ROOT / "run" / "PUBLIC-URL.txt"

HOST_RE = re.compile(r"https://([a-z0-9-]+\.trycloudflare\.com)")


def read_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def public_url(host: str) -> str:
    return f"https://{host}"


def log_hostname() -> str:
    """The hostname the tunnel log currently shows.

    The log is TRUNCATED when a tunnel starts, so this is the hostname of
    the tunnel that is running NOW - not of the one that ran before it.
    """
    try:
        text = LOG_PATH.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    match = HOST_RE.search(text)
    return match.group(1) if match else ""


def tunnel_answers(host: str, timeout: int = 12) -> bool:
    """Does the published URL still answer?

    This is the ONLY meaningful liveness check. The process being alive
    proves nothing: a revoked registration leaves a live process that
    serves nothing.
    """
    if not host:
        return False
    try:
        request = urllib.request.Request(public_url(host) + "/api/health")
        request.add_header("Origin", public_url(host))
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
            return resp.status == 200 and body.get("status") == "ok"
    except Exception:
        return False


def service_answers(timeout: int = 6) -> bool:
    """Is the local web surface serving? A tunnel in front of a dead
    service is a 502, so there is no point replacing the tunnel."""
    try:
        with urllib.request.urlopen(TARGET + "/api/health", timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
            return resp.status == 200 and body.get("status") == "ok"
    except Exception:
        return False


def cloudflared_pids() -> list[int]:
    script = (
        "Get-Process cloudflared -ErrorAction SilentlyContinue | "
        "ForEach-Object { $_.Id }"
    )
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=45,
    ).stdout.strip()
    pids = []
    for line in out.splitlines():
        try:
            pids.append(int(line.strip()))
        except (TypeError, ValueError):
            pass
    return pids


def kill_tunnels() -> None:
    for pid in cloudflared_pids():
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, timeout=30)
    time.sleep(1.5)


def start_tunnel() -> str | None:
    """Start a fresh Quick Tunnel and return its hostname, or None."""
    if not CLOUDFLARED.exists():
        return None
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Truncate the log so the hostname we read back is THIS tunnel's.
    LOG_PATH.write_text("", encoding="utf-8")
    # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP: the tunnel must not
    # die with this script, and it must not inherit a console that a
    # closing shell could kill.
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    creationflags = flags
    handle = LOG_PATH.open("a", encoding="utf-8", errors="replace")
    try:
        subprocess.Popen(
            [str(CLOUDFLARED), "tunnel", "--url", TARGET, "--no-autoupdate"],
            stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            cwd=str(ROOT), creationflags=creationflags,
        )
    finally:
        handle.close()

    for _ in range(45):
        time.sleep(2)
        try:
            text = LOG_PATH.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        match = HOST_RE.search(text)
        if match:
            host = match.group(1)
            # Record the hostname AS SOON AS it is published, BEFORE the
            # health check.
            #
            # This ordering matters. The scheduled task has been observed
            # terminating this process mid-start (exit code 0xC000013A),
            # and the old order - check first, write later - left a
            # WORKING tunnel running under a hostname that nothing on
            # disk knew about. The next run then read the dead hostname
            # from the state file, killed the healthy tunnel and started
            # another one, replacing a working public link with a new
            # hostname every five minutes.
            #
            # Writing first means an interrupted run still leaves a
            # correct pointer behind. The health check then decides
            # whether the tunnel is usable, but it no longer decides
            # whether the hostname is remembered.
            record("starting", host, {"pids": cloudflared_pids()})
            # Do not report a tunnel that is registered but not yet
            # serving. Ask the URL itself.
            if tunnel_answers(host, timeout=15):
                return host
    return None


def record(status: str, host: str = "", detail: dict | None = None) -> None:
    payload = {
        "status": status,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "target": TARGET,
        **({"hostname": host, "url": public_url(host)} if host else {}),
        **(detail or {}),
    }
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if host:
        URL_PATH.write_text(public_url(host) + "\n", encoding="utf-8")


def main() -> int:
    report_only = "--status" in sys.argv
    force = "--restart" in sys.argv
    state = read_state()
    host = state.get("hostname", "")

    if host and tunnel_answers(host) and not force:
        record("healthy", host, {"pids": cloudflared_pids()})
        print(f"Public tunnel: healthy -> {public_url(host)}")
        return 0

    if report_only:
        print("Public tunnel: NOT reachable"
              + (f" (last hostname {host})" if host else ""))
        return 1

    if not service_answers():
        # The service is down. Replacing the tunnel would only publish a
        # 502. The API watchdog owns the service; report and stop.
        record("service-down", host)
        print("Public tunnel: the local web surface (8811) is not answering - "
              "the tunnel was left alone. The API watchdog owns the service.")
        return 1

    # BEFORE killing anything, look at the tunnel that is running RIGHT
    # NOW. The recorded hostname can be stale while the live tunnel is
    # perfectly healthy - that is exactly the state a killed watchdog run
    # leaves behind. Killing a healthy tunnel to replace it with an
    # identical one would retire a working public URL for no reason.
    live_host = log_hostname()
    if not force and live_host and live_host != host and tunnel_answers(live_host):
        record("adopted", live_host, {"pids": cloudflared_pids()})
        print(f"Public tunnel: adopted the running tunnel -> {public_url(live_host)}")
        if host:
            print(f"  (the recorded hostname {host} was dead; it is retired)")
        return 0

    kill_tunnels()
    new_host = start_tunnel()
    if not new_host:
        # The tunnel was published but never confirmed healthy. The
        # hostname is STILL the live one, so keep it recorded rather
        # than falling back to the dead hostname we just retired.
        live = log_hostname()
        if live:
            record("starting-unverified", live, {"pids": cloudflared_pids()})
            print(f"Public tunnel: published {public_url(live)} but it did "
                  f"not answer yet - the next run will check it")
            return 1
        record("restart-failed", host)
        print("Public tunnel: RESTART FAILED - no hostname was published")
        return 1

    record("restarted", new_host, {"pids": cloudflared_pids()})
    print(f"Public tunnel: restarted -> {public_url(new_host)}")
    if host and host != new_host:
        print(f"  NOTE: the previous hostname ({host}) is retired. A Quick "
              f"Tunnel hostname is randomised per launch and cannot be restored.")
        print(f"  The current URL is in {URL_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

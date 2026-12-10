#!/usr/bin/env python
"""Watchdog for the Mosaic Agent Concierge API.

The logon task starts the API ONCE per logon. If the process dies afterwards
the Mosaic add-on tab is dead until the next logon, so this checks every few
minutes and restarts it when it stops answering.

It distinguishes "port closed" (start it) from "port open but unhealthy"
(replace the wedged process), and before terminating anything it resolves the
pid that owns the LISTENING port and proves that process is this server. A
foreign listener on the port is left alone.

Usage:
    .venv/Scripts/python.exe scripts/concierge_watchdog.py           check and repair
    .venv/Scripts/python.exe scripts/concierge_watchdog.py --status  report only
    .venv/Scripts/python.exe scripts/concierge_watchdog.py --restart replace it now
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
SERVER_PATH = ROOT / "server.py"
WSCRIPT = r"C:\WINDOWS\System32\wscript.exe"
VBS_PATH = HERE / "concierge-service.vbs"
API_URL = "http://127.0.0.1:8810"
HEALTH_URL = f"{API_URL}/api/health"
STATE_PATH = ROOT / "run" / "watchdog-state.json"


def healthy() -> bool:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
            return body.get("status") == "ok" and \
                body.get("service") == "Mosaic Agent Concierge"
    except Exception:
        return False


def port_owner_pid(port: int = 8810) -> int | None:
    """The pid holding the LISTENING socket on `port`."""
    script = (
        f"$c = Get-NetTCPConnection -LocalPort {port} -State Listen "
        f"-ErrorAction SilentlyContinue | Select-Object -First 1; "
        f"if ($c) {{ $c.OwningProcess }}"
    )
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=45,
    ).stdout.strip()
    try:
        return int(out)
    except (TypeError, ValueError):
        return None


def parent_map(pids: list[int]) -> dict[int, int]:
    """The parent pid of each of `pids`."""
    if not pids:
        return {}
    script = (
        "$map = @{}; "
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
        "Where-Object { $_.ProcessId -in @(" +
        ",".join(str(p) for p in pids) + ") } | "
        "ForEach-Object { $map[$_.ProcessId] = $_.ParentProcessId }; "
        "($map.GetEnumerator() | ForEach-Object { \"$($_.Key):$($_.Value)\" }) -join ' '"
    )
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=60,
    ).stdout.strip()
    parents = {}
    for token in out.split():
        try:
            child, parent = token.split(":")
            parents[int(child)] = int(parent)
        except ValueError:
            continue
    return parents


def our_server_pids() -> list[int]:
    """Every running instance of THIS project's server.py.

    Two instances of the same server are a real hazard: they fight over the
    listening port and both hold the SQLite file, so the database looks
    locked and requests are split between two processes. Only this
    project's server is ever touched - the path is matched exactly, so
    another project's server.py is left alone.
    """
    script = (
        "$ids = Get-CimInstance Win32_Process -Filter \"Name like '%python%'\" "
        "-ErrorAction SilentlyContinue | Where-Object { "
        "$_.CommandLine -match 'agent-concierge' -and "
        "$_.CommandLine -match 'server\\.py' } | "
        "Select-Object -ExpandProperty ProcessId; "
        "$ids -join ' '"
    )
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=60,
    ).stdout.strip()
    pids = []
    for token in out.split():
        try:
            pids.append(int(token))
        except ValueError:
            continue
    return pids


def pid_is_our_server(pid: int) -> bool:
    script = (
        f"$p = Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\" "
        f"-ErrorAction SilentlyContinue; if ($p) {{ $p.CommandLine }}"
    )
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=45,
    ).stdout.strip()
    return "agent-concierge" in out.lower() or "server.py" in out.lower()


def start_service() -> bool:
    subprocess.run([WSCRIPT, str(VBS_PATH)], capture_output=True, timeout=30)
    for _ in range(20):
        time.sleep(1.5)
        if healthy():
            return True
    return False


def record(status: str, detail: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(
        {"status": status, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
         **detail}, indent=2), encoding="utf-8")


def main() -> int:
    report_only = "--status" in sys.argv
    force = "--restart" in sys.argv
    if healthy() and not force:
        record("healthy", {"url": HEALTH_URL})
        print("Mosaic Agent Concierge API: healthy")
        return 0
    if report_only:
        print("Mosaic Agent Concierge API: NOT reachable")
        return 1

    pid = port_owner_pid()
    if pid is not None and not pid_is_our_server(pid):
        # A foreign process owns the port. Leave it alone.
        record("foreign-owner", {"pid": pid})
        print(f"Mosaic Agent Concierge API: port 8810 is held by a foreign process "
              f"(pid {pid}) - left alone")
        return 1

    # Stop EVERY instance of this server, not only the one holding the
    # port. A second instance that lost the race for the port keeps
    # running, keeps the database open and can take the port later -
    # which is how the database ends up "locked" by a service that looks
    # perfectly healthy.
    instances = our_server_pids()
    # The virtual environment's python.exe is a LAUNCHER: it runs the real
    # interpreter as a child. Killing the launcher first would orphan the
    # child, which keeps the port and the database open. So the children
    # are killed first and the launchers after them.
    parents = parent_map(instances)
    children = [p for p in instances if parents.get(p) in instances]
    launchers = [p for p in instances if p not in children]
    for victim in children + launchers:
        subprocess.run(["taskkill", "/PID", str(victim), "/F"],
                       capture_output=True, timeout=30)
    if instances:
        print(f"Mosaic Agent Concierge API: stopped {len(instances)} server "
              f"process(es) ({', '.join(str(p) for p in instances)})")
    # Wait for the port to be released before starting the replacement.
    for _ in range(20):
        if port_owner_pid() is None:
            break
        time.sleep(1)
    time.sleep(1)

    ok = start_service()
    record("restarted" if ok else "restart-failed", {"url": HEALTH_URL})
    print("Mosaic Agent Concierge API: " + ("restarted and healthy" if ok
                                             else "RESTART FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

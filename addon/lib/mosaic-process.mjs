/**
 * Detecting the Mosaic Companion processes that are already running.
 *
 * Why this needs care: Electron runs several processes from the SAME
 * executable name - the main process plus renderer/GPU children - and
 * Mosaic ALSO spawns the MCP server as another `mosaic-companion.exe`
 * (with `mcp-server.js` in its command line). So "a process called
 * mosaic-companion.exe" does not identify the app's main process.
 *
 * The main process is the one whose parent is NOT itself a Mosaic process.
 * The MCP child IS excluded by that rule, which matters: the MCP child's
 * command line contains no `--remote-debugging-port`, so counting it as a
 * main process would make the guard think the app has no debug port and
 * refuse to attach when it actually does.
 */
import { execFileSync } from 'node:child_process';

/**
 * The Mosaic MAIN processes that are currently running.
 * Returns [{ pid, cmd }], possibly empty.
 */
export function runningMosaic() {
  let raw;
  try {
    raw = execFileSync(
      'powershell.exe',
      [
        '-NoProfile',
        '-NonInteractive',
        '-Command',
        `$procs = @(Get-CimInstance Win32_Process -Filter "Name='mosaic-companion.exe'" -ErrorAction SilentlyContinue);
         $ids = @($procs | ForEach-Object { $_.ProcessId });
         $main = @($procs | Where-Object { $ids -notcontains $_.ParentProcessId });
         ConvertTo-Json -Compress -InputObject @($main | ForEach-Object { [pscustomobject]@{ pid = $_.ProcessId; cmd = $_.CommandLine } })`,
      ],
      { encoding: 'utf8' },
    ).trim();
  } catch {
    return [];
  }
  if (!raw) return [];
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return [];
  }
  if (!Array.isArray(parsed)) parsed = [parsed];
  return parsed.filter((p) => p && p.pid);
}

/**
 * The CDP debug port a command line asks for, or null.
 *
 * A Mosaic the user started from a shortcut has no debug port at all, and
 * a verification run cannot attach to it.
 */
export function debugPort(cmd) {
  const m = /--remote-debugging-port=(\d+)/.exec(cmd || '');
  return m ? Number(m[1]) : null;
}

/**
 * Decide how to obtain a Mosaic instance for a verification run.
 *
 * Mosaic is single-instance: a second launch dies with an uncaught
 * exception while the survivor is unharmed, so the symptom reads as
 * "Mosaic crashed" when only the duplicate died. The verifier therefore
 * never launches blindly.
 *
 * - nothing running        -> launch one; this run owns it and may close it
 * - running WITH a port    -> attach; this run does NOT own it and must
 *                             never close it
 * - running WITHOUT a port -> cannot attach; skip, which is neither a pass
 *                             nor a failure
 *
 * Pure, so every branch can be unit-tested without starting or stopping
 * anything.
 */
export function planMosaicRun(existing, defaultPort) {
  if (!existing || existing.length === 0) {
    return { action: 'launch', port: defaultPort, ownsInstance: true, pid: null, reason: null };
  }
  const withCdp = existing.find((p) => debugPort(p.cmd) !== null);
  if (!withCdp) {
    return {
      action: 'skip',
      port: null,
      ownsInstance: false,
      pid: existing[0].pid,
      reason:
        `Mosaic is already running (pid ${existing[0].pid}) and was NOT started with ` +
        '--remote-debugging-port, so this check cannot attach to it.',
    };
  }
  return {
    action: 'attach',
    port: debugPort(withCdp.cmd),
    ownsInstance: false,
    pid: withCdp.pid,
    reason: null,
  };
}

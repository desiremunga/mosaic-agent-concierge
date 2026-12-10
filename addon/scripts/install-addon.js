#!/usr/bin/env node
/**
 * Install the Agent Concierge add-on into Mosaic Companion.
 *
 * Two things happen here, and both are additive - nothing else in Mosaic's
 * state is touched:
 *
 *  1. The add-on folder is copied into
 *     `%APPDATA%\mosaic-companion\addons\agent-concierge\`, so Mosaic has a
 *     real installed copy of the add-on on disk.
 *  2. One entry is added to `%APPDATA%\mosaic-companion\addon-state.json`
 *     pointing at that installed copy as a `dev` source. There is no
 *     `local` source type - the union is `registry | dev | bundled`.
 *
 * Every existing entry in addon-state.json is preserved verbatim, and the
 * file is backed up before it is written.
 *
 * The manifest is validated BEFORE the state file is touched, using a port
 * of Mosaic's own rules - a rejected manifest fails silently (the add-on
 * never appears as a tab), so catching it here is the difference between a
 * readable error and an empty tab.
 *
 * Usage:  node scripts/install-addon.js [--uninstall]
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');

const ADDON_ID = 'agent-concierge';
const ADDON_SRC = path.join(ROOT, 'mosaic-addon', ADDON_ID);

/** The icon names Mosaic resolves. An unknown name is not an error - it
 *  silently falls back to LayoutGrid - so pick one from the set. */
const KNOWN_ICONS = new Set([
  'Home', 'Settings', 'Star', 'Clock', 'Bot', 'BrainCircuit', 'Plug',
  'MessageSquare', 'Eth', 'Lock', 'Activity', 'Cpu', 'Code2', 'Server', 'Zap',
  'Trophy', 'BarChart3', 'Globe', 'Database', 'Layers', 'Box', 'Shield', 'Hash',
  'Rocket', 'Store', 'Wallet', 'Network', 'Boxes', 'Telescope', 'Sparkles',
  'Power', 'LayoutGrid',
]);

const RESERVED_IPC_NAMESPACES = new Set([
  'wallet', 'media', 'window', 'dialog', 'sandbox', 'toolSandbox', 'chronicle',
  'tools', 'mcp', 'chat', 'ide', 'aimnodes', 'payments-jit', 'addon',
  'addon-api', 'addons', 'tab-prefs',
]);

/**
 * The permissions Mosaic is willing to grant an add-on.
 *
 * This is Mosaic's own vocabulary, ported. A permission that is not in
 * it can never be granted, so a manifest asking for one is a manifest
 * that will fail to activate - silently, because the add-on simply
 * never appears as a tab. Catching it here turns that into a readable
 * error.
 *
 * `nodes:read` is REQUIRED by this add-on: it is the permission that
 * lets the renderer read the user's node registry
 * (addonAPI.nodes.list() and addonAPI.nodes.getSavedAims()).
 */
export const PERMISSION_VOCABULARY = new Set([
  'wallet:read', 'agents:read', 'agents:write', 'mcp:read', 'mcp:call',
  'nodes:read', 'shell:open-external', 'buckets:publish', 'media:camera',
  'media:microphone', 'folders:read',
]);

/**
 * Permissions Mosaic reserves for itself. They are never grantable, so
 * a manifest asking for one is rejected outright.
 */
export const RESERVED_PERMISSIONS = new Set([
  'wallet:sign', 'agents:delete', 'vault:read', 'vault:write',
  'notifications',
]);

/**
 * The permissions this add-on cannot work without.
 */
export const REQUIRED_PERMISSIONS = ['nodes:read'];

function roamingDir() {
  const appData = process.env.APPDATA;
  if (!appData) throw new Error('APPDATA is not set; cannot locate the Mosaic profile.');
  return path.join(appData, 'mosaic-companion');
}

function stamp() {
  return new Date().toISOString().replace(/[:.]/g, '-');
}

/**
 * Resolve the renderer page Mosaic should serve, and repair the manifest to
 * name the file that is actually on disk.
 *
 * The user may rename their renderer page without touching the manifest.
 * Renaming it back would destroy their naming, so instead the manifest is
 * repaired to point at their file. The user's file is never touched.
 *
 * Pure function, so it is unit-testable without touching the filesystem
 * beyond the folder it is given.
 */
export function resolveRendererEntry(addonRoot, manifest) {
  const declared = manifest?.renderer?.entry;
  const rendererDir = path.join(addonRoot, 'renderer');

  if (typeof declared === 'string' && declared && !declared.includes('..')) {
    const abs = path.join(addonRoot, declared);
    if (fs.existsSync(abs) && fs.statSync(abs).isFile()) {
      return { entry: declared, repaired: false, candidates: [] };
    }
  }

  let candidates = [];
  try {
    candidates = fs
      .readdirSync(rendererDir, { withFileTypes: true })
      .filter((e) => e.isFile() && /\.html?$/i.test(e.name))
      .map((e) => path.posix.join('renderer', e.name));
  } catch {
    candidates = [];
  }

  if (candidates.length === 1) {
    return { entry: candidates[0], repaired: true, candidates };
  }
  // Nothing to repair to (no page, or several): keep the declared value so
  // the validator reports exactly what is wrong.
  return { entry: declared ?? '', repaired: false, candidates };
}

/**
 * The permissions a manifest asks for, validated against Mosaic's
 * vocabulary.
 *
 * A manifest that names a permission Mosaic cannot grant, names a
 * RESERVED one, repeats one, or holds a non-string, cannot be
 * installed - it would fail to activate and the add-on would simply
 * never appear. Saying so here is the difference between a readable
 * error and an empty tab.
 *
 * Pure function, so it is unit-testable.
 *
 * @returns {string[]} the declared permissions, in order, de-duplicated.
 * @throws {Error} when a permission is not acceptable.
 */
export function resolvePermissions(man, existing) {
  const declared = man?.permissions;
  const problems = [];

  if (declared !== undefined && !Array.isArray(declared)) {
    throw new Error(
      `Manifest permissions must be an array (is ${JSON.stringify(declared)}).`,
    );
  }

  const list = Array.isArray(declared) ? declared : [];
  const seen = new Set();
  const out = [];

  list.forEach((perm) => {
    if (typeof perm !== 'string' || !perm.trim()) {
      problems.push(
        `permission ${JSON.stringify(perm)} is not a non-empty string`,
      );
      return;
    }
    const value = perm.trim();
    if (RESERVED_PERMISSIONS.has(value)) {
      problems.push(
        `permission "${value}" is reserved by Mosaic and can never be granted`,
      );
      return;
    }
    if (!PERMISSION_VOCABULARY.has(value)) {
      problems.push(
        `permission "${value}" is not in Mosaic's permission vocabulary `
        + `(${Array.from(PERMISSION_VOCABULARY).join(', ')})`,
      );
      return;
    }
    if (seen.has(value)) {
      problems.push(`permission "${value}" is listed twice`);
      return;
    }
    seen.add(value);
    out.push(value);
  });

  const missing = REQUIRED_PERMISSIONS.filter((p) => !seen.has(p));
  if (missing.length) {
    problems.push(
      `the manifest must declare ${missing.map((p) => `"${p}"`).join(', ')} `
      + '- the node registry cannot be read without it',
    );
  }

  if (problems.length) {
    throw new Error(
      `Manifest permissions are not installable:\n  - ${problems.join('\n  - ')}`,
    );
  }

  // The grant is the manifest's own permissions, unioned with whatever
  // was already granted. Mosaic refuses to activate an add-on whose
  // manifest asks for a permission the entry has not granted, so the two
  // must always agree.
  const prior = Array.isArray(existing?.grantedPermissions)
    ? existing.grantedPermissions
    : [];
  const granted = [];
  [...prior, ...out].forEach((perm) => {
    if (typeof perm === 'string' && !granted.includes(perm)) granted.push(perm);
  });
  return granted;
}

/**
 * Validate the manifest against the rules Mosaic enforces, so a bad manifest
 * fails here with a readable message instead of silently never appearing as
 * a tab.
 */
export function validateManifest(man, folderName) {
  const problems = [];
  if (man.manifestVersion !== 1) {
    problems.push(`manifestVersion must be exactly 1 (is ${JSON.stringify(man.manifestVersion)})`);
  }
  if (man.id !== ADDON_ID) problems.push(`manifest.id "${man.id}" !== "${ADDON_ID}"`);
  if (man.id !== folderName) {
    problems.push(`manifest.id "${man.id}" !== folder name "${folderName}"`);
  }
  if (!/^[a-z][a-z0-9-]{1,40}$/.test(man.id || '')) {
    problems.push('manifest.id must match /^[a-z][a-z0-9-]{1,40}$/');
  }
  if (!man.version) problems.push('manifest.version is required');
  else if (!/^\d+\.\d+\.\d+/.test(String(man.version))) {
    problems.push(`manifest.version "${man.version}" is not valid semver`);
  }
  const name = man.name || '';
  if (name.length < 1 || name.length > 40) {
    problems.push(`manifest.name must be 1-40 chars (is ${name.length})`);
  }
  const desc = man.description || '';
  if (desc.length < 1 || desc.length > 200) {
    problems.push(`manifest.description must be 1-200 chars (is ${desc.length})`);
  }
  if (man.mountPoint !== 'tab') problems.push('mountPoint must be "tab"');
  const ns = man.ipcNamespace || '';
  if (!/^[a-z][a-z0-9-]{1,40}$/.test(ns)) {
    problems.push(`ipcNamespace "${ns}" must match /^[a-z][a-z0-9-]{1,40}$/`);
  }
  if (RESERVED_IPC_NAMESPACES.has(ns)) {
    problems.push(`ipcNamespace "${ns}" is reserved by Mosaic`);
  }
  const tab = man.tab || {};
  if (!tab.label) problems.push('tab.label is required');
  else if (tab.label.length > 24) problems.push(`tab.label must be 1-24 chars (is ${tab.label.length})`);
  if (!tab.icon) problems.push('tab.icon is required');
  else if (!KNOWN_ICONS.has(tab.icon)) {
    problems.push(`tab.icon "${tab.icon}" is not a known icon (it would silently fall back to LayoutGrid)`);
  }
  if (tab.order !== undefined && !Number.isInteger(tab.order)) {
    problems.push('tab.order must be an integer if present');
  }
  const entry = man.renderer?.entry;
  if (!entry) problems.push('renderer.entry is required for mountPoint "tab"');
  else {
    if (entry.includes('..')) problems.push('renderer.entry must not contain ".."');
    if (!fs.existsSync(path.join(ADDON_SRC, entry))) {
      problems.push(`renderer entry "${entry}" does not exist under the add-on folder`);
    }
  }
  if (man.updates?.checkMode && !['manual', 'automatic'].includes(man.updates.checkMode)) {
    problems.push('updates.checkMode must be "manual" or "automatic"');
  }
  // The permissions are checked with the same rules the grant uses, so
  // a manifest that cannot be granted is rejected before anything is
  // written to disk.
  try {
    resolvePermissions(man, null);
  } catch (err) {
    for (const line of String(err.message).split('\n')) {
      const trimmed = line.replace(/^\s*-\s*/, '').trim();
      if (trimmed) problems.push(trimmed);
    }
  }
  if (problems.length) {
    throw new Error(`Manifest is not installable:\n  - ${problems.join('\n  - ')}`);
  }
  return man;
}

/** Recursive copy that never deletes anything in the destination tree. */
function copyTree(src, dest) {
  fs.mkdirSync(dest, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    const s = path.join(src, entry.name);
    const d = path.join(dest, entry.name);
    if (entry.isDirectory()) copyTree(s, d);
    else if (entry.isFile()) fs.copyFileSync(s, d);
  }
}

function main() {
  const profile = roamingDir();
  const statePath = path.join(profile, 'addon-state.json');
  if (!fs.existsSync(statePath)) {
    throw new Error(`No addon-state.json at ${statePath} - has Mosaic been run at least once?`);
  }
  if (!fs.existsSync(ADDON_SRC)) {
    throw new Error(`Add-on source folder not found: ${ADDON_SRC}`);
  }

  const uninstall = process.argv.includes('--uninstall');

  // Resolve the renderer page against what is on disk BEFORE validating, so
  // a manifest naming a page the user renamed gets repaired rather than
  // failing. The user's page file is never touched.
  const manifestPath = path.join(ADDON_SRC, 'manifest.json');
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  const resolution = resolveRendererEntry(ADDON_SRC, manifest);
  if (resolution.repaired) {
    manifest.renderer.entry = resolution.entry;
    fs.writeFileSync(manifestPath, `${JSON.stringify(manifest, null, 2)}\n`);
    console.log(`Repaired manifest renderer.entry -> ${resolution.entry}`);
  }
  const man = validateManifest(manifest, path.basename(ADDON_SRC));

  const installDir = path.join(profile, 'addons', ADDON_ID);

  if (uninstall) {
    const state = JSON.parse(fs.readFileSync(statePath, 'utf8'));
    if (state.addons) delete state.addons[ADDON_ID];
    const backup = `${statePath}.${ADDON_ID}-uninstall.bak-${stamp()}`;
    fs.writeFileSync(backup, fs.readFileSync(statePath, 'utf8'));
    fs.writeFileSync(statePath, JSON.stringify(state, null, 2));
    console.log(`Removed "${ADDON_ID}" from ${statePath}`);
    console.log(`Backup: ${backup}`);
    console.log(
      `The installed folder ${installDir} was left in place; remove it by hand if you want it gone.`,
    );
    return;
  }

  // 1. Install the copy.
  if (fs.existsSync(installDir)) {
    const backupDir = `${installDir}.bak-${stamp()}`;
    fs.renameSync(installDir, backupDir);
    console.log(`Previous installed copy moved aside: ${backupDir}`);
  }
  copyTree(ADDON_SRC, installDir);
  console.log(`Installed add-on files -> ${installDir}`);

  // 2. Register it, preserving every pre-existing entry.
  const state = JSON.parse(fs.readFileSync(statePath, 'utf8'));
  state.addons = state.addons ?? {};
  const existing = state.addons[ADDON_ID];
  const now = new Date().toISOString();
  // Activation refuses to run when the manifest asks for a permission the
  // entry has not granted, so grant exactly what the manifest declares -
  // and validate it first, so a bad permission fails loudly here instead
  // of silently leaving the add-on unable to activate.
  const granted = resolvePermissions(man, existing);
  state.addons[ADDON_ID] = {
    version: man.version,
    activated: true,
    installedAt: existing?.installedAt ?? now,
    updatedAt: now,
    grantedPermissions: granted,
    linkVisibilityToActivation: existing?.linkVisibilityToActivation ?? true,
    updateCheckMode: man.updates?.checkMode ?? 'manual',
    source: { type: 'dev', path: installDir },
    name: man.name,
    description: man.description,
    buckets: existing?.buckets ?? { publishes: [], reads: [] },
    // NOTE: `lastError` is deliberately NOT copied across. Mosaic sets it
    // when activation fails and only clears it on the next successful
    // activation, so carrying the old one forward makes a repaired add-on
    // look broken long after the cause is fixed.
  };

  const stateBackup = `${statePath}.${ADDON_ID}.bak-${stamp()}`;
  fs.writeFileSync(stateBackup, fs.readFileSync(statePath, 'utf8'));
  fs.writeFileSync(statePath, JSON.stringify(state, null, 2));

  console.log(`Registered "${ADDON_ID}" ${man.version} in ${statePath}`);
  console.log(`  source : dev -> ${installDir}`);
  console.log(`  backup : ${stateBackup}`);
  console.log(`  granted permissions: ${granted.length ? granted.join(', ') : '(none)'}`);
  if (granted.includes('nodes:read')) {
    console.log('  nodes:read is granted - the node registry can be read.');
  }
  console.log('');
  console.log('A manifest change only takes effect after a REINSTALL.');
  console.log('Restart Mosaic Companion (or use Addons -> Reload) to load it.');
  console.log('Re-running this installer is safe: it installs the same files');
  console.log('and grants the same permissions again.');
  console.log('Next: node addon/mcp/setup.js   (registers the MCP tools)');
}

// Only install when this file is the entry point. Importing it - as a unit
// test does - must not install anything as a side effect.
//
// The comparison must be done with pathToFileURL: `import.meta.url` is
// `file:///C:/...` with forward slashes while `process.argv[1]` is
// `C:\...` with backslashes, so a naive `file://${argv[1]}` comparison never
// matches on Windows and the block silently never runs.
if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href
) {
  main();
}
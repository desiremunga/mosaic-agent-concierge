#!/usr/bin/env node
/**
 * Register the Agent Concierge MCP server with Mosaic Companion, and publish
 * the renderer's config.js.
 *
 * Writes one entry into `%APPDATA%\mosaic-companion\mcp-plugins.json`,
 * preserving every other plugin's entry, and backs that file up first.
 *
 * `command` is the absolute path of the Node interpreter that runs the server
 * script - Mosaic inherits its own PATH when spawning the child, so a bare
 * `node` would resolve to whatever Mosaic finds first.
 *
 * `env` carries no secrets. The API base URL is a loopback address and there
 * is no credential of any kind in this product.
 *
 * The API base URL is read from ONE canonical source - AC_API_BASE - and the
 * same value is written into both the plugin registration and the renderer's
 * config.js. The two halves are written by different files, so deriving them
 * from one value is what stops the assistant's tools and the user's page from
 * talking to different servers.
 *
 * Usage:
 *   node mcp/setup.js          register the MCP server and publish config.js
 *   node mcp/setup.js --remove remove the registration
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');

const PLUGIN_ID = 'agent-concierge-mcp';
const PLUGIN_NAME = 'agent-concierge';
const SERVER_SCRIPT = path.join(HERE, 'server.js');

/** The ONE canonical API base. Both halves of the integration read this. */
const API_BASE = (process.env.AC_API_BASE || 'http://127.0.0.1:8810').replace(/\/+$/, '');

function roamingDir() {
  const appData = process.env.APPDATA;
  if (!appData) throw new Error('APPDATA is not set; cannot locate the Mosaic profile.');
  return path.join(appData, 'mosaic-companion');
}

function stamp() {
  return new Date().toISOString().replace(/[:.]/g, '-');
}

/** The installed add-on folder - where config.js has to be published. */
function installedAddonDir(profile) {
  return path.join(profile, 'addons', PLUGIN_NAME);
}

/**
 * Write renderer/config.js into the add-on folder.
 *
 * The renderer runs on the `mosaic-addon://agent-concierge` origin and cannot
 * read process env, so the API base URL has to be published into a file the
 * page loads before its own script. The file is readable by the renderer, so
 * it must never contain a secret - it does not.
 */
export function publishConfig(targetDir) {
  const rendererDir = path.join(targetDir, 'renderer');
  fs.mkdirSync(rendererDir, { recursive: true });
  const file = path.join(rendererDir, 'config.js');
  const body = `/**
 * Published configuration for the Agent Concierge add-on.
 *
 * Written by \`node addon/mcp/setup.js\` and read by the renderer page before
 * the page's own script runs. The renderer cannot read process env, so
 * anything the page needs - the API base URL above all - is published here.
 *
 * It contains no secrets.
 */
window.AC_ADDON_CONFIG = {
  // Absolute base URL of the local API. The renderer runs on the
  // \`mosaic-addon://agent-concierge\` origin, so a relative \`/api/...\`
  // fetch would resolve against that scheme and 404.
  apiBaseUrl: '${API_BASE}',

  // Mode is informational only: 'local' means the API runs on this machine.
  mode: 'local',

  // The origin the API allows this page to call from. The API refuses every
  // other browser origin with 403.
  addonOrigin: 'mosaic-addon://agent-concierge',

  // Published by the setup script so the page can show where the data comes
  // from. Never put credentials here.
  generatedAt: '${new Date().toISOString()}'
};
`;
  fs.writeFileSync(file, body, 'utf8');
  return file;
}

function loadPlugins(file) {
  if (!fs.existsSync(file)) return [];
  const raw = fs.readFileSync(file, 'utf8').trim();
  if (!raw) return [];
  return JSON.parse(raw);
}

function main() {
  const profile = roamingDir();
  fs.mkdirSync(profile, { recursive: true });
  const pluginsFile = path.join(profile, 'mcp-plugins.json');

  const remove = process.argv.includes('--remove');
  const existing = loadPlugins(pluginsFile);
  const preserved = existing.filter((p) => p.id !== PLUGIN_ID && p.name !== PLUGIN_NAME);

  let plugins;
  if (remove) {
    plugins = preserved;
  } else {
    plugins = [
      ...preserved,
      {
        name: PLUGIN_NAME,
        id: PLUGIN_ID,
        description:
          'Mosaic Agent Concierge - one local intelligence layer over a network of ' +
          'specialist agents. Use concierge_ask for any request in the user\'s own ' +
          'words ("I want to spend two weeks in Cameroon in August" or "prepare our ' +
          'marketing campaign and get supplier quotes for office furniture"): the ' +
          'Concierge understands the intent, discovers agents by CAPABILITY, ' +
          'delegates the pieces, negotiates prices and lead times, and returns one ' +
          'combined result with the estimated cost and anything still missing. ' +
          'concierge_control_centre lists active projects, agents working and ' +
          'approvals awaiting the user; concierge_approvals lists the approval ' +
          'requests and concierge_decide records the owner\'s decision. IMPORTANT: ' +
          'there is NO tool that books, pays, sends, signs or orders. The Concierge ' +
          'prepares drafts and raises an approval request; only the owner carries ' +
          'them out. It has two separate workspaces (personal and business) and ' +
          'never mixes data between them. ALL bundled figures are synthetic ' +
          'demonstration data, not real quotes, prices or availability.',
        transport: 'stdio',
        command: process.execPath,
        args: [SERVER_SCRIPT],
        env: { AC_API_BASE: API_BASE },
        autoConnect: true,
      },
    ];
  }

  const backup = `${pluginsFile}.${PLUGIN_ID}.bak-${stamp()}`;
  if (fs.existsSync(pluginsFile)) {
    fs.writeFileSync(backup, fs.readFileSync(pluginsFile, 'utf8'));
  }
  fs.writeFileSync(pluginsFile, JSON.stringify(plugins, null, 2));

  if (remove) {
    console.log(`Removed "${PLUGIN_NAME}" from ${pluginsFile}`);
    console.log(`Backup: ${backup}`);
    return;
  }

  console.log(`Registered "${PLUGIN_NAME}" in ${pluginsFile}`);
  console.log(`  command : ${process.execPath}`);
  console.log(`  args    : ${SERVER_SCRIPT}`);
  console.log(`  api base: ${API_BASE}`);
  console.log(`  backup  : ${backup}`);

  // Publish the renderer config into BOTH the installed add-on folder and the
  // source folder. The installed copy is what Mosaic serves; the source copy
  // keeps the project self-describing and makes a reinstall idempotent.
  const addonDir = installedAddonDir(profile);
  if (fs.existsSync(addonDir)) {
    const f = publishConfig(addonDir);
    console.log(`Published renderer config -> ${f}`);
  }
  const sourceAddon = path.join(ROOT, 'mosaic-addon', PLUGIN_NAME);
  if (fs.existsSync(sourceAddon)) {
    const f = publishConfig(sourceAddon);
    console.log(`Published source config   -> ${f}`);
  }

  console.log('');
  console.log('Mosaic reads this file once at startup. Restart Mosaic Companion, or use');
  console.log('MCP Servers -> Refresh then Connect on the agent-concierge entry.');
}

main();

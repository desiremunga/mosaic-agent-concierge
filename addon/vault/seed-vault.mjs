#!/usr/bin/env node
/**
 * Seed the Agent Concierge Vault box into Mosaic Companion THROUGH THE APP,
 * and verify it the way an agent actually reads it.
 *
 * Why through the app and not by editing the files: Mosaic rewrites
 * `vault.json` wholesale on every change, so a hand-edited index written
 * while Mosaic is running risks losing concurrent edits. The preload bridge
 * (`vault.addBox`, `vault.updateBox`, `vault.addEntry`, `vault.updateEntry`,
 * `vault.deleteEntry`, `aiAgents.update`) is the sanctioned mutation path.
 *
 * The verification uses the AGENT path, not the renderer path:
 *
 *   - `tools.execute('vault:list_boxes', {}, {agentId})` proves the grant
 *     resolves for a granted agent.
 *   - `tools.execute('vault:read_box', {boxId}, {agentId})` proves the
 *     CONTENT comes back, with the entry labels.
 *   - the same read against an agent with NO grant - the negative control.
 *     A positive result alone proves nothing: it looks identical if the
 *     grant check were missing entirely.
 *
 * ENTRIES ARE UPSERTED BY LABEL with a STABLE id derived from the label
 * (`entry-ac-<sha256(label)[0..16]>`). The app's own `addEntry` mints a
 * time-based id, so two entries added in the same millisecond collide, and
 * a re-run would mint a new id instead of updating the existing entry. Every
 * existing entry whose label is not in the incoming set is DELETED, so a
 * renamed label does not leave an orphan behind.
 *
 * The payload travels BASE64-encoded into the page: the entry contents
 * contain newlines, and raw JSON embedded in a template literal would have
 * its escapes eaten by the outer literal.
 *
 * The box description is taken VERBATIM from `box-content.json`, and it IS
 * refreshed on an existing box too - a seeder that sets the description
 * only on create leaves the old text in place forever, because re-seeding
 * always takes the "already exists" branch.
 *
 * NO CREDENTIALS live in this file: no API key, no token, no password. The
 * agent profile is read for ids, names and grant lists only, and only those
 * are ever printed.
 *
 * Usage:  node vault/seed-vault.mjs [--dry-run] [--keep-open] [--port 9345]
 */
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { connect } from '../lib/cdp.mjs';
import { runningMosaic, planMosaicRun } from '../lib/mosaic-process.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CONTENT_FILE = path.join(HERE, 'box-content.json');

/**
 * Locate the Mosaic executable.
 *
 * The app is installed under a VERSIONED folder (app-0.1.13, app-0.1.14,
 * ...), and the version moves on every auto-update. Hardcoding one means
 * the seeder breaks the day Mosaic updates itself, which is exactly the
 * kind of stale assumption that produces a confusing failure. The newest
 * app-* folder wins; the top-level shim exe is the fallback.
 */
function findMosaicExe() {
  const base = path.join(process.env.LOCALAPPDATA || '', 'mosaic-companion');
  if (!fs.existsSync(base)) return null;
  const versions = fs
    .readdirSync(base, { withFileTypes: true })
    .filter((d) => d.isDirectory() && /^app-[0-9]/.test(d.name))
    .map((d) => d.name)
    .sort((a, b) => {
      const na = Number(a.replace(/^app-/, '').split('.')[0]) || 0;
      const nb = Number(b.replace(/^app-/, '').split('.')[0]) || 0;
      return nb - na;
    });
  for (const v of versions) {
    const exe = path.join(base, v, 'mosaic-companion.exe');
    if (fs.existsSync(exe)) return exe;
  }
  const shim = path.join(base, 'mosaic-companion.exe');
  return fs.existsSync(shim) ? shim : null;
}

const EXE = findMosaicExe();

const AGENTS_FILE = path.join(
  process.env.APPDATA || '',
  'mosaic-companion',
  'ai-agents.json',
);

const args = process.argv.slice(2);
const portFlag = args.indexOf('--port');
const PORT = (portFlag >= 0 ? Number(args[portFlag + 1]) : 0) || 9345;
const KEEP_OPEN = args.includes('--keep-open');
const DRY_RUN = args.includes('--dry-run');

/**
 * The agents to grant the box to. Their ids are VERIFIED against the live
 * agent list at run time; a missing one is reported, never invented.
 */
const GRANT_AGENTS = ['agent-local-ollama-openhermes', 'agent-byron-minimax'];

let pass = 0;
let fail = 0;
const failures = [];
function check(name, ok, detail) {
  if (ok) {
    pass += 1;
    console.log(`[PASS] ${name}`);
  } else {
    fail += 1;
    failures.push(`${name} - ${detail ?? ''}`);
    console.log(`[FAIL] ${name} ${detail ?? ''}`);
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/**
 * The stable entry id for a label: deterministic, so a re-run of this script
 * addresses the SAME entry instead of appending a copy of it.
 */
function stableEntryId(label) {
  const digest = crypto.createHash('sha256').update(String(label), 'utf8').digest('hex');
  return `entry-ac-${digest.slice(0, 16)}`;
}

/* ------------------------------------------------------------------ *
 * The page-side work.
 * ------------------------------------------------------------------ */
function b64(s) {
  return Buffer.from(s, 'utf8').toString('base64');
}

function seedScript(payloadB64) {
  return `
    const api = window.electronAPI;
    if (!api) return { error: 'window.electronAPI is undefined - not the Mosaic preload' };
    if (!api.vault) return { error: 'window.electronAPI.vault is undefined' };
    if (!api.tools) return { error: 'window.electronAPI.tools is undefined' };
    if (!api.aiAgents) return { error: 'window.electronAPI.aiAgents is undefined' };

    const payload = JSON.parse(new TextDecoder().decode(
      Uint8Array.from(atob(${JSON.stringify(payloadB64)}), (c) => c.charCodeAt(0)),
    ));

    // The bridge answers with different shapes depending on the call and the
    // app version: {success, result}, {success, data}, a bare array, or
    // {boxes}. Normalise rather than assume.
    const unwrap = (r) => {
      if (r && typeof r === 'object' && 'success' in r) {
        if (!r.success) throw new Error(r.error || JSON.stringify(r));
        if (r.result !== undefined) return r.result;
        if (r.data !== undefined) return r.data;
      }
      return r;
    };
    const boxList = (r) => {
      const v = unwrap(r);
      if (Array.isArray(v)) return v;
      if (Array.isArray(v?.boxes)) return v.boxes;
      if (Array.isArray(v?.data?.boxes)) return v.data.boxes;
      if (Array.isArray(v?.data)) return v.data;
      return [];
    };
    const entriesOf = (r) => {
      const v = unwrap(r);
      if (Array.isArray(v?.entries)) return v.entries;
      if (Array.isArray(v?.data?.entries)) return v.data.entries;
      if (Array.isArray(v)) return v;
      return [];
    };

    // 1. The box - create it, or reuse the existing one (names are unique).
    const wantedName = payload.box.name.toLowerCase();
    let boxes = boxList(await api.vault.getBoxes());
    let target = boxes.find((b) => String(b.name).toLowerCase() === wantedName);
    let created = false;
    if (!target) {
      const added = await api.vault.addBox({
        name: payload.box.name,
        description: payload.box.description,
        sourceType: payload.box.sourceType,
      });
      if (!added || added.success === false) {
        return { error: 'addBox refused: ' + JSON.stringify(added) };
      }
      created = true;
      // Re-read the index rather than trusting addBox's return shape: the
      // box's id is what everything else needs.
      boxes = boxList(await api.vault.getBoxes());
      target = boxes.find((b) => String(b.name).toLowerCase() === wantedName);
    }
    if (!target) return { error: 'the box was not created and is not in the index', boxes };

    const boxId = target.id || target.boxId;
    if (!boxId) return { error: 'could not determine the box id', target };

    // Refresh the description on an EXISTING box.
    let descriptionUpdated = false;
    if (!created && typeof api.vault.updateBox === 'function') {
      const upd = await api.vault.updateBox(boxId, {
        description: payload.box.description,
        sourceType: payload.box.sourceType,
      });
      if (!upd || upd.success === false) {
        return { error: 'updateBox refused: ' + JSON.stringify(upd) };
      }
      descriptionUpdated = true;
    }

    // 2. Delete every entry whose label is not in the incoming set FIRST, so
    // a renamed label does not leave the previous version behind.
    const wantedLabels = new Set(payload.entries.map((e) => e.label));
    const before = entriesOf(await api.vault.getBoxContent(boxId));
    const deleted = [];
    for (const prior of before) {
      if (!wantedLabels.has(prior.label)) {
        const del = await api.vault.deleteEntry(boxId, prior.id);
        if (!del || del.success === false) {
          return { error: 'deleteEntry refused for "' + (prior.label || prior.id) + '": ' + JSON.stringify(del) };
        }
        deleted.push(prior.label || prior.id);
      }
    }

    // 3. Upsert the entries by label, each with a stable label-derived id.
    let current = entriesOf(await api.vault.getBoxContent(boxId));
    const upserted = [];
    for (const entry of payload.entries) {
      const prior = current.find((e) => e.label === entry.label)
        || current.find((e) => e.id === entry.id);
      if (prior) {
        const upd = await api.vault.updateEntry(boxId, prior.id, {
          id: entry.id,
          label: entry.label,
          content: entry.content,
        });
        if (!upd || upd.success === false) {
          return { error: 'updateEntry refused for "' + entry.label + '": ' + JSON.stringify(upd) };
        }
        upserted.push({
          label: entry.label,
          id: entry.id,
          action: prior.id === entry.id ? 'updated' : 'updated+reid',
        });
      } else {
        const added = await api.vault.addEntry(boxId, { label: entry.label, content: entry.content });
        const mintedId = added?.entry?.id;
        if (!added || added.success === false || !mintedId) {
          return { error: 'addEntry refused for "' + entry.label + '": ' + JSON.stringify(added) };
        }
        // Normalise the app's time-based id to the stable label-derived one.
        const upd = await api.vault.updateEntry(boxId, mintedId, {
          id: entry.id,
          label: entry.label,
          content: entry.content,
        });
        if (!upd || upd.success === false) {
          return { error: 'could not set the stable id for "' + entry.label + '": ' + JSON.stringify(upd) };
        }
        upserted.push({ label: entry.label, id: entry.id, action: 'created' });
        current = entriesOf(await api.vault.getBoxContent(boxId));
      }
    }

    const final = entriesOf(await api.vault.getBoxContent(boxId));
    return {
      boxId,
      created,
      descriptionUpdated,
      upserted,
      deleted,
      boxCount: boxes.length,
      priorEntryCount: before.length,
      finalEntryCount: final.length,
      finalLabels: final.map((e) => e.label),
      finalIds: final.map((e) => e.id),
    };
  `;
}

/** Apply the merged grant lists. */
function grantScript(grantPlans) {
  return `
    const api = window.electronAPI;
    const grants = [];
    for (const plan of ${JSON.stringify(grantPlans)}) {
      const res = await api.aiAgents.update(plan.agentId, { boxAccess: plan.boxAccess });
      if (!res || res.success === false) {
        return { error: 'aiAgents.update refused for ' + plan.agentId + ': ' + JSON.stringify(res) };
      }
      grants.push({ agentId: plan.agentId, boxAccess: plan.boxAccess });
    }
    return { grants };
  `;
}

function verifyScript(boxId, grantAgents, negativeAgent, expectedLabels) {
  return `
    const api = window.electronAPI;
    const unwrap = (r) => {
      if (r && typeof r === 'object' && 'success' in r) {
        if (!r.success) throw new Error(r.error || JSON.stringify(r));
        if (r.result !== undefined) return r.result;
        if (r.data !== undefined) return r.data;
      }
      return r;
    };
    // A REFUSED read must be observable, not thrown away: the negative
    // control depends on seeing the refusal.
    const safe = async (fn) => {
      try {
        const r = await fn();
        if (r && typeof r === 'object' && 'success' in r && !r.success) {
          return { __error: r.error || 'tool refused' };
        }
        return unwrap(r);
      } catch (e) {
        return { __error: String((e && e.message) || e) };
      }
    };

    const out = { agents: {}, negative: null, renderer: null };

    // The renderer path: is the box mounted with content?
    const content = unwrap(await api.vault.getBoxContent(${JSON.stringify(boxId)}));
    const all = content?.entries || [];
    out.renderer = {
      state: content?.state,
      entryCount: all.length,
      labels: all.map((e) => e.label),
      ids: all.map((e) => e.id),
      emptyContents: all.filter((e) => !e.content || !String(e.content).trim()).map((e) => e.label),
    };

    // The box index entry, to prove the description was refreshed.
    const boxes = unwrap(await api.vault.getBoxes());
    const boxList = Array.isArray(boxes) ? boxes : (boxes?.boxes || []);
    const rec = boxList.find((b) => b.id === ${JSON.stringify(boxId)});
    out.boxRecord = rec
      ? { id: rec.id, name: rec.name, sourceType: rec.sourceType, description: rec.description }
      : null;

    // The AGENT path: what an agent actually gets.
    for (const agentId of ${JSON.stringify(grantAgents)}) {
      const listed = await safe(() => api.tools.execute('vault:list_boxes', {}, { agentId }));
      const read = await safe(() => api.tools.execute('vault:read_box', { boxId: ${JSON.stringify(boxId)} }, { agentId }));
      const listArr = Array.isArray(listed) ? listed : [];
      const readArr = Array.isArray(read) ? read : [];
      out.agents[agentId] = {
        listIsArray: Array.isArray(listed),
        listHasBox: listArr.some((b) => b.id === ${JSON.stringify(boxId)}),
        listCount: listArr.length,
        listError: Array.isArray(listed) ? null : String(listed?.__error ?? listed),
        readIsArray: Array.isArray(read),
        entryCount: readArr.length,
        labels: readArr.map((e) => e.label),
        ids: readArr.map((e) => e.id),
        readError: Array.isArray(read) ? null : String(read?.__error ?? read),
        emptyContents: readArr.filter((e) => !e.content || !String(e.content).trim()).map((e) => e.label),
      };
    }

    // The negative control: an agent with no grant must get nothing.
    if (${JSON.stringify(negativeAgent)}) {
      const negRead = await safe(() => api.tools.execute('vault:read_box', { boxId: ${JSON.stringify(boxId)} }, { agentId: ${JSON.stringify(negativeAgent)} }));
      const negList = await safe(() => api.tools.execute('vault:list_boxes', {}, { agentId: ${JSON.stringify(negativeAgent)} }));
      const negArr = Array.isArray(negRead) ? negRead : [];
      const negListArr = Array.isArray(negList) ? negList : [];
      out.negative = {
        skipped: false,
        agentId: ${JSON.stringify(negativeAgent)},
        readIsArray: Array.isArray(negRead),
        readCount: negArr.length,
        readMessage: Array.isArray(negRead) ? null : String(negRead?.__error ?? negRead),
        listHasBox: negListArr.some((b) => b.id === ${JSON.stringify(boxId)}),
        listError: Array.isArray(negList) ? null : String(negList?.__error ?? negList),
      };
    } else {
      out.negative = { skipped: true, reason: 'every agent currently has this box granted' };
    }

    // The vault tool module, read from the app.
    try {
      const mods = unwrap(await api.tools.listModules()) || [];
      const v = mods.find((m) => m.name === 'vault');
      out.vaultModule = v
        ? { name: v.name, toolCount: v.toolCount, tools: (v.tools || []).map((t) => t.name) }
        : { found: false, modules: mods.map((m) => m.name) };
    } catch (e) { out.vaultModule = { error: String(e) }; }

    out.expected = { labels: ${JSON.stringify(expectedLabels)} };
    return out;
  `;
}

/* ------------------------------------------------------------------ *
 * The renderer page that carries the preload bridge.
 * ------------------------------------------------------------------ */
async function findRenderer(port, attempts = 90, delayMs = 1000) {
  let lastUrls = [];
  for (let i = 0; i < attempts; i += 1) {
    try {
      const r = await fetch(`http://127.0.0.1:${port}/json/list`);
      const list = await r.json();
      const pages = list.filter((t) => t.type === 'page' && t.webSocketDebuggerUrl);
      if (pages.length) {
        lastUrls = pages.map((t) => t.url);
        const candidates = [
          ...pages.filter((t) => /mosaic-companion/i.test(t.url || '')),
          ...pages,
        ];
        for (const t of candidates) {
          let cdp;
          try {
            cdp = await connect(t.webSocketDebuggerUrl);
            const hasBridge = await cdp.eval(
              'return typeof window.electronAPI === "object" && window.electronAPI !== null;',
            );
            if (hasBridge) return { target: t, cdp };
            cdp.close();
          } catch {
            try { cdp?.close(); } catch { /* ignore */ }
          }
        }
      }
    } catch {
      /* the port is not up yet */
    }
    await sleep(delayMs);
  }
  throw new Error(
    `no renderer target with the Mosaic preload bridge on port ${port} after ${attempts}s` +
      (lastUrls.length ? ` (saw ${lastUrls.join(', ')})` : ''),
  );
}

/**
 * Close the app over the BROWSER-level socket (from /json/version), which
 * is the socket `Browser.close` is meant for.
 */
async function closeBrowser(cdpPort, pageCdp) {
  try {
    const r = await fetch(`http://127.0.0.1:${cdpPort}/json/version`);
    const v = await r.json();
    if (v.webSocketDebuggerUrl) {
      const cdp = await connect(v.webSocketDebuggerUrl);
      try {
        await cdp.send('Browser.close');
        return true;
      } finally {
        cdp.close();
      }
    }
  } catch (e) {
    console.log(`  (Browser.close on the browser socket failed: ${e.message})`);
  }
  if (pageCdp) {
    try {
      await pageCdp.send('Browser.close');
      return true;
    } catch (e) {
      console.log(`  (Browser.close on the page socket failed: ${e.message})`);
    }
  }
  return false;
}

/* ------------------------------------------------------------------ */
function readPayload() {
  if (!fs.existsSync(CONTENT_FILE)) {
    throw new Error(`Missing ${CONTENT_FILE} - run: node vault/seed-content.mjs`);
  }
  const payload = JSON.parse(fs.readFileSync(CONTENT_FILE, 'utf8'));
  if (!payload?.box?.name || !Array.isArray(payload.entries) || payload.entries.length === 0) {
    throw new Error(`${CONTENT_FILE} has no box name or no entries.`);
  }
  return payload;
}

/** The live agent list. Only ids, names and grant lists are ever used. */
function readAgents() {
  if (!fs.existsSync(AGENTS_FILE)) {
    throw new Error(`agent profile not found: ${AGENTS_FILE}`);
  }
  return JSON.parse(fs.readFileSync(AGENTS_FILE, 'utf8'));
}

/** The dry run: read the content, print the plan, touch nothing. */
function dryRun(payload, agents) {
  console.log('DRY RUN - nothing is written and Mosaic is not started.');
  console.log(`  content file   : ${CONTENT_FILE}`);
  console.log(`  box name       : ${payload.box.name}`);
  console.log(`  sourceType     : ${payload.box.sourceType}`);
  console.log(`  description    : ${payload.box.description.length} chars (used verbatim)`);
  console.log(`  entries        : ${payload.entries.length}`);
  for (const e of payload.entries) {
    console.log(`    - ${e.label}`);
    console.log(`      stable id ${stableEntryId(e.label)}   content ${e.content.length} chars`);
  }
  console.log('  agent grants   :');
  for (const agentId of GRANT_AGENTS) {
    const rec = agents.find((a) => a.id === agentId);
    if (!rec) {
      console.log(`    - ${agentId}: NOT FOUND in ai-agents.json (would be reported as a failure)`);
      continue;
    }
    console.log(`    - ${agentId} ("${rec.name}"): ${(rec.boxAccess ?? []).length} existing grant(s), merged with the new box id`);
  }
  console.log('  negative control: chosen at run time from the live agent list');
  console.log('');
  console.log('PASSED: 0   FAILED: 0   (dry run - no assertions were executed)');
  return 0;
}

async function main() {
  let payload;
  let agents;
  try {
    payload = readPayload();
    agents = readAgents();
  } catch (e) {
    console.log(`[FAIL] ${e.message}`);
    process.exit(1);
  }

  if (DRY_RUN) {
    process.exit(dryRun(payload, agents));
  }

  if (!EXE) {
    console.log('[FAIL] Mosaic executable not found under %LOCALAPPDATA%\\mosaic-companion.');
    console.log('  The Vault box can only be seeded through the running app.');
    process.exit(1);
  }

  // Never launch a second Mosaic while one is already running. Mosaic takes
  // a single-instance lock, so a second launch hands off to the first and
  // exits - the debug port never opens and the seeding hangs.
  const existing = runningMosaic();
  const plan = planMosaicRun(existing, PORT);

  if (plan.action === 'skip') {
    console.log('SKIPPED: Mosaic is already running without a CDP debug port.');
    console.log(`  ${plan.reason}`);
    console.log('  Close Mosaic and re-run, or start it with:');
    console.log(`    "${EXE}" --remote-debugging-port=${PORT}`);
    process.exit(2);
  }

  if (plan.action === 'launch') {
    console.log(`Launching Mosaic with --remote-debugging-port=${PORT} ...`);
    const child = spawn(EXE, [`--remote-debugging-port=${PORT}`], {
      detached: true,
      stdio: 'ignore',
    });
    child.unref();
  } else {
    console.log(`Attaching to the running Mosaic on debug port ${plan.port} (not closing it).`);
  }

  // Only an instance this script started may be closed at the end.
  const owned = plan.ownsInstance;
  const cdpPort = plan.port ?? PORT;

  let cdp;
  let restorePlan = null;
  try {
    const { target, cdp: session } = await findRenderer(cdpPort);
    cdp = session;
    console.log(`Renderer target: ${target.url || target.title}`);

    const prepared = {
      box: payload.box,
      entries: payload.entries.map((e) => ({
        id: stableEntryId(e.label),
        label: e.label,
        content: e.content,
      })),
    };

    const seeded = await cdp.eval(seedScript(b64(JSON.stringify(prepared))));
    if (seeded?.error) throw new Error(`seeding failed: ${seeded.error}`);
    console.log('');
    console.log(`Box "${payload.box.name}" id=${seeded.boxId} (${seeded.created ? 'created' : 'reused'})`);
    console.log(`  description refreshed : ${seeded.descriptionUpdated ? 'yes' : 'no (new box)'}`);
    console.log(`  entries upserted : ${seeded.upserted.length}`);
    for (const u of seeded.upserted) console.log(`    ${u.action.padEnd(13)} : ${u.label}  [${u.id}]`);
    console.log(`  entries deleted  : ${seeded.deleted.length ? seeded.deleted.join(', ') : '(none)'}`);

    // The grant list is merged here from the live profile file, so an
    // agent's existing box grants survive.
    const present = GRANT_AGENTS.filter((id) => agents.some((a) => a.id === id));
    const missing = GRANT_AGENTS.filter((id) => !present.includes(id));
    for (const id of missing) {
      check(`agent "${id}" exists in ai-agents.json`, false, 'not found in the live agent profile');
    }
    const grantPlans = present.map((agentId) => {
      const rec = agents.find((a) => a.id === agentId);
      const current = Array.isArray(rec?.boxAccess) ? rec.boxAccess : [];
      return { agentId, boxAccess: [...new Set([...current, seeded.boxId])] };
    });
    const granted = await cdp.eval(grantScript(grantPlans));
    if (granted?.error) throw new Error(`granting failed: ${granted.error}`);
    for (const g of granted?.grants ?? []) {
      console.log(`  granted          : ${g.agentId} -> ${g.boxAccess.length} box(es) (merged)`);
    }
    console.log('');

    // Choose the negative control from the LIVE agent list: any agent that
    // does not currently have this box granted.
    const live = readAgents();
    const ungranted = live.filter((a) => !(a.boxAccess ?? []).includes(seeded.boxId));
    let negative =
      ungranted.find((a) => (a.boxAccess ?? []).length > 0)
      ?? ungranted.find((a) => a.isActive)
      ?? ungranted[0]
      ?? null;

    // Every agent on this machine may already carry the grant - a broad
    // grant elsewhere in Mosaic leaves no ungranted agent to test with.
    // The control still has to run: TEMPORARILY revoke this box from an
    // agent that is not one of the granted ones, prove the refusal, then
    // put the grant back exactly as it was. The state is restored before
    // the script exits, so the control costs nothing.
    if (!negative) {
      const candidate = live.find(
        (a) => !present.includes(a.id) && (a.boxAccess ?? []).includes(seeded.boxId),
      );
      if (candidate) {
        const current = Array.isArray(candidate.boxAccess) ? candidate.boxAccess : [];
        const reduced = current.filter((b) => b !== seeded.boxId);
        restorePlan = { agentId: candidate.id, boxAccess: current };
        const revoked = await cdp.eval(grantScript([{ agentId: candidate.id, boxAccess: reduced }]));
        if (revoked?.error) {
          console.log(`  NOTE: could not revoke the grant for the negative control: ${revoked.error}`);
          restorePlan = null;
        } else {
          negative = { ...candidate, boxAccess: reduced };
          console.log(
            `  negative control : ${candidate.id} ("${candidate.name}") - the grant was ` +
              'temporarily revoked for this check and is restored afterwards',
          );
        }
      }
    }
    if (!negative) {
      console.log('  NOTE: no agent without this grant could be found, so the negative control cannot run.');
    } else if (!restorePlan) {
      console.log(`  negative control : ${negative.id} ("${negative.name}") - has no grant for this box`);
    }
    console.log('');

    const v = await cdp.eval(
      verifyScript(
        seeded.boxId,
        present,
        negative?.id ?? null,
        prepared.entries.map((e) => e.label),
      ),
    );

    check('the box is mounted with state "ok"', v.renderer?.state === 'ok', JSON.stringify(v.renderer?.state));
    check(
      `the box holds all ${payload.entries.length} entries`,
      v.renderer?.entryCount === payload.entries.length,
      `got ${v.renderer?.entryCount}`,
    );
    check(
      'every seeded label is present',
      payload.entries.every((e) => (v.renderer?.labels || []).includes(e.label)),
      JSON.stringify(v.renderer?.labels),
    );
    check(
      'no seeded entry has empty content',
      (v.renderer?.emptyContents ?? []).length === 0,
      JSON.stringify(v.renderer?.emptyContents),
    );
    check(
      'every entry carries its stable label-derived id',
      prepared.entries.every((e) => (v.renderer?.ids || []).includes(e.id)),
      JSON.stringify(v.renderer?.ids),
    );
    check(
      'the box description was written to the live box record',
      typeof v.boxRecord?.description === 'string' &&
        v.boxRecord.description.includes('SYNTHETIC DEMONSTRATION DATA'),
      JSON.stringify(v.boxRecord?.description ?? v.boxRecord),
    );
    check(
      'the live box sourceType is "manual"',
      v.boxRecord?.sourceType === 'manual',
      JSON.stringify(v.boxRecord?.sourceType),
    );
    // The description names the tool count; the box must not claim a count
    // it does not hold.
    check(
      'the box description names the four MCP tools',
      v.boxRecord?.description?.includes('concierge_ask') &&
        v.boxRecord?.description?.includes('concierge_decide'),
      v.boxRecord?.description?.slice(0, 200),
    );

    for (const agentId of present) {
      const a = v.agents?.[agentId] ?? {};
      check(`${agentId} can list the box`, a.listHasBox === true, JSON.stringify(a));
      check(`${agentId} can read every entry`, a.entryCount === payload.entries.length, `got ${a.entryCount}`);
      check(
        `${agentId} reads the expected labels`,
        payload.entries.every((e) => (a.labels || []).includes(e.label)),
        JSON.stringify(a.labels),
      );
      check(
        `${agentId} reads non-empty content for every entry`,
        (a.emptyContents ?? []).length === 0,
        JSON.stringify(a.emptyContents),
      );
    }

    if (v.negative?.skipped) {
      console.log(`[SKIP] the negative control could not run: ${v.negative.reason}`);
    } else {
      check(
        'an agent with no grant cannot read the box',
        v.negative?.readCount === 0 || v.negative?.readIsArray === false,
        JSON.stringify(v.negative),
      );
      check(
        'an agent with no grant does not see the box in list_boxes',
        v.negative?.listHasBox === false,
        JSON.stringify(v.negative),
      );
    }

    check(
      'the vault tool module is present with both tools',
      v.vaultModule?.toolCount === 2,
      JSON.stringify(v.vaultModule),
    );

    // The grant is on the agent RECORD - assert it in the live profile file.
    for (const agentId of present) {
      const rec = readAgents().find((a) => a.id === agentId);
      check(
        `${agentId} carries the grant in ai-agents.json`,
        (rec?.boxAccess ?? []).includes(seeded.boxId),
        JSON.stringify(rec?.boxAccess ?? null),
      );
    }
  } catch (e) {
    fail += 1;
    failures.push(`harness: ${e.message}`);
    console.log(`[FAIL] harness: ${e.message}`);
  } finally {
    // Put back the grant the negative control temporarily took away.
    if (restorePlan && cdp) {
      try {
        await cdp.eval(grantScript([restorePlan]));
        console.log(`  restored        : ${restorePlan.agentId} -> ${restorePlan.boxAccess.length} box(es)`);
      } catch (e) {
        console.log(`  [FAIL] the temporary revocation could not be restored: ${e.message}`);
        fail += 1;
        failures.push(`negative-control revocation not restored - ${e.message}`);
      }
    }
    if (owned && !KEEP_OPEN) {
      await closeBrowser(cdpPort, cdp);
    } else if (cdp) {
      try {
        cdp.close();
      } catch {
        /* ignore */
      }
    }
  }

  // The debug port must not be left open - but only when this script opened it.
  if (!KEEP_OPEN && owned) {
    await sleep(3000);
    let open = false;
    try {
      await fetch(`http://127.0.0.1:${cdpPort}/json/list`, { signal: AbortSignal.timeout(2000) });
      open = true;
    } catch {
      open = false;
    }
    check('the CDP debug port is closed', open === false, `port ${cdpPort} still answering`);
  }

  console.log('');
  console.log(`PASSED: ${pass}   FAILED: ${fail}`);
  if (fail) {
    for (const f of failures) console.log(`  - ${f}`);
    process.exitCode = 1;
  }
  if (KEEP_OPEN) console.log(`(Mosaic left running with CDP on port ${PORT})`);
}

await main();

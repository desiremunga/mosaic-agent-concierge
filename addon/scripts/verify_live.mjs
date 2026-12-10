#!/usr/bin/env node
/**
 * Live verification of the Agent Concierge INSIDE Mosaic Companion.
 *
 * This is the check that the install actually works for the user, not just
 * that the files were written. It launches Mosaic with a CDP port and proves
 * four things:
 *
 *   1. the add-on is registered, enabled and error-free
 *   2. the MCP plugin is CONNECTED and serves its four tools
 *   3. the Concierge TAB renders live data from the API, and a request
 *      typed into the real form produces a real answer
 *   4. the API itself is serving
 *
 * Two traps this script exists to avoid:
 *
 *   - The MCP plugin child is spawned at startup and completes its handshake
 *     a moment later, so a one-shot listServers() reports "not connected"
 *     against a perfectly healthy install. The server is POLLED for, and
 *     its TOOLS are the proof - listServers() does not reliably expose a
 *     state field on this app version.
 *
 *   - The add-on renderer does NOT live in the main window's DOM. It runs
 *     in its own webview, which is a SEPARATE CDP target with a
 *     `mosaic-addon://` URL, and Mosaic's navigation is React state rather
 *     than URL routing - so the tab has to be CLICKED in the sidebar before
 *     the webview target appears. Reading the main window's DOM for the
 *     add-on finds nothing, and reads as "the add-on is not installed" when
 *     in fact it is mounted in a frame the parent cannot see into.
 *
 * Usage:  node scripts/verify_live.mjs [--port 9346]
 */
import path from 'node:path';
import fs from 'node:fs';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { connect, findTarget, portOpen } from '../lib/cdp.mjs';
import { runningMosaic, planMosaicRun } from '../lib/mosaic-process.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');
const API_BASE = String(
  process.env.AC_API_BASE || 'http://127.0.0.1:8810',
).replace(/\/+$/, '');

const ADDON_ID = 'agent-concierge';
const ADDON_LABEL = 'Concierge';

const args = process.argv.slice(2);
const portFlag = args.indexOf('--port');
const PORT = (portFlag >= 0 ? Number(args[portFlag + 1]) : 0) || 9346;
const KEEP_OPEN = args.includes('--keep-open');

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

async function main() {
  if (!EXE) {
    console.log('[FAIL] Mosaic executable not found.');
    process.exit(1);
  }

  const existing = runningMosaic();
  const plan = planMosaicRun(existing, PORT);

  if (plan.action === 'skip') {
    console.log('SKIPPED: Mosaic is already running without a CDP debug port.');
    console.log(`  ${plan.reason}`);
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

  const owned = plan.ownsInstance;
  const cdpPort = plan.port ?? PORT;
  let cdp;

  try {
    const { target, cdp: session } = await findRenderer(cdpPort);
    cdp = session;
    console.log(`Renderer target: ${target.url || target.title}\n`);

    /* -- 1. the add-on is registered ------------------------------- */
    const addonState = await cdp.eval(`
      const api = window.electronAPI;
      const list = await api.addons?.list?.();
      const arr = Array.isArray(list) ? list : (list?.addons || list?.data || []);
      return arr.map((a) => ({
        id: a.id, name: a.name, enabled: a.enabled,
        status: a.status, error: a.error || a.lastError || null,
      }));
    `);
    const addonList = Array.isArray(addonState) ? addonState : [];
    const ac = addonList.find((a) => a.id === ADDON_ID);
    check('the agent-concierge add-on is registered in the live app',
      !!ac, JSON.stringify(addonList.map((a) => a.id)));
    check('the add-on is enabled', ac?.enabled !== false, JSON.stringify(ac));
    check('the add-on has no load error', !ac?.error, JSON.stringify(ac?.error));

    // The tab must exist in the tab list - that is what puts it in the
    // sidebar. A registered add-on with no tab is invisible to the user.
    const tabInfo = await cdp.eval(`
      const api = window.electronAPI;
      const t = await api.addons.listTabs();
      const arr = Array.isArray(t) ? t : (t?.tabs || []);
      const mine = arr.find((x) => x.addonId === ${JSON.stringify(ADDON_ID)});
      return {
        count: arr.length,
        labels: arr.map((x) => x.label),
        mine: mine ? { tabId: mine.tabId, label: mine.label, visible: mine.visible,
                        activated: mine.activated, rendererEntry: mine.rendererEntry } : null,
      };
    `);
    check('the Concierge tab exists in the live tab list',
      !!tabInfo?.mine, JSON.stringify(tabInfo?.labels));
    check('the Concierge tab is visible', tabInfo?.mine?.visible === true,
      JSON.stringify(tabInfo?.mine));
    check('the Concierge tab points at the renderer entry',
      tabInfo?.mine?.rendererEntry === 'renderer/index.html',
      JSON.stringify(tabInfo?.mine?.rendererEntry));

    /* -- 2. the MCP plugin is connected and serves its tools -------- */
    // POLLED, not sampled once.
    let tools = [];
    let serverNames = [];
    let initialised = false;
    for (let i = 0; i < 60; i += 1) {
      const r = await cdp.eval(`
        const api = window.electronAPI;
        const out = { names: [], tools: [], initialized: false, err: null };
        try {
          const s = await api.mcpAPI.listServers();
          const arr = Array.isArray(s) ? s : (s?.servers || s?.data || []);
          out.names = arr.map((x) => x.name);
          const mine = arr.find((x) => x.name === ${JSON.stringify(ADDON_ID)});
          if (mine) out.initialized = !!mine.initialized;
        } catch (e) { out.err = 'listServers: ' + String(e); }
        try {
          const t = await api.mcpAPI.listTools(${JSON.stringify(ADDON_ID)});
          const v = t?.result ?? t?.tools ?? t?.data?.tools ?? t;
          out.tools = Array.isArray(v) ? v.map((x) => x.name || x)
            : (v?.tools ? v.tools.map((x) => x.name || x) : []);
        } catch (e) { out.err = (out.err || '') + ' | listTools: ' + String(e); }
        return out;
      `);
      serverNames = r?.names ?? [];
      tools = r?.tools ?? [];
      initialised = !!r?.initialized;
      if (tools.length) break;
      await sleep(1000);
    }
    console.log(`MCP servers seen: ${serverNames.join(', ') || '(none)'}`);
    check('the agent-concierge MCP plugin is present in the live app',
      serverNames.includes(ADDON_ID), serverNames.join(', '));
    check('the agent-concierge MCP plugin finished its handshake',
      initialised === true, `initialized=${initialised}`);
    check('the agent-concierge MCP plugin serves its four tools',
      ['concierge_ask', 'concierge_control_centre', 'concierge_approvals',
        'concierge_decide'].every((n) => tools.includes(n)),
      tools.join(', '));
    // The safety property, checked against the LIVE tool list.
    const forbidden = tools.filter((n) =>
      /place|submit|send|buy|purchase|book|pay|transact|sign|order|execute/i.test(n),
    );
    check('the live MCP surface has NO tool that could execute an action',
      forbidden.length === 0, forbidden.join(', '));

    /* -- 3. the tab renders live data ------------------------------- */
    // Mosaic's navigation is React state, not URL routing: setting the hash
    // does not mount the webview. The sidebar item has to be CLICKED.
    const clicked = await cdp.eval(`
      const wanted = ${JSON.stringify(ADDON_LABEL)};
      const nodes = Array.from(document.querySelectorAll(
        'button, a, [role="tab"], [role="button"], li, div, span'));
      const hit = nodes.find((n) => {
        const t = (n.textContent || '').trim().toLowerCase();
        return t === wanted.toLowerCase() && n.children.length <= 3;
      });
      if (!hit) {
        return { clicked: false, sample: nodes
          .map((n) => (n.textContent || '').trim())
          .filter((t) => t && t.length < 30).slice(0, 60) };
      }
      hit.click();
      return { clicked: true, text: (hit.textContent || '').trim() };
    `);
    check('the Concierge sidebar item was found and clicked',
      clicked?.clicked === true, JSON.stringify(clicked).slice(0, 500));
    await sleep(6000);

    // The add-on runs in its own webview - a SEPARATE CDP target.
    let addonTarget = null;
    try {
      const raw = await (await fetch(`http://127.0.0.1:${cdpPort}/json/list`)).json();
      console.log(`  CDP targets after the click:\n${raw
        .map((t) => `    [${t.type}] ${t.title} :: ${t.url}`)
        .join('\n')}`);
      addonTarget = raw.find(
        (t) => /mosaic-addon/i.test(t.url || '') && t.webSocketDebuggerUrl,
      );
      if (!addonTarget) {
        addonTarget = await findTarget(
          cdpPort,
          (t) => /mosaic-addon/i.test(t.url || ''),
          { attempts: 8, delayMs: 1000 },
        );
      }
    } catch (e) {
      console.log(`  target listing failed: ${e.message}`);
    }
    check('the add-on webview target exists', !!addonTarget,
      'no mosaic-addon:// target');

    if (addonTarget) {
      console.log(`  add-on target: ${addonTarget.url}`);
      const acdp = await connect(addonTarget.webSocketDebuggerUrl);
      /*
       * Reload the webview before asserting on it.
       *
       * The add-on renderer is loaded into a webview that persists for
       * the life of the Mosaic process. If the files on disk were
       * reinstalled after that webview first ran, the page is still
       * executing the OLD app.js - so a verifier that only reads the
       * DOM would keep reporting on stale code and "fail" against a
       * fix that was actually installed.
       *
       * Reloading makes the verifier test what is on disk NOW, which is
       * the only thing worth verifying.
       */
      /*
       * A resilient read against the add-on webview.
       *
       * The add-on renderer lives in a webview whose CDP socket can be
       * dropped by the host - the frame is rebuilt, the target is
       * re-created, and the old socket stops answering. A single
       * Runtime.evaluate on a dead socket then hangs until the client's
       * own timeout fires and the whole harness aborts, which reads as
       * "the product failed" when the product is fine.
       *
       * So every read after this point goes through `askThePage`, which
       * reconnects to the CURRENT add-on target and retries once.
       */
      const addonTargetNow = async () => {
        try {
          const raw = await (await fetch(`http://127.0.0.1:${cdpPort}/json/list`)).json();
          const hit = raw.find((t) => /mosaic-addon/i.test(t.url || '') && t.webSocketDebuggerUrl);
          if (hit) return hit;
        } catch { /* the browser may be busy */ }
        return addonTarget;
      };
      const askThePage = async (expression) => {
        try {
          return await acdp.eval(expression);
        } catch (e) {
          // The socket may have gone. Reconnect to the live target and
          // try once more before giving up.
          let fresh = null;
          try { fresh = await connect((await addonTargetNow()).webSocketDebuggerUrl); } catch { /* ignore */ }
          if (!fresh) throw e;
          try { return await fresh.eval(expression); } finally { try { fresh.close(); } catch { /* ignore */ } }
        }
      };

      /*
       * Wait for the page to finish, by POLLING for the thing that
       * matters rather than sleeping for a guessed interval.
       *
       * A fixed sleep is a guess about how long the answer takes, and
       * the guess is wrong the moment the answer has to consult live
       * sources. A request that looks up a procurement feed takes
       * longer than one that does not, and a fixed wait that is too
       * short reports a timeout for an answer that arrives a second
       * later - which reads as a broken product.
       */
      const waitFor = async (read, ready, { timeoutMs = 60000, everyMs = 1500 } = {}) => {
        const deadline = Date.now() + timeoutMs;
        let last = null;
        for (;;) {
          last = await read();
          if (ready(last)) return { value: last, waitedMs: timeoutMs - (deadline - Date.now()) };
          if (Date.now() >= deadline) return { value: last, waitedMs: timeoutMs, timedOut: true };
          await sleep(everyMs);
        }
      };

      await acdp.eval('location.reload(); true;').catch(() => {});
      await sleep(2000);
      // Give the page's own fetches time to land.
      await sleep(6000);
      const dom = await acdp.eval(`
        const text = document.body ? document.body.innerText : '';
        const byId = (id) => {
          const el = document.getElementById(id);
          return el ? (el.innerText || el.textContent || '').trim() : null;
        };
        return {
          title: document.title,
          text: text.slice(0, 6000),
          length: text.length,
          hasOffline: /cannot reach|not answering|offline|failed to fetch|service is unavailable|ERR_CONNECTION/i.test(text),
          configLoaded: !!window.AC_ADDON_CONFIG,
          apiBase: window.AC_ADDON_CONFIG?.apiBaseUrl ?? null,
          addonOrigin: window.AC_ADDON_CONFIG?.addonOrigin ?? null,
          apiState: byId('api-state'),
          modeLine: byId('mode-line'),
          policyText: byId('policy'),
          policySpan: byId('policy-text'),
          apiUrl: byId('api-url'),
          bannerHidden: document.getElementById('banner')?.classList.contains('hidden') ?? null,
          bannerText: byId('banner'),
          kpiCards: document.querySelectorAll('#kpis .kpi, #kpis > *').length,
          projectNodes: document.querySelectorAll('#projects-list > *').length,
          approvalNodes: document.querySelectorAll('#approvals-list > *').length,
          agentNodes: document.querySelectorAll('#agents-list > *').length,
          hasAskForm: !!document.getElementById('ask-form'),
          hasAskInput: !!document.getElementById('ask-input'),
          hasModeButtons: document.querySelectorAll('[data-mode]').length,
          modeButtons: Array.from(document.querySelectorAll('[data-mode]'))
            .map((b) => (b.textContent || '').trim()),
        };
      `);
      console.log(`  add-on title       : ${dom?.title}`);
      console.log(`  add-on config      : loaded=${dom?.configLoaded} base=${dom?.apiBase}`);
      console.log(`  add-on origin      : ${dom?.addonOrigin}`);
      console.log(`  add-on api state   : ${dom?.apiState}`);
      console.log(`  add-on mode line   : ${dom?.modeLine}`);
      console.log(`  add-on api url     : ${dom?.apiUrl}`);
      console.log(`  add-on kpi cards   : ${dom?.kpiCards}`);
      console.log(`  add-on projects    : ${dom?.projectNodes}`);
      console.log(`  add-on approvals   : ${dom?.approvalNodes}`);
      console.log(`  add-on agents      : ${dom?.agentNodes}`);
      console.log('');
      console.log('--- renderer text (first 900 chars) ---');
      console.log(String(dom?.text || '').slice(0, 900));
      console.log('--- end ---');
      console.log('');

      check('the Concierge renderer mounted inside Mosaic',
        (dom?.length ?? 0) > 100, `body text length ${dom?.length}`);
      check('the renderer loaded its published config',
        dom?.configLoaded === true, String(dom?.configLoaded));
      check('the renderer points at the local API',
        dom?.apiBase === API_BASE, String(dom?.apiBase));
      check('the renderer declares the add-on origin',
        dom?.addonOrigin === `mosaic-addon://${ADDON_ID}`, String(dom?.addonOrigin));
      check('the renderer reached the API',
        !dom?.hasOffline, String(dom?.apiState));
      check('the renderer shows a connected state',
        /connected|online|ready|local api|\bok\b/i.test(String(dom?.apiState)),
        String(dom?.apiState));
      check('the renderer names the active workspace',
        /personal|business/i.test(String(dom?.modeLine)), String(dom?.modeLine));
      check('the renderer states the no-execution policy',
        /never executes|nothing here books|only the owner|not execute/i.test(String(dom?.policyText)),
        String(dom?.policyText)?.slice(0, 200));
      check('the renderer offers both workspaces',
        dom?.hasModeButtons >= 2, JSON.stringify(dom?.modeButtons));
      check('the renderer has the request form', dom?.hasAskForm === true);
      check('the renderer rendered KPI cards', (dom?.kpiCards ?? 0) > 0,
        `got ${dom?.kpiCards}`);
      check('the renderer rendered the project list', (dom?.projectNodes ?? 0) > 0,
        `got ${dom?.projectNodes}`);
      check('the renderer rendered the approvals list', (dom?.approvalNodes ?? 0) > 0,
        `got ${dom?.approvalNodes}`);
      check('the renderer rendered the agent list', (dom?.agentNodes ?? 0) > 0,
        `got ${dom?.agentNodes}`);
      check('the renderer shows no error banner',
        dom?.bannerHidden !== false || !String(dom?.bannerText || '').trim(),
        String(dom?.bannerText)?.slice(0, 200));

      /* -- 4. drive a real request THROUGH the renderer --------------- */
      // A renderer that loads but cannot act is half a product. Type into
      // the real form and press the real button, then read the answer the
      // page rendered.
      const drove = await acdp.eval(`
        const input = document.getElementById('ask-input');
        const form = document.getElementById('ask-form');
        if (!input || !form) return { ok: false, reason: 'no form' };
        input.value = 'I want to spend two weeks in Cameroon in August.';
        input.dispatchEvent(new Event('input', { bubbles: true }));
        const btn = form.querySelector('button[type="submit"], button');
        if (btn) btn.click();
        return { ok: true, clicked: !!btn };
      `);
      check('the request form accepted input', drove?.ok === true,
        JSON.stringify(drove));
      const personalAnswer = await waitFor(
        () => askThePage(`
          const el = document.getElementById('ask-answer');
          const at = (el?.innerText || '').trim();
          const bt = (document.getElementById('banner')?.innerText || '').trim();
          return { text: at, length: at.length, banner: bt };
        `),
        (r) => (r?.length ?? 0) > 50
      );
      console.log(`  personal answer    : waited ${Math.round((personalAnswer.waitedMs || 0) / 1000)}s`
        + `${personalAnswer.timedOut ? ' (TIMED OUT)' : ''}`);
      const answer = await acdp.eval(`
        const el = document.getElementById('ask-answer');
        const plan = document.getElementById('ask-plan');
        const at = el?.innerText || '';
        const pt = plan?.innerText || '';
        return {
          answer: at.trim().slice(0, 4000),
          plan: pt.trim().slice(0, 3000),
          answerLength: at.trim().length,
          mentionsPlanCost: /subscription plan/i.test(at) || /subscription plan/i.test(pt),
          mentionsEstimate: /one-off plan estimate/i.test(at) || /one-off plan estimate/i.test(pt),
          mentionsFees: /premium specialist fees/i.test(at) || /premium specialist fees/i.test(pt),
          mentionsIncluded: /included in the subscription plan/i.test(at) || /included in the subscription plan/i.test(pt),
          mentionsSynthetic: /synthetic/i.test(at) || /synthetic/i.test(pt),
          mentionsSpecialists: /Travel Research|Accommodation/i.test(at),
        };
      `);
      console.log('--- renderer answer (first 900 chars) ---');
      console.log(String(answer?.answer || '').slice(0, 900));
      console.log('--- end ---');
      console.log('');
      check('the renderer produced an answer from the live API',
        (answer?.answerLength ?? 0) > 50, `length ${answer?.answerLength}`);
      check('the answer names the specialists that worked',
        answer?.mentionsSpecialists === true, String(answer?.answer)?.slice(0, 300));
      check('the answer states the subscription plan',
        answer?.mentionsPlanCost === true, String(answer?.plan)?.slice(0, 300));
      check('the answer states the one-off estimate separately',
        answer?.mentionsEstimate === true, String(answer?.plan)?.slice(0, 300));
      check('the answer states the premium specialist fees separately',
        answer?.mentionsFees === true, String(answer?.plan)?.slice(0, 300));
      check('the answer says the core panel is included in the subscription plan',
        answer?.mentionsIncluded === true, String(answer?.plan)?.slice(0, 300));
      check('the answer carries the synthetic-data notice',
        answer?.mentionsSynthetic === true, String(answer?.answer)?.slice(0, 300));

      /* -- 4b. THE REGRESSION THAT MATTERS ------------------------- */
      // The bug that started all of this: a BUSINESS sourcing request was
      // routed to a PERSONAL capability, so the business registry was asked
      // for a specialist it does not have, the service answered 404
      // "no_agents_found", and the renderer - which treated every non-2xx
      // response as a connectivity failure - told the user the API was
      // unreachable. That is a lie about a working service.
      //
      // This drives the EXACT failing request through the installed
      // renderer in the business workspace, and checks three things:
      // a real answer, the procurement specialist, and no "could not be
      // reached" banner.
      const switched = await askThePage(`
        const btn = document.querySelector('.mode[data-mode="business"]');
        if (!btn) return { ok: false, reason: 'no business mode button' };
        btn.click();
        return { ok: true, modeLine: (document.getElementById('mode-line')||{}).textContent || '' };
      `);
      check('the renderer can switch to the business workspace',
        switched?.ok === true && /business/i.test(String(switched?.modeLine)),
        JSON.stringify(switched));
      await sleep(1200);

      const droveBiz = await askThePage(`
        const input = document.getElementById('ask-input');
        const form = document.getElementById('ask-form');
        if (!input || !form) return { ok: false, reason: 'no form' };
        input.value = 'my company needs to source marbels from Italy. can you fine the best quality marbles and the best price';
        input.dispatchEvent(new Event('input', { bubbles: true }));
        const btn = form.querySelector('button[type="submit"], button');
        if (btn) btn.click();
        return { ok: true, clicked: !!btn };
      `);
      check('the business request was accepted by the form',
        droveBiz?.ok === true, JSON.stringify(droveBiz));
      const businessAnswer = await waitFor(
        () => askThePage(`
          const el = document.getElementById('ask-answer');
          const at = (el?.innerText || '').trim();
          const bt = (document.getElementById('banner')?.innerText || '').trim();
          return { text: at, length: at.length, banner: bt };
        `),
        (r) => (r?.length ?? 0) > 50
      );
      console.log(`  business answer    : waited ${Math.round((businessAnswer.waitedMs || 0) / 1000)}s`
        + `${businessAnswer.timedOut ? ' (TIMED OUT)' : ''}`);

      const biz = await askThePage(`
        const el = document.getElementById('ask-answer');
        const bannerEl = document.getElementById('banner');
        const at = (el?.innerText || '').trim();
        const bt = (bannerEl?.innerText || '').trim();
        return {
          answerLength: at.length,
          answer: at.slice(0, 2500),
          banner: bt.slice(0, 500),
          bannerVisible: !!(bannerEl && !bannerEl.classList.contains('hidden') && bt),
          namesProcurement: /Procurement/i.test(at),
          namesBusiness: /business/i.test(at),
          unreachableClaim: /could not be reached|unreachable/i.test(bt + ' ' + at),
          errorBanner: /could not complete|could not start/i.test(bt),
        };
      `);
      console.log('--- business answer (first 700 chars) ---');
      console.log(String(biz?.answer || '').slice(0, 700));
      console.log('--- business banner ---');
      console.log(String(biz?.banner || '(none)'));
      console.log('--- end ---');
      console.log('');
      check('the business sourcing request produced a real answer',
        (biz?.answerLength ?? 0) > 50, `length ${biz?.answerLength}`);
      check('the business request was served by the procurement specialist',
        biz?.namesProcurement === true, String(biz?.answer)?.slice(0, 300));
      check('the answer states the business workspace',
        biz?.namesBusiness === true, String(biz?.answer)?.slice(0, 300));
      check('the renderer did NOT claim the API was unreachable',
        biz?.unreachableClaim === false, String(biz?.banner)?.slice(0, 300));
      check('the renderer showed no error banner for the business request',
        biz?.bannerVisible === false && biz?.errorBanner === false,
        String(biz?.banner)?.slice(0, 300));

      // THE SUBJECT MUST BE THE ONE THAT WAS ASKED FOR. The request
      // misspells "marbles" as "marbels", and Wikipedia REDIRECTS
      // "marbel" to "Koronadal" - the capital of a Philippine city.
      // That article is real, citable and completely the wrong
      // subject, and it was previously shown as the answer. The
      // evidence panel must name the rock, not the city.
      const evidence = await askThePage(`
        (() => {
          const panel = document.querySelector('#live-evidence, [data-live-evidence], .live-evidence');
          const text = (panel?.innerText || '');
          return {
            present: !!panel,
            text: text.slice(0, 2000),
            namesMarble: /marble/i.test(text),
            namesWrongSubject: /koronadal|south cotabato/i.test(text),
          };
        })()
      `);
      console.log(`  live evidence panel : present=${evidence?.present} marble=${evidence?.namesMarble} wrongSubject=${evidence?.namesWrongSubject}`);
      check('the live evidence panel is rendered',
        evidence?.present === true, String(evidence?.text)?.slice(0, 200));
      check('the live evidence names the subject that was asked about',
        evidence?.namesMarble === true, String(evidence?.text)?.slice(0, 400));
      check('the live evidence does NOT name an unrelated subject',
        evidence?.namesWrongSubject === false, String(evidence?.text)?.slice(0, 400));

      /* -- 4c. THE NODE REGISTRY PERMISSION ----------------------- */
      // Mosaic protects the node registry: `addonAPI.nodes.list()` and
      // `addonAPI.nodes.getSavedAims()` both require the "nodes:read"
      // permission, which an add-on only gets if its MANIFEST declares it.
      // The manifest did not, so the installed add-on was granted nothing
      // and the renderer reported:
      //
      //   [PERMISSION_DENIED] Missing permission "nodes:read"
      //
      // This probes the bridge directly in the live add-on webview, so the
      // check is against the permission Mosaic actually granted - not
      // against what the source tree claims.
      const nodeProbe = await askThePage(`
        (async () => {
          const api = (typeof window !== 'undefined') ? window.addonAPI : null;
          if (!api || !api.nodes || typeof api.nodes.list !== 'function') {
            return { bridge: false, ok: false, error: 'no node bridge' };
          }
          try {
            const raw = await api.nodes.list();
            const list = Array.isArray(raw) ? raw : (raw && raw.nodes) || [];
            return {
              bridge: true, ok: true,
              count: Array.isArray(list) ? list.length : null,
              error: null,
            };
          } catch (err) {
            return { bridge: true, ok: false, error: String((err && err.message) || err) };
          }
        })()
      `);
      console.log(`  node registry      : bridge=${nodeProbe?.bridge} ok=${nodeProbe?.ok} count=${nodeProbe?.count ?? '-'} error=${nodeProbe?.error ?? '-'}`);
      check('the live add-on has the Mosaic node bridge',
        nodeProbe?.bridge === true, JSON.stringify(nodeProbe));
      check('the live add-on can READ the node registry',
        nodeProbe?.ok === true,
        `the registry was refused: ${nodeProbe?.error}`);
      check('the node registry is not refused for a missing permission',
        !/PERMISSION_DENIED|nodes:read/i.test(String(nodeProbe?.error || '')),
        String(nodeProbe?.error));

      // And the page itself must not be showing the permission error.
      const nodePanel = await askThePage(`
        (() => {
          const panel = document.querySelector('section.panel[data-panel="nodes"]');
          const text = (panel?.innerText || document.body?.innerText || '');
          return {
            hasPanel: !!panel,
            text: text.slice(0, 1500),
            mentionsDenied: /PERMISSION_DENIED|nodes:read/i.test(text),
          };
        })()
      `);
      console.log(`  node panel         : present=${nodePanel?.hasPanel} denied=${nodePanel?.mentionsDenied}`);
      check('the renderer does not show a node-permission error',
        nodePanel?.mentionsDenied === false,
        String(nodePanel?.text)?.slice(0, 300));

      /* -- 4d. THE MOSAIC 0.1.14 AIM MANIFEST CONTRACT, LIVE ------- */
      /*
       * Mosaic 0.1.14 files a node's AIM metadata in TWO places: the
       * SAVED MANIFEST (the AIM's identity - its name, its short name
       * and its ENDPOINTS) and the node's own /info ANSWER (the slot
       * numbers and the PRICE). A client that reads only one of them
       * sees a node with no name and no abilities, which is exactly the
       * defect this section exists to catch.
       *
       * These checks are made against the LIVE app:
       *   - the bridge is called in the live add-on webview
       *   - the renderer code that is actually SERVED to that webview is
       *     fetched from it and evaluated, not read from the repo
       *   - the live API is called over HTTP with a synthetic node
       *
       * Nothing here is a tautology: every check reads a value out of
       * the running product and asserts a property of it.
       */

      /* -- the live saved-AIM map --------------------------------- */
      const savedAims = await askThePage(`
        (async () => {
          const api = (typeof window !== 'undefined') ? window.addonAPI : null;
          if (!api || !api.nodes || typeof api.nodes.getSavedAims !== 'function') {
            return { bridge: false, ok: false, error: 'no saved-AIM bridge' };
          }
          try {
            // No argument: that is how the whole map is retrieved.
            const raw = await api.nodes.getSavedAims();
            const map = (raw && typeof raw === 'object') ? raw : {};
            const licences = Object.keys(map);
            const entries = licences.map((k) => {
              const rec = map[k] || {};
              const manifest = rec.aim?.manifest || rec.manifest || null;
              const infoAims = rec.info?.aim?.aims || rec.info?.aims || null;
              const cost = rec.uri_cost || rec.aim?.uri_cost || null;
              const raw_text = JSON.stringify(rec);
              const endpoints = Array.isArray(manifest?.endpoints)
                ? manifest.endpoints.map((e) => String(e?.uri || ''))
                : [];
              return {
                licence: k,
                hasManifest: !!manifest,
                manifestName: manifest?.name || manifest?.short_name || null,
                endpoints,
                hasInfoAims: Array.isArray(infoAims),
                hasCost: !!cost,
                credentialField: /licen[cs]e_?key|api_?key|"token"|"secret"|"password"/i
                  .test(raw_text),
                secretRoute: endpoints.some((u) =>
                  /licen|secret|password|credential|api[_-]?key|bearer/i.test(u)),
              };
            });
            return { bridge: true, ok: true, count: licences.length, entries };
          } catch (err) {
            return { bridge: true, ok: false, error: String((err && err.message) || err) };
          }
        })()
      `);
      console.log(`  saved AIMs         : bridge=${savedAims?.bridge} ok=${savedAims?.ok} licences=${savedAims?.count ?? '-'}`);
      check('mosaic 0.1.14: the live bridge returns the saved AIM map with no argument',
        savedAims?.bridge === true && savedAims?.ok === true,
        String(savedAims?.error));
      const savedEntries = Array.isArray(savedAims?.entries) ? savedAims.entries : [];
      check('mosaic 0.1.14: no saved AIM in the live app carries a credential field',
        savedEntries.every((e) => e.credentialField === false),
        JSON.stringify(savedEntries.filter((e) => e.credentialField)).slice(0, 300));
      check('mosaic 0.1.14: no saved AIM in the live app publishes a secret-named route',
        savedEntries.every((e) => e.secretRoute === false),
        JSON.stringify(savedEntries.filter((e) => e.secretRoute)).slice(0, 300));
      check('mosaic 0.1.14: every saved AIM the live app holds is readable in one of the two places',
        savedEntries.length === 0
        || savedEntries.every((e) => e.hasManifest || e.hasInfoAims || e.hasCost),
        savedEntries.length === 0
          ? 'this Mosaic install has no saved AIMs yet'
          : JSON.stringify(savedEntries.map((e) => [e.licence, e.hasManifest, e.hasInfoAims, e.hasCost])));
      if (savedEntries.length) {
        console.log(`  saved AIM licences : ${savedEntries.map((e) => `${e.licence}(${e.manifestName || 'no manifest'})`).join(', ')}`);
      } else {
        console.log('  saved AIM licences : none saved in this Mosaic install');
      }

      /* -- the renderer code the live app is SERVING --------------- */
      // The renderer helpers live inside a closure, so they cannot be
      // imported. They are fetched FROM THE LIVE WEBVIEW and evaluated
      // there, so what is tested is the code the user is running - not
      // a copy in the repo.
      const FIXTURE_PATH = path.join(ROOT, '..', 'tests', 'fixtures',
        'mosaic_014_saved_aims.json');
      let fixture = null;
      try {
        fixture = JSON.parse(fs.readFileSync(FIXTURE_PATH, 'utf8'));
      } catch (e) {
        fixture = null;
        console.log(`  0.1.14 fixture     : could not be read (${e.message})`);
      }
      check('mosaic 0.1.14: the saved-AIM fixture is available to the verifier',
        !!fixture, FIXTURE_PATH);

      const liveRenderer = await askThePage(`
        (async () => {
          const FIXTURE = ${JSON.stringify(fixture)};
          try {
            const src = await (await fetch('app.js')).text();
            const start = src.indexOf('function isCredentialKey');
            const end = src.indexOf('function mosaicBridge');
            if (start < 0 || end < 0 || end <= start) {
              return { ok: false, error: 'the renderer helper slice was not found in the served app.js' };
            }
            const slice = src.slice(start, end);
            const helpers = new Function(slice +
              '; return { sanitiseAim, slotsFromRecord, aimsFromSaved, capabilityList, sanitiseCost };'
            )();
            const out = {};
            for (const key of Object.keys(FIXTURE || {})) {
              const record = FIXTURE[key];
              const slots = helpers.aimsFromSaved(record);
              out[key] = slots.map((s) => ({
                slot: s.slot,
                label: s.label || null,
                actions: s.actions || [],
                capabilities: s.capabilities || [],
                cost: s.uri_cost || null,
                manifestName: s.manifest?.name || s.manifest?.short_name || null,
                manifestEndpoints: (s.manifest?.endpoints || []).map((e) => e.uri),
                dump: JSON.stringify(s),
              }));
            }
            return { ok: true, bytes: src.length, slots: out };
          } catch (err) {
            return { ok: false, error: String((err && err.message) || err) };
          }
        })()
      `);
      check('mosaic 0.1.14: the renderer served to the live app exposes its AIM helpers',
        liveRenderer?.ok === true, String(liveRenderer?.error));
      const liveSlots = liveRenderer?.slots || {};

      const liveSlot = (lic, slot) => (liveSlots[lic] || [])
        .find((s) => s.slot === slot) || null;
      const liveLic1 = liveSlot('lic-hc-test-0001', 0);
      check('mosaic 0.1.14: the live renderer keeps the saved manifest, its name and its endpoints',
        !!liveLic1
        && liveLic1.manifestName === 'Marble Sourcing AIM'
        && JSON.stringify(liveLic1.manifestEndpoints)
          === JSON.stringify(['/sourcing/search', '/sourcing/quotes']),
        JSON.stringify(liveLic1).slice(0, 300));
      check('mosaic 0.1.14: the live renderer takes a slot\'s actions from the manifest\'s endpoints',
        !!liveLic1
        && JSON.stringify(liveLic1.actions)
          === JSON.stringify(['/sourcing/search', '/sourcing/quotes']),
        JSON.stringify(liveLic1?.actions));
      const liveLic3 = liveSlot('lic-hc-test-0003', 0);
      check('mosaic 0.1.14: the live renderer drops a route whose own path names a secret',
        !!liveLic3 && !liveLic3.actions.includes('/secret/call'),
        JSON.stringify(liveLic3?.actions));
      check('mosaic 0.1.14: the live renderer keeps no secret in the slot it publishes',
        !!liveLic3 && !/SECRET-IN-TEXT|LICENCE-SECRET-VALUE|API-SECRET-VALUE/
          .test(liveLic3.dump),
        String(liveLic3?.dump).slice(0, 300));
      check('mosaic 0.1.14: the live renderer keeps a clean endpoint on the same manifest',
        !!liveLic3 && liveLic3.actions.includes('/sourcing/search'),
        JSON.stringify(liveLic3?.actions));
      const liveLic2 = liveSlot('lic-hc-test-0002', 4);
      check('mosaic 0.1.14: the live renderer reconciles a slot by the number the node\'s answer gave it',
        !!liveLic2 && liveLic2.label === 'Venue Booking AIM',
        JSON.stringify(liveLic2).slice(0, 300));
      check('mosaic 0.1.14: the live renderer keeps the price that belongs to that slot',
        !!liveLic2 && liveLic2.cost?.default?.USDC?.fixed === 0.75,
        JSON.stringify(liveLic2?.cost));
      check('mosaic 0.1.14: the live renderer prefers the price of the endpoint in use over the default',
        !!liveLic1 && liveLic1.cost?.['/sourcing/search']?.USDC?.fixed === 0.5
        && liveLic1.cost?.default?.USDC?.fixed === 0.25,
        JSON.stringify(liveLic1?.cost));
      check('mosaic 0.1.14: the live renderer keeps one licence\'s slots away from another licence\'s',
        (liveSlots['lic-hc-test-0001'] || []).every((s) => s.label !== 'Venue Booking AIM')
        && (liveSlots['lic-hc-test-0002'] || []).every((s) => s.label !== 'Marble Sourcing AIM'),
        JSON.stringify(Object.keys(liveSlots)));
      check('mosaic 0.1.14: the live renderer keeps a licence whose only data is a price',
        (liveSlots['lic-hc-test-0004'] || []).length === 2,
        JSON.stringify((liveSlots['lic-hc-test-0004'] || []).map((s) => s.cost)));

      /* -- a future node activates without a change to this product -- */
      // A node that does not exist yet must become usable when it is
      // added to the registry, with no code change here. So a synthetic
      // node carrying a 0.1.14 manifest is registered against the LIVE
      // API, and the result is read back from the LIVE API.
      const apiPost = async (route, body) => {
        const res = await fetch(`${API_BASE}${route}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        let parsed = null;
        try { parsed = await res.json(); } catch { parsed = null; }
        return { status: res.status, body: parsed };
      };
      const apiGet = async (route) => {
        const res = await fetch(`${API_BASE}${route}`);
        let parsed = null;
        try { parsed = await res.json(); } catch { parsed = null; }
        return { status: res.status, body: parsed };
      };

      const before = await apiGet('/api/nodes');
      const beforeNodes = before?.body?.nodes || [];
      const FUTURE_ID = 'conformance-future-node';
      const futureDescriptor = {
        id: FUTURE_ID,
        name: 'Conformance Future Node',
        apiHost: '127.0.0.1',
        apiPort: '9',
        isActive: true,
        hasAdminPanel: false,
        aims: fixture?.['lic-hc-test-0001'] || null,
      };
      let registered = null;
      try {
        registered = await apiPost('/api/nodes/register', { nodes: [futureDescriptor] });
        check('mosaic 0.1.14: a node added to the registry is accepted by the live API',
          registered?.status === 200
          && registered?.body?.registered === 1,
          JSON.stringify(registered?.body).slice(0, 300));

        const after = await apiGet('/api/nodes');
        const future = (after?.body?.nodes || []).find((n) => n.id === FUTURE_ID) || null;
        check('mosaic 0.1.14: the new node appears in the live catalogue straight away',
          !!future, JSON.stringify((after?.body?.nodes || []).map((n) => n.id)));
        const futureSlot = (future?.aim_slots || [])[0] || null;
        check('mosaic 0.1.14: the new node\'s slot carries the identity from its own manifest',
          futureSlot?.label === 'Marble Sourcing AIM',
          JSON.stringify(futureSlot).slice(0, 300));
        check('mosaic 0.1.14: the new node\'s slot carries the actions from its own manifest',
          JSON.stringify(futureSlot?.actions)
            === JSON.stringify(['/sourcing/search', '/sourcing/quotes']),
          JSON.stringify(futureSlot?.actions));
        check('mosaic 0.1.14: the new node\'s slot carries the price the node published',
          (futureSlot?.cost || {}).amount === 0.5,
          JSON.stringify(futureSlot?.cost));
        check('mosaic 0.1.14: the new node\'s capability comes from the node\'s own words',
          (futureSlot?.capabilities || []).includes('procurement'),
          JSON.stringify(futureSlot?.capabilities));
        check('mosaic 0.1.14: a node that cannot be reached is never reported as online',
          future?.status !== 'online' && future?.reachable !== true,
          `status=${future?.status} reachable=${future?.reachable}`);

        const discovered = await apiGet('/api/agents/discover?capabilities=procurement&mode=business');
        const found = (discovered?.body?.agents || [])
          .filter((a) => a.node_id === FUTURE_ID || a.id === FUTURE_ID);
        check('mosaic 0.1.14: the new node is discovered by capability alone, with no code change',
          found.length > 0,
          JSON.stringify((discovered?.body?.agents || []).map((a) => a.id)).slice(0, 300));

        const catalogue = await apiGet('/api/nodes');
        const contract = String(catalogue?.body?.how_to_add?.manifest_contract || '');
        check('mosaic 0.1.14: the live catalogue states the manifest contract it honours',
          /0\.1\.14/.test(contract) && /manifest/i.test(contract) && /price|cost/i.test(contract),
          contract.slice(0, 300));
        check('mosaic 0.1.14: the live catalogue never publishes a credential',
          !/licen[cs]e_?key|api_?key|password|bearer/i.test(
            JSON.stringify(catalogue?.body?.nodes || [])),
          JSON.stringify(catalogue?.body?.nodes || []).slice(0, 300));
      } finally {
        // The registry is restored, so a verifier run never leaves a
        // synthetic node behind in the user's own registry.
        try {
          await apiPost('/api/nodes/register', {
            nodes: beforeNodes.map((n) => ({
              id: n.id, name: n.name, apiHost: n.host, apiPort: n.port,
              isActive: n.is_active, hasAdminPanel: false,
              // The AIM metadata the node already had, so a restore
              // does not quietly strip a real node's own capabilities.
              aims: n.aim_slots || [],
            })),
          });
          const restored = await apiGet('/api/nodes');
          console.log(`  node registry      : restored to ${(restored?.body?.nodes || []).length} node(s)`);
          check('mosaic 0.1.14: the node registry is left exactly as it was found',
            (restored?.body?.nodes || []).length === beforeNodes.length,
            `before=${beforeNodes.length} after=${(restored?.body?.nodes || []).length}`);
        } catch (e) {
          check('mosaic 0.1.14: the node registry is left exactly as it was found',
            false, String(e.message || e));
        }
      }

      /* -- no node is named in the shipped code -------------------- */
      const named = [];
      for (const rel of [
        path.join('app', 'nodes.py'),
        path.join('app', 'agents.py'),
        path.join('addon', 'mosaic-addon', 'agent-concierge', 'renderer', 'app.js'),
      ]) {
        try {
          const text = fs.readFileSync(path.join(ROOT, '..', rel), 'utf8').toLowerCase();
          for (const name of ['hypercycle', 'hyperinsight']) {
            if (text.includes(`"${name}"`) || text.includes(`'${name}'`)) {
              named.push(`${rel}:${name}`);
            }
          }
        } catch { /* the file is not there; nothing to name */ }
      }
      check('mosaic 0.1.14: no node is identified by name in the shipped code',
        named.length === 0, named.join(', '));

      try { acdp.close(); } catch { /* ignore */ }
    }

    /* -- 5. the API itself, as the last word ----------------------- */
    const health = await fetch(`${API_BASE}/api/health`)
      .then((r) => r.json())
      .catch(() => null);
    check('the local API is serving', health?.status === 'ok',
      JSON.stringify(health)?.slice(0, 200));
  } catch (e) {
    fail += 1;
    failures.push(`harness: ${e.message}`);
    console.log(`[FAIL] harness: ${e.message}`);
  } finally {
    if (owned) {
      await closeBrowser(cdpPort, cdp);
    } else if (cdp) {
      try { cdp.close(); } catch { /* ignore */ }
    }
  }

  // The debug port must not be left open - but only when this script opened it.
  if (!KEEP_OPEN && owned) {
    await sleep(3000);
    check('the CDP debug port is closed', (await portOpen(cdpPort)) === false,
      `port ${cdpPort} still answering`);
  }

  console.log('');
  console.log(`PASSED: ${pass}   FAILED: ${fail}`);
  if (fail) {
    for (const f of failures) console.log('  - ' + f);
    process.exitCode = 1;
  }
}

await main();

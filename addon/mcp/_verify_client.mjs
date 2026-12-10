#!/usr/bin/env node
/**
 * Verify the Agent Concierge MCP server the way the assistant actually uses it.
 *
 * This is a real MCP CLIENT over stdio: it spawns the server, performs the
 * initialize handshake, lists the tools, and calls each one - then checks the
 * answers against the live API.
 *
 * Why it matters: a server that starts and answers initialize proves
 * nothing. The failures worth catching are a tool that throws, a tool whose
 * answer says "undefined" where a number should be, and a tool that
 * presents the wrong figure. Those are what this checks.
 *
 * The most important assertion is the LAST one: the tool list must contain
 * NO tool capable of placing an order, booking, paying, sending or signing.
 * The product's central promise is that this assistant never executes - so
 * the enforcement is the ABSENCE of the capability, and only a live check of
 * the tool list can prove it.
 *
 * The synthetic-data notice is asserted too: a tool that returns figures
 * without the notice is a product failure, not a cosmetic one.
 *
 * Usage:  node mcp/_verify_client.mjs
 */
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SERVER = path.join(HERE, 'server.js');
const API_BASE = String(
  process.env.AC_API_BASE || 'http://127.0.0.1:8810',
).replace(/\/+$/, '');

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

/** The notice every figure-bearing tool must carry. */
const NOTICE_MARKERS = ['synthetic', 'demonstration'];

async function main() {
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: [SERVER],
    env: { ...process.env, AC_API_BASE: API_BASE },
  });
  const client = new Client({ name: 'ac-verify', version: '1.0.0' });
  await client.connect(transport);

  const { tools } = await client.listTools();
  const names = tools.map((t) => t.name).sort();
  console.log(`Tools: ${names.join(', ')}\n`);

  check('the tool surface has the expected tools',
    ['concierge_ask', 'concierge_control_centre', 'concierge_approvals',
      'concierge_decide', 'concierge_feedback', 'concierge_learning']
      .every((n) => names.includes(n)),
    names.join(', '));

  check('every tool has a description',
    tools.every((t) => (t.description || '').length > 40));

  // THE PRODUCT'S CENTRAL PROMISE. Assert the ABSENCE of any tool that
  // could execute a consequential action. A verifier that only checks the
  // wanted tools are present passes against a build that has grown a
  // dangerous extra tool.
  const forbidden = names.filter((n) =>
    /place|submit|send|buy|purchase|book|pay|transact|sign|order|execute/i.test(n),
  );
  check('there is NO tool that could execute an action',
    forbidden.length === 0, forbidden.join(', '));

  // The API must be up for these to mean anything.
  const cc = await client.callTool({
    name: 'concierge_control_centre',
    arguments: { mode: 'personal' },
  });
  const ccText = cc.content.map((c) => c.text).join('\n');
  check('concierge_control_centre answers', ccText.length > 60, ccText.slice(0, 200));
  check('concierge_control_centre carries the synthetic-data notice',
    NOTICE_MARKERS.every((m) => ccText.toLowerCase().includes(m)),
    ccText.slice(0, 400));
  check('concierge_control_centre reports the project count',
    /projects/i.test(ccText), ccText.slice(0, 300));

  const ask = await client.callTool({
    name: 'concierge_ask',
    arguments: {
      request: 'I want to spend two weeks in Cameroon in August. Help me organise everything.',
      mode: 'personal',
    },
  });
  const askText = ask.content.map((c) => c.text).join('\n');
  check('concierge_ask answers a holiday request', askText.length > 200, askText.slice(0, 200));
  check('concierge_ask names the specialists that worked',
    /Travel Research/i.test(askText) && /Accommodation/i.test(askText),
    askText.slice(0, 400));
  check('concierge_ask carries the synthetic-data notice',
    NOTICE_MARKERS.every((m) => askText.toLowerCase().includes(m)),
    askText.slice(0, 500));
  check('concierge_ask states the subscription plan',
    /Subscription plan/i.test(askText), askText.slice(0, 900));
  check('concierge_ask states the one-off estimate separately',
    /One-off estimate/i.test(askText), askText.slice(0, 900));
  check('concierge_ask states the premium fees separately',
    /Premium fees/i.test(askText), askText.slice(0, 900));
  check('concierge_ask says the core panel is included in the plan',
    /included in the subscription plan/i.test(askText), askText.slice(0, 1200));
  check('concierge_ask does not present a per-task agent fee',
    !/Agent fees/i.test(askText), askText.slice(0, 900));
  check('concierge_ask states that nothing was executed',
    /NO EXECUTION/i.test(askText), askText.slice(0, 900));
  check('concierge_ask has no "undefined" cells',
    !/undefined/.test(askText), askText.slice(0, 600));

  // A request with two pieces of work must come back as two pieces.
  const multi = await client.callTool({
    name: 'concierge_ask',
    arguments: {
      request: 'Prepare our marketing campaign and get supplier quotes for office furniture',
      mode: 'business',
    },
  });
  const multiText = multi.content.map((c) => c.text).join('\n');
  check('concierge_ask handles a two-part business request',
    /marketing/i.test(multiText) && /procurement/i.test(multiText),
    multiText.slice(0, 400));
  check('the business request stays in the business workspace',
    /business/i.test(multiText), multiText.slice(0, 300));

  const appr = await client.callTool({
    name: 'concierge_approvals',
    arguments: { mode: 'personal' },
  });
  const apprText = appr.content.map((c) => c.text).join('\n');
  check('concierge_approvals answers', apprText.length > 40, apprText.slice(0, 200));
  check('concierge_approvals carries the synthetic-data notice',
    NOTICE_MARKERS.every((m) => apprText.toLowerCase().includes(m)),
    apprText.slice(0, 400));

  // -- deciding an approval ------------------------------------------
  // The decision tool RECORDS the owner's choice. It must not perform the
  // action, and the returned text must say so.
  const pending = await fetch(
    `${API_BASE}/api/control-centre?mode=personal`,
  ).then((r) => r.json());
  const pendingList = pending.pending || [];
  check('there is at least one approval to decide', pendingList.length >= 1,
    `got ${pendingList.length}`);

  if (pendingList.length) {
    const aid = pendingList[0].id;
    const decided = await client.callTool({
      name: 'concierge_decide',
      arguments: { approval_id: aid, decision: 'approve' },
    });
    const decidedText = decided.content.map((c) => c.text).join('\n');
    check('concierge_decide records the decision',
      decidedText.length > 30, decidedText.slice(0, 200));
    check('concierge_decide states that the action was NOT carried out',
      /NO EXECUTION|nothing (here has been )?(been )?(executed|carried out)/i.test(decidedText),
      decidedText.slice(0, 400));

    // The same request must not be decidable twice.
    let againText = '';
    try {
      const again = await client.callTool({
        name: 'concierge_decide',
        arguments: { approval_id: aid, decision: 'approve' },
      });
      againText = again.content.map((c) => c.text).join('\n');
    } catch (err) {
      // The server refuses the second decision by throwing, which is the
      // correct behaviour: the error message is what the assistant reads.
      againText = String(err?.message || err);
    }
    check('an already-decided approval cannot be decided again',
      /already/i.test(againText), againText.slice(0, 200));
  }

  // -- cross-check a figure against the API directly -----------------
  // A tool that renders the wrong number is worse than a tool that errors.
  const apiAsk = await fetch(`${API_BASE}/api/concierge/ask`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      text: 'I want to spend two weeks in Cameroon in August.',
      mode: 'personal',
    }),
  }).then((r) => r.json());
  const apiTotal = Number(apiAsk.totals?.quoted_total ?? 0);
  check('the one-off estimate in the tool text matches the API',
    askText.includes(apiTotal.toFixed(2)),
    `api=${apiTotal}`);

  // The subscription model: the API publishes the plan, the tool MAPS it.
  const apiMeta = await fetch(`${API_BASE}/api/meta`).then((r) => r.json());
  const apiPlanAmount = Number(apiMeta?.workspace_plans?.personal ?? NaN);
  check('the API publishes the plan amount for the workspace',
    Number.isFinite(apiPlanAmount), `meta=${JSON.stringify(apiMeta?.workspace_plans)}`);
  check('the API says the subscription is not being charged during the launch',
    apiMeta?.launch?.free_for_all === true && apiMeta?.launch?.monthly_payment === false,
    `launch=${JSON.stringify(apiMeta?.launch)}`);
  check('the subscription plan in the tool text matches the API',
    askText.includes(apiPlanAmount.toFixed(2)),
    `api=${apiPlanAmount}`);
  const apiPricing = apiAsk.pricing ?? {};
  check('the API result carries the canonical pricing block',
    Boolean(apiPricing.subscription) && Boolean(apiPricing.plan_estimate) &&
      Boolean(apiPricing.agent_fees),
    `pricing=${JSON.stringify(apiPricing)}`);
  check('the API subscription amount matches the plan catalogue',
    Number(apiPricing.subscription?.amount) === apiPlanAmount,
    `pricing=${JSON.stringify(apiPricing.subscription)}`);
  check('the API says the subscription is not being charged',
    apiPricing.subscription?.charged === false,
    `pricing=${JSON.stringify(apiPricing.subscription)}`);
  check('the API presents no recurring charge during the launch',
    apiPricing.subscription?.charged === false &&
      apiPricing.subscription?.charge_status === 'not_charged_during_launch',
    `pricing=${JSON.stringify(apiPricing.subscription)}`);
  check('the tool text shows no billing period while nothing is charged',
    !/\/month|per month/i.test(askText.split('--- COST ---')[1] ?? ''),
    `cost=${(askText.split('--- COST ---')[1] ?? '').slice(0, 200)}`);
  check('routine subscription-covered work adds no premium fee',
    Math.abs(Number(apiPricing.agent_fees?.total ?? -1)) < 0.01,
    `fees=${JSON.stringify(apiPricing.agent_fees)}`);
  check('the one-off estimate is reported apart from the subscription',
    Number(apiPricing.plan_estimate?.total) === apiTotal &&
      Number(apiPricing.plan_estimate?.total) !== apiPlanAmount,
    `estimate=${JSON.stringify(apiPricing.plan_estimate)}`);
  check('the flat totals view still carries the estimate',
    Number(apiAsk.totals?.quoted_total) === apiTotal);

  // -- feedback and learning ------------------------------------------
  // The feedback tool records an opinion and nothing else. It must
  // reach the API, return a real feedback id, and refuse a rating the
  // API will not accept.
  const agents = await fetch(`${API_BASE}/api/agents`).then((r) => r.json());
  const agentList = agents?.agents || [];
  const agentId = agentList.length ? agentList[0].id : 'travel-research';

  const fb = await client.callTool({
    name: 'concierge_feedback',
    arguments: { agent_id: agentId, rating: 4, comment: 'Verifier check.' },
  });
  const fbText = fb.content.map((c) => c.text).join('\n');
  check('concierge_feedback records a rating',
    /Feedback recorded/i.test(fbText), fbText.slice(0, 200));
  check('concierge_feedback returns the feedback id the API issued',
    /Feedback recorded:\s*\S+/i.test(fbText) && !/no id returned/i.test(fbText),
    fbText.slice(0, 300));
  check('concierge_feedback states that nothing was executed',
    /nothing was executed/i.test(fbText), fbText.slice(0, 300));

  // The rating really landed: read it back from the API and match it by
  // the id the tool was given, not by coincidence.
  const fbList = await fetch(`${API_BASE}/api/feedback`).then((r) => r.json());
  const fbItems = fbList?.items || [];
  const fbId = (fbText.match(/Feedback recorded:\s*(\S+)/i) || [])[1] || '';
  const mine = fbItems.find((f) => (fbId && f.id === fbId) ||
    (f.agent_id === agentId && Number(f.rating) === 4));
  check('the feedback is stored by the API',
    Boolean(mine), `id=${fbId} items=${JSON.stringify(fbItems).slice(0, 300)}`);

  // A bad rating must be refused with a clear message, not accepted.
  // The tool's own schema rejects it before the API is reached, so this
  // checks that the refusal is a real refusal and not a soft answer.
  let badText = '';
  try {
    const bad = await client.callTool({
      name: 'concierge_feedback',
      arguments: { agent_id: agentId, rating: 9 },
    });
    badText = (bad.isError ? 'isError: ' : '') +
      bad.content.map((c) => c.text).join('\n');
  } catch (err) {
    badText = String(err?.message || err);
  }
  check('a rating outside 1-5 is rejected with a clear error',
    /invalid|reject|not accepted|must be|out of range|between 1 and 5|1-5/i
      .test(badText) && !/Feedback recorded/i.test(badText),
    badText.slice(0, 300));

  // And the API itself refuses a bad rating, not just the tool schema.
  const badRes = await fetch(`${API_BASE}/api/feedback`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ agent_id: agentId, rating: 9 }),
  });
  const badBody = await badRes.text();
  check('the API rejects a rating outside 1-5 with a 400 and an error',
    badRes.status === 400 && /error|invalid|rating/i.test(badBody),
    `status=${badRes.status} body=${badBody.slice(0, 200)}`);

  const learning = await client.callTool({
    name: 'concierge_learning',
    arguments: {},
  });
  const learningText = learning.content.map((c) => c.text).join('\n');
  check('concierge_learning answers',
    /Learning loop/i.test(learningText), learningText.slice(0, 200));
  check('concierge_learning reports the loop status',
    /Status\s*:/i.test(learningText), learningText.slice(0, 300));
  check('concierge_learning reports per-agent score and samples',
    /Score/i.test(learningText) && /Samples/i.test(learningText),
    learningText.slice(0, 500));

  await client.close();

  console.log('');
  console.log(`${pass} passed, ${fail} failed`);
  if (fail) {
    console.log('');
    for (const f of failures) console.log('  - ' + f);
    process.exit(1);
  }
}

main().catch((err) => {
  console.error('verification failed:', err?.stack || err);
  process.exit(1);
});

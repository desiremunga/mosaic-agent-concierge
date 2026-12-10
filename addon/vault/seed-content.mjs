#!/usr/bin/env node
/**
 * Build the Vault box content for the Mosaic Agent Concierge.
 *
 * The content is generated from LIVE sources, not from prose written by
 * hand, because a box that quotes a stale tool list or a stale port is a
 * trap: the agent reads it, believes it, and calls a tool that no longer
 * serves. Three live probes feed the entries:
 *
 *   1. the MCP server's own `tools/list`, asked over stdio by a real client
 *   2. the running API's /api/meta and /api/health
 *   3. the source of the service, for the routes and the deployment facts
 *
 * The output is `box-content.json`, which `seed-vault.mjs` writes through
 * the app. If a source is unreachable the entry says so IN THE ENTRY TEXT
 * rather than silently shipping an empty section - a box that says "the
 * service was unreachable when this box was written" is honest, and one
 * that quotes a figure it could not confirm is not.
 *
 * No credentials. No API keys, tokens or passwords appear here or in the
 * output. The only host:port is the loopback API base.
 *
 * Usage:  node vault/seed-content.mjs
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..', '..');
const OUT = path.join(HERE, 'box-content.json');
const SERVER = path.join(ROOT, 'addon', 'mcp', 'server.js');
const API_BASE = String(
  process.env.AC_API_BASE || 'http://127.0.0.1:8810',
).replace(/\/+$/, '');

// The second HTTP surface: the authenticated browser-facing one. It is the
// ONLY surface that may be published, because the machine surface binds the
// operator's reserved account and checks no session at all.
const WEB_BASE = String(
  process.env.AC_WEB_BASE || 'http://127.0.0.1:8811',
).replace(/\/+$/, '');

/* ------------------------------------------------------------------ *
 * Live probes
 * ------------------------------------------------------------------ */

async function probeMcpTools() {
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: [SERVER],
    env: { ...process.env, AC_API_BASE: API_BASE },
  });
  const client = new Client({ name: 'ac-seed', version: '1.0.0' });
  try {
    await client.connect(transport);
    const { tools } = await client.listTools();
    await client.close();
    return tools.map((t) => ({
      name: t.name,
      description: (t.description || '').trim(),
      params: Object.keys(t.inputSchema?.properties || {}),
      required: t.inputSchema?.required || [],
    }));
  } catch (err) {
    return { error: String(err?.message || err) };
  }
}

async function probeApi() {
  const out = {};
  for (const [key, route] of [
    ['health', '/api/health'],
    ['meta', '/api/meta'],
  ]) {
    try {
      const res = await fetch(API_BASE + route);
      out[key] = res.ok ? await res.json() : { error: `HTTP ${res.status}` };
    } catch (err) {
      out[key] = { error: String(err?.message || err) };
    }
  }
  try {
    const res = await fetch(WEB_BASE + '/api/health');
    out.web = res.ok ? await res.json() : { error: `HTTP ${res.status}` };
  } catch (err) {
    out.web = { error: String(err?.message || err) };
  }
  try {
    const res = await fetch(WEB_BASE + '/api/auth/session');
    out.webSession = { status: res.status };
  } catch (err) {
    out.webSession = { error: String(err?.message || err) };
  }
  return out;
}

/** The routes the API actually serves, read from the source. */
function readRoutes() {
  const src = fs.readFileSync(path.join(ROOT, 'server.py'), 'utf8');
  const routes = new Set();
  for (const m of src.matchAll(/path\s*==\s*"(\/api\/[a-z0-9\-/:]*)"/g)) {
    routes.add(m[1]);
  }
  return [...routes].sort();
}

/** The auth routes. These exist ONLY on the web surface. */
function readWebRoutes() {
  const src = fs.readFileSync(path.join(ROOT, 'server.py'), 'utf8');
  const routes = new Set();
  for (const m of src.matchAll(/path\s*==\s*"(\/api\/auth\/[a-z0-9\-]*)"/g)) {
    routes.add(m[1]);
  }
  return [...routes].sort();
}

/** The scheduled task and how the service actually starts. */
function readDeployment() {
  const out = { task: null, entry: null, vbs: null, cmd: null };
  const task = path.join(ROOT, 'scripts', 'install_service.py');
  if (fs.existsSync(task)) {
    const src = fs.readFileSync(task, 'utf8');
    const m = src.match(/TASK_NAME\s*=\s*["']([^"']+)["']/);
    if (m) out.task = m[1];
  }
  for (const [key, rel] of [
    ['vbs', 'scripts/concierge-service.vbs'],
    ['cmd', 'scripts/concierge-service.cmd'],
  ]) {
    const p = path.join(ROOT, rel);
    if (fs.existsSync(p)) out[key] = path.join(ROOT, rel);
  }
  return out;
}

/* ------------------------------------------------------------------ *
 * The box
 * ------------------------------------------------------------------ */

const BOX_NAME = 'Agent Concierge';

/**
 * The tool names the box publishes when the live list could not be read.
 *
 * concierge_feedback is part of the surface: the owner rates an answer and
 * leaves a comment, and the rating feeds the agent accuracy score.
 */
const EXPECTED_TOOLS = [
  'concierge_ask',
  'concierge_control_centre',
  'concierge_approvals',
  'concierge_decide',
  'concierge_feedback',
];

/** The tool names to publish: the live ones, or the expected list. */
function toolNamesFor(toolList) {
  return toolList.length ? toolList.map((t) => t.name) : EXPECTED_TOOLS.slice();
}

function buildDescription(toolCount, toolNames) {
  return [
    'The Mosaic Agent Concierge: one local intelligence layer over a network of specialist AI agents.',
    'The Concierge understands a request in the owner\'s own words, discovers specialist agents by CAPABILITY',
    '(never by hard-coded names), delegates the pieces to them, negotiates prices and lead times, manages',
    'permissions, and synthesises ONE combined result.',
    '',
    'TWO WORKSPACES, NEVER MIXED: "personal" (travel, shopping, education, research, finances, personal',
    'administration) and "business" (operations, marketing, procurement, finance, sales, business administration).',
    '',
    'ACCOUNTS AND WORKSPACES ARE TWO AXES. A workspace separates two areas of ONE owner\'s work; an account',
    'separates OWNERS from each other. Each account is an individual (personal workspace) or a business',
    '(business workspace), and no account can read another account\'s profiles, projects, tasks, quotes,',
    'approvals, memory or agent authorisations.',
    '',
    'THE CONCIERGE NEVER EXECUTES. It prepares drafts and raises approval requests. Booking, ordering, paying,',
    'sending and signing are left to the owner. There is no tool in this product that can carry out such an',
    'action; the enforcement is the ABSENCE of that capability, not a flag on it.',
    '',
    'THE OFFER IS SUBSCRIPTION PLANS: Individual Concierge and Business Concierge. During the launch',
    'nothing is charged - every plan is free for everyone for now and no monthly payment is taken -',
    'and every account gets the whole concierge. Accounts are opened by invitation.',
    '',
    'EVERY SPECIALIST LEARNS, IN A BOUNDED LOOP. It re-reads recorded outcomes and owner feedback,',
    'updates its own accuracy score and a reviewable revision note, and re-ranks discovery. It recomputes',
    'IMMEDIATELY when a rating arrives, and on a timer as a backstop. A score needs two ratings before',
    'it counts; ratings below that threshold are shown as recorded, not counted yet.',
    'Every revision is stored with its rationale and can be read back, so a change in behaviour is',
    'auditable. Learning is account and workspace scoped, and the two workspaces never leak into',
    'each other.',
    '',
    toolCount
      ? `MCP TOOLS (${toolCount} total): ${toolNames.join(', ')}.`
      : `MCP TOOLS (the live list could not be confirmed when this box was written): ${toolNames.join(', ')}.`,
    '',
    'LIVE EVIDENCE IS JUDGED, NOT JUST COLLECTED. A live source that ignored the question is not',
    'evidence. A notice is only evidence about a product when the product appears in what the',
    'CONTRACT IS ABOUT - title, description, classification, items - not merely inside the name of a',
    'company that happens to contain the word. A product word is matched against whole words, with',
    'ONE genuine slip forgiven: a swapped pair is one slip, a shared prefix is not a slip at all.',
    '',
    'EVERY SOURCE THAT WAS ASKED IS RECORDED, on every surface. "Searched and held nothing" is',
    'not the same as "never asked": the states are searched, partial, cached, rate_limited, failed',
    'and not_attempted, and a rate limit is never described as a broken source. The sources are',
    'asked CONCURRENTLY, each under its own ceiling, so a slow source cannot starve the others',
    'and our own budget is never blamed on a healthy source.',
    '',
    'SYNTHETIC DEMONSTRATION DATA. Every price, quote, lead time and availability in this product comes from a',
    'bundled local demonstration dataset. It is NOT live market data and NOT a real quote. Never present these',
    'figures as real.',
  ].join(' ');
}

function entry(label, content) {
  return { label, content: content.trim() };
}

/**
 * Build the entry list from already-probed facts.
 *
 * PURE ON PURPOSE: it takes the probe results and returns the entries, so the
 * payload can be built and inspected without starting a server and without
 * writing a file. main() is the only thing that probes and writes.
 */
export function buildEntries(ctx) {
  const { toolList, api, meta, health, routes, webRoutes, deploy, apiUp } = ctx;
  const entries = [];
  entries.push(entry(
    'What this product is',
    `Mosaic Agent Concierge, version ${meta.version || '1.0.0'}.

The Concierge is the user's main point of contact. It does NOT try to do everything itself. It is the intelligent
manager of other agents: it understands the goal, finds the right specialists, coordinates their work and delivers
one combined result.

Example: "I want to spend two weeks in Cameroon in August." The Concierge creates a project, delegates to the
Travel Research, Visa Information, Accommodation, Transport and Budget agents, compares the options, works out the
estimated total, identifies what is still missing, and asks the owner for permission before anything is booked.

SEVEN CORE CAPABILITIES, all implemented in the local service:
  1. Intent understanding - deterministic routing, most-specific pattern first.
  2. Context and memory - per-workspace project and preference memory.
  3. Agent discovery - specialists found BY CAPABILITY from the registry, with a
     primary-capability match bonus. No hard-coded agent names in the orchestration code.
  4. Task orchestration - decompose into tasks, assign, run, retry.
  5. Negotiation - obtain service prices, delivery estimates and availability.
  6. Permission management - three states: may_prepare, needs_approval, allowed.
  7. Results management - combine the outputs into one coherent result.

THE SPECIALISTS ARE NOT STATIC. Each one runs a bounded learning loop over recorded outcomes and
owner feedback, keeps an accuracy score and a reviewable revision note, and is re-ranked by those
scores. Each answer can be rated by the owner. Requests with no specialist are recorded and
aggregated into a ranked unmet-capability list, which is the roadmap signal for what to build
next.

The service is local, stdlib Python and SQLite only. No web framework. No external dependencies. The API binds to
127.0.0.1 only.

THE TWO WORKSPACES NEVER MIX. Every row in the database carries a mode of "personal" or "business", every query is
filtered by it, and the API refuses an unknown mode with HTTP 400 rather than silently falling back to a default.
A request containing both personal and business clauses resolves to business work unless the owner explicitly asks
for the personal workspace.

All specialist output is SYNTHETIC DEMONSTRATION DATA from a bundled local dataset. It is not live market data.`,
  ));

  entries.push(entry(
    'The MCP tools',
    toolList.length
      ? toolList.map((t) => {
          const toolParams = t.params || [];
          const required = t.required || [];
          const params = toolParams.length
            ? toolParams.map((p) =>
                `      ${p}${required.includes(p) ? ' (required)' : ' (optional)'}`,
              ).join('\n')
            : '      (none)';
          return `### ${t.name}
${t.description}

    Parameters:
${params}`;
        }).join('\n\n')
      : `The MCP server could not be reached when this box was written, so the tool list could not be confirmed
LIVE. Do not rely on a remembered tool list - ask the server directly. The expected tools are
concierge_ask, concierge_control_centre, concierge_approvals, concierge_decide and
concierge_feedback.`,
  ));

  entries.push(entry(
    'How the tools are used',
    `concierge_ask is the front door for any request the owner makes. Give it the request in the owner's own words.

  concierge_ask({ request: "I want to spend two weeks in Cameroon in August.", mode: "personal" })

The parameter is named "request"; "text" is accepted as an alias. Pass "mode" only when the owner has made the
workspace explicit - the Concierge detects personal vs business from the request itself.

A request naming two pieces of work is SPLIT and both are coordinated. For example
"prepare our marketing campaign and get supplier quotes for office furniture" becomes a marketing task and a
procurement task in the business workspace.

concierge_control_centre is read-only: active projects, agents working, approvals awaiting the owner, tasks
completed, and the workspace permission level.

concierge_approvals is read-only: the approval requests the Concierge has raised. Each row is a PREPARED proposal
(a booking, an order, an email, a signed document) that has NOT been carried out.

concierge_decide records the OWNER'S decision on an approval request: "approve"/"approved"/"accept"/"yes" or
"reject"/"rejected"/"decline"/"declined". It is the only write tool here and it EXECUTES NOTHING. It marks the
request approved or declined so the owner can then book, pay, send or sign themselves, outside this product.
Always confirm the decision with the owner before calling it. A request that is not pending cannot be decided
again - the server refuses it.

concierge_feedback records the OWNER'S rating of an answer and an optional comment, from the front-end or
from the MCP tool. The rating is stored scoped to the account and workspace and feeds the accuracy score of
the agent that produced the answer. It changes NOTHING else: approval gating, permission levels, workspace
isolation and selective profile disclosure are the same whether the rating is high or low.

Every tool that carries figures repeats the synthetic-data notice in its own output. Do not strip it: an owner
who reads the numbers without the notice would take a fictional dataset for real prices.`,
  ));

  entries.push(entry(
    'The local API',
    `TWO HTTP SURFACES RUN IN ONE PROCESS. Both bind 127.0.0.1 only.

  ${API_BASE}   the MACHINE surface. This add-on, the MCP server and the CLI talk to it.
                It binds the operator's own reserved account for every request and checks NO
                session, so a client with no way to hold a credential keeps working. It is
                NOT published, and it must never be the one a public link points at.

  ${WEB_BASE}   the WEB surface. A browser-facing API that requires a session cookie, plus a
                CSRF token on every mutation. This is the ONLY surface that may be exposed
                publicly.

The machine surface is the single enforcement point. The MCP server calls it over HTTP; it does NOT read
the SQLite file directly, so no client can bypass the intent router, capability discovery, the permission gate or
the selective-disclosure rules.

Routes on the machine surface:
${routes.map((r) => `  ${r}`).join('\n')}

Routes that exist ONLY on the web surface:
${webRoutes.map((r) => `  ${r}`).join('\n')}

Only same-origin browser access is permitted. The explicit add-on origin is mosaic-addon://agent-concierge; any
other browser origin is refused with HTTP 403. The renderer is also served directly from the API for local testing.

An unknown mode is refused with HTTP 400. An empty request is refused with HTTP 400.

Live status at the time this box was written:
  machine surface reachable : ${apiUp ? 'yes' : 'NO - the service was unreachable when this box was written'}
  web surface reachable     : ${api.web && !api.web.error ? 'yes' : 'NO - the web surface was unreachable when this box was written'}
  agents registered         : ${health.agents ?? 'unknown'}
  projects                  : ${health.projects ?? 'unknown'}
  workspaces                : ${(health.modes || []).join(', ') || 'unknown'}`,
  ));

  entries.push(entry(
    'The web app and accounts',
    `THE CONCIERGE IS ALSO A WEB APPLICATION. People sign up on it, build a profile, and ask the Concierge
from a browser. It lives at ${WEB_BASE} on this machine, and it is the ONLY surface that may be exposed
publicly - the machine surface above holds the operator's own data and checks no session.

ACCOUNT KINDS. A person registers as an INDIVIDUAL or as a BUSINESS. The kind decides the workspace:
an individual account works in "personal", a business account works in "business", and an account can never
reach the other one - the attempt is refused with HTTP 403 rather than answered with the wrong workspace's data.

ACCOUNT AND WORKSPACE ARE TWO SEPARATE AXES, and both are enforced. The workspace separates two areas of ONE
owner's work. The account separates OWNERS from each other. Every user-owned row - profiles, profile grants,
projects, tasks, quotes, results, approvals, memory and agent authorisations - carries an account id, and the
DATA LAYER refuses any query against those tables that does not name the current account. A forgotten filter
raises an error rather than quietly returning another account's rows, which is the failure that matters in a
multi-user service.

A project belonging to another account answers HTTP 404, not 403, so the API does not confirm that the id
exists somewhere else.

CREDENTIALS. Passwords are stored as PBKDF2-HMAC-SHA256 with a per-password random salt and 210,000 iterations,
and are compared in constant time. A session is a random 256-bit token; only its SHA-256 hash is stored, it
travels in an HttpOnly cookie marked Secure over https, and every session carries a CSRF token that must be
presented in the X-CSRF-Token header on every write. A write without it is refused with HTTP 403.

THE RESERVED ACCOUNT. The install's own data belongs to a reserved non-loginable account called "local". It
holds this install's two workspaces, it is what the MCP tools and this box read, and it CANNOT be signed into
through the web UI - so the data described in this box is the operator's own, not a web user's. A web user's
data is visible only to that user.

WHAT THE PUBLIC LINK EXPOSES. A temporary public preview points at the WEB surface only. It publishes the
sign-up form, so anyone holding the link can try to create an ACCOUNT - but registration is INVITATION-ONLY,
so a stranger without a valid code gets nothing. That is a deliberate choice, not an accident; say so to the
owner rather than implying the link is private, or that it is wide open.`,
  ));

  entries.push(entry(
    'Permissions and the no-execution rule',
    `This is the product's central safety claim, so it is stated precisely.

THE CONCIERGE NEVER EXECUTES. The service has NO code path that places an order, books, pays, sends, signs or
transacts. Enforcement is by the ABSENCE of that capability: the MCP tool surface contains no such tool, and the
permission layer classifies every action class so that consequential ones are never auto-allowed.

Three permission states, returned by the service for every proposed action:
  may_prepare    - the Concierge may research and draft, but not act.
  needs_approval - the owner must approve first. An approval request is raised.
  allowed        - the action class may proceed unattended.

Three action classes are OWNER-ONLY and are never auto-executed:
${(meta.owner_action_classes || ['draft_order', 'draft_booking', 'draft_email']).map((c) => `  ${c}`).join('\n')}

The permission level is 2 at the time this box was written: level 1 is research and recommendation only; level 2
permits preparing proposals that still await approval.

AN APPROVAL RECORDS INTENT ONLY. Deciding an approval does not carry it out. The owner acts outside the product.

Profile disclosure is selective, and it is enforced per agent. A profile field is disclosed to a specialist only
when BOTH hold:
  1. the field is relevant to a capability the agent actually has, AND
  2. the owner has explicitly granted that field to that agent.
Anything else is withheld, and the withheld fields are listed in the result so the omission is visible rather than
silent.`,
  ));

  entries.push(entry(
    'Registration: invitation-only',
    `EVERY ACCOUNT IS OPENED BY INVITATION CODE. Registration is gated at the door, and the gate does not
depend on which plan is wanted: every account gets the same concierge during the launch, because
nothing is charged. The gate controls WHO may hold an account, not which tier they land on.

The rule is enforced in the service, in the registration route, BEFORE the account is created.
  no code at all  -> HTTP 400, "An invitation code is required to create an account."
  an unknown code -> HTTP 403, "That invitation code is not valid."
  a valid code    -> the account is created on the plan its workspace uses.

Every failure returns the SAME message. Whether a code was unknown, expired, revoked or already
used is not disclosed, because that difference would let a stranger probe which codes exist.

HOW A CODE IS STORED. Only the SHA-256 hash of the code is stored, exactly like a session token.
The database therefore holds no working invitation: somebody who copies the file still cannot
register. The plain code is returned ONCE, at the moment it is minted, and never again.

HOW THE OPERATOR HANDS THEM OUT. Minting happens on the LOOPBACK machine surface, which is never
published through the tunnel. The web surface - the one a stranger can reach - has no route that
mints, lists or revokes anything; those routes answer 404 there, before any authentication check,
so the public surface does not even disclose that they exist.

  .venv/Scripts/python.exe scripts/mint_invite.py --label "someone's name" --max-uses 0

--max-uses 0 mints an unlimited code, 1 is the default (a single sign-up), and --expires-days N
sets an expiry. --list shows the invitations without their codes, and --revoke <id> switches one
off without taking the service down. A use is REFUNDED if the account it was meant for turns out
to be invalid, so a typo in an email address does not burn a single-use code.

WHAT THIS DOES NOT DO. An invitation gate controls WHO may hold an account. It is not a substitute
for HTTPS identity, rate limiting, abuse monitoring or a production identity provider, and it should
not be mistaken for one.`,
  ));

  entries.push(entry(
    'Pricing: subscription plans, free for everyone for now',
    `THE OFFER IS SUBSCRIPTION PLANS, NOT A FREE/PRO SPLIT. There are two plans:

  Individual Concierge  - the personal workspace
  Business Concierge    - the business workspace

NO MONTHLY PAYMENT IS TAKEN. During the launch every plan is charged \u00a30.00: the plan catalogue is in
place and the subscription billing is switched off, so nothing is billed and no card is asked for. The
API publishes this state - /api/meta carries a "launch" block saying free_for_all is true and
monthly_payment is false - and every client shows the launch notice rather than a monthly figure it
is not charging. A page that displays a price it is not taking is lying, so the list prices are NOT
published while the launch is on.

WHAT EVERY ACCOUNT GETS, WHETHER IT IS CHARGED OR NOT: the whole core specialist panel, the
deterministic routing, capability discovery, the local-model research note, the feedback and
learning loop, the unmet-capability list, the node catalogue, and EVERY approval gate. The
Concierge still prepares drafts, still raises approval requests and still records the owner's
decision. It still never executes.

Routine use of the core specialist panel is INCLUDED in the subscription plan. A covered agent
contributes \u00a30.00 to the per-task fee total; its published figure is kept as a REFERENCE
value so the work it did is still visible, but the account is not charged it separately.

The plan follows the WORKSPACE, not the account row: a personal workspace is priced on the
Individual plan, a business workspace on the Business plan. The catalogue lives in app/config.py
and is published by the API's metadata route, so the browser, the desktop add-on and the MCP tool
all MAP the same numbers instead of computing their own. Switching charging on later is one flag:
the list prices are still held in the configuration.`,
  ));

  entries.push(entry(
    'Costs in the results',
    `A result carries a pricing block with THREE separate figures, and they must not be added together or conflated:

  subscription  - the subscription plan: amount, currency, billing interval, and whether that
                  amount is being charged at all. During the launch it is not, and the block says so.
  plan_estimate - the estimated cost of the PLAN being assembled: what the owner would spend on the
                  flights, accommodation, transport and other line items. An ESTIMATE, not a charge.
                  Carried as quoted_total for compatibility.
  agent_fees    - the sum of what the AGENTS charge for doing the work. This is the Concierge's
                  own cost of service, and it is \u00a30.00 for routine subscription-covered work.
                  It is non-zero only for a premium lane that is explicitly outside the plan.

The subscription is never hidden inside agent_fees and never added to the estimate. A client
that derives the price locally will drift from the configured plan and will render a recurring
charge as if it were a per-task fee, so every surface reads the API's figures.

THE THREE CATEGORIES STAY DISTINCT ON EVERY PLAN. Every account still carries a subscription
block - it reads GBP 0.00 during the launch, because that is what is charged. It is not folded
into agent_fees to look like a charge, and a plan_estimate is not added to the subscription plan.
A subscription is never hidden inside agent_fees; a one-off estimate is never added to the
subscription plan.

Each quote row also carries a quote_type - plan_estimate, premium_fee or subscription - so the
one-off estimate can be summed by its own tag and a separately charged fee can never be
absorbed into it.

The Budget agent produces a COMBINED total that already includes the component quotes. Its quote is
therefore not added again to the component quotes - the result carries a quoted_source field saying whether the
total came from a combiner or from the sum of the line items. Getting this wrong doubles the headline figure, so
read quoted_source when reporting a total.`,
  ));

  entries.push(entry(
    'Living agents: the bounded learning loop',
    `EVERY SPECIALIST RUNS A BOUNDED LEARNING LOOP, not a static lookup.

WHAT THE LOOP DOES. The service evaluates the recorded outcomes and the user feedback for each
agent and:
  1. updates a PER-AGENT ACCURACY SCORE,
  2. writes a REVISION NOTE - human-readable, and reviewable by the owner,
  3. RE-RANKS DISCOVERY using those scores, so a specialist that has been answering well is
     preferred over one that has not.

IT RUNS WHEN IT IS NEEDED, NOT ONLY ON A TIMER. A timer alone is not enough: a user who gives the
second rating and sees an unchanged panel concludes the feature is broken. So a rating triggers an
immediate recompute of THAT account's scores, and the periodic loop remains as the backstop. The
recompute is account-scoped, so it can only ever touch the calling account's own rows.

A SCORE NEEDS TWO RATINGS BEFORE IT COUNTS. One rating is an opinion, not a signal. Until the
threshold is met, the ratings are still SHOWN - as "recorded, not counted yet" - so the panel never
claims there is no feedback when the user has just given some.

WHAT THE LOOP IS NOT. It is a background process with BOUNDS, not unrestricted self-modification.
  - There is NO background model training.
  - There is NO unrestricted source-code rewriting.
  - The loop revises ranking, scores and notes. It does not change what the system is permitted to
    do.

EVERY REVISION IS STORED WITH ITS RATIONALE and can be read back. A change in how an agent behaves
is therefore AUDITABLE rather than mysterious: the owner can see what changed, why it changed, and
when. Treat the revision notes as the record of the agent's development, not as decoration.

LEARNING IS ACCOUNT AND WORKSPACE SCOPED. A score earned in the personal workspace never applies in
the business workspace, and neither workspace's scores are visible to another account. The two
workspaces do not leak into each other, and learning does not create a path around that isolation.

THE ACCURACY SCORE IS A DISCOVERY SIGNAL, NOT A PERMISSION. A high score does not unlock an action,
raise a permission level or remove an approval gate.`,
  ));

  entries.push(entry(
    'Feedback: rating an answer',
    `THE OWNER CAN RATE AN ANSWER AND LEAVE A COMMENT, from the front-end or through the MCP tool
concierge_feedback.

WHERE IT GOES. Feedback is stored scoped to the ACCOUNT and the WORKSPACE. It is visible to the
owner who gave it, and it feeds the accuracy score of the agent that produced the answer, so it
feeds the learning loop described in the previous entry.

WHAT IT DOES NOT DO. Feedback NEVER CHANGES WHAT THE SYSTEM IS ALLOWED TO DO. Approval gating,
permission levels, workspace isolation and selective profile disclosure are unchanged by any score,
at any value. A rating is not a permission grant, and no sequence of ratings can promote a
may_prepare action to an allowed one or unmask a withheld profile field.`,
  ));

  entries.push(entry(
    'Local LLM research',
    `WHEN A LOCAL OLLAMA MODEL IS AVAILABLE, the Concierge uses it to RESEARCH the request and to
DRAFT THE NARRATIVE around the result. Every response is LABELLED as model-generated or
deterministic, so the reader always knows which one they are looking at.

IT RUNS ON THE USER'S OWN MACHINE. Account and profile data is NOT sent to any external service by
default. The model is local, and the label says which answer came from it.

IF THE MODEL IS SLOW OR ABSENT, THE DETERMINISTIC RESULT STANDS and the response is labelled
accordingly. A missing or slow local model is not an error state and does not block the request;
it changes the label and the narrative, not the answer's structure or its gating.

ONE MODEL AT A TIME. Only one model is held in memory at a time - a second model is NEVER loaded
while one is resident, because on this hardware two resident models starve the machine. Requests
queue behind the resident model rather than loading a second one.

THE MODEL IS SLOW ON THIS HARDWARE AND THE SYSTEM SAYS SO. A cold model load took about 86 seconds
on this machine; a warm one answers in roughly 20. Research is therefore ASYNCHRONOUS: the request
answers immediately with the deterministic result and a request id, and the note arrives later.
The status is published - pending, ready or unavailable - and the note names the model that wrote
it.

A NOTE BUILT FROM DEMONSTRATION DATA IS LABELLED AS SUCH. See the entry on research provenance.`,
  ));

  entries.push(entry(
    'Node factories: HyperCycle AIM nodes',
    `THE ADD-ON CAN READ THE USER'S OWN HYPERCYCLE NODE REGISTRY through Mosaic's nodes:read
permission, PROBE each configured node for its AIM capabilities, and offer the resulting
node-backed specialists as EXTERNAL AGENTS.

HOW A NODE-BACKED AGENT IS MARKED. Every node-backed agent carries its SOURCE and its PER-CALL
PRICE, so the reader can tell what the call costs and where the capability comes from before it
is used.

NODE-BACKED AGENTS ARE A PAID CAPABILITY. A node call can cost money, so it is quoted on its own
line and gated behind an approval; the API refuses a node-backed specialist for an account without
the entitlement rather than calling it and charging afterwards. During the launch nothing is
charged, so every account holds the entitlement and may use node-backed specialists - the
capability is not withdrawn, only not billed.

AN UNREACHABLE NODE IS REPORTED AS UNREACHABLE. It is not silently skipped: a node that cannot be
reached is surfaced with that status, because a node that disappears from the list without saying
so is indistinguishable from a node that does not exist.

NO NODE CREDENTIAL OR LICENCE KEY IS EVER PUBLISHED, through the API or through the renderer. The
registry is read through the permission; the secrets in it stay in the registry. Credential-shaped
fields are stripped on BOTH the client and the server side, so a secret cannot leak by a route that
merely forgot to filter it.

THE NODES ROUTE IS THE INSPECTABLE CATALOGUE. GET /api/nodes returns every registered node with
its id, name, host, port, reachability, status, error and the AIM slots it advertises. A node that
could not be reached is returned with its error and an explicit status - never dropped from the
list, because a node that silently disappears is indistinguishable from one that never existed.

REGISTRATION IS AN OPERATOR ACTION. POST /api/nodes/register exists only on the loopback machine
surface. The public surface returns HTTP 404 for it, before any authentication check, so the route's
existence is not disclosed to the public either.

See also the entry on the node catalogue, which explains what to add and how to add it.`,
  ));

  entries.push(entry(
    'What to build next: the unmet-capability list',
    `THE FIRST USERS ARE THE ONES WHO TEACH THE PRODUCT WHAT TO ADD. When a request arrives that NO
specialist covers, the Concierge records it as an unmet capability, aggregates those records, and
publishes a RANKED list of "what users asked for that is not built yet".

THE LIST IS THE ROADMAP SIGNAL. It is what the maintainer reads when deciding what to implement
next. Repeated asks rank above one-off asks, because the volume of unmet demand is the evidence.

HOW TO READ IT. An item on the list means a real request had no specialist for it - not that the
request was malformed. A request that no specialist covers still answers with the usual
no_agents_found semantics; the request is not lost, it is recorded.`,
  ));

  entries.push(entry(
    'The living-agent surfaces: what each new route does',
    `THE MVP ADDED SEVERAL READ AND WRITE SURFACES. They are on the machine surface, and they are the
observable half of the "living agent" claim - a learning loop you cannot read is indistinguishable
from no learning loop at all.

  GET  /api/learning          the loop's state: whether it is running, its interval, when it last
                              ran, how many runs it has made, and the revisions it has written.
                              It also lists per-agent scores (agent, workspace, score, sample count,
                              current revision) so a user can see WHICH specialist has improved
                              and by how much.

  GET  /api/feedback          the ratings the owner has given, newest first, with the agent, the
                              request they refer to, the rating and the comment.

  POST /api/feedback          records a rating. It takes an agent, an optional request reference, a
                              rating from 1 to 5, and an optional comment. It returns the feedback
                              id and whether it was accepted. Recording a rating EXECUTES NOTHING:
                              the answer already happened, and the rating only feeds the score.

  GET  /api/unmet             the ranked list of capabilities users asked for that no specialist
                              covers, with the request count and when each was last seen. This is
                              the roadmap signal, not an error log.

  GET  /api/research?request_id=...   the local-model note for one request. It reports a status
                              (pending, ready or unavailable), the note itself when it is ready,
                              and the model that wrote it.

  GET  /api/nodes             the node registry as the Concierge sees it: each node's id, name,
                              host, port, whether it answered, its status, the error if it failed,
                              and the AIM slots it advertises.

READ THEM, THEN TRUST THEM. The learning loop's counters and revisions are the evidence that the
agents are improving. The unmet list is the evidence that the roadmap is being driven by users.`,
  ));

  entries.push(entry(
    'Research provenance: demonstration data is labelled, not dressed up',
    `THIS WAS A REAL DEFECT AND IT WAS FIXED. The first live research cycle produced a confident
local-model note that repeated the SYNTHETIC demonstration prices as if they were live findings.
A note that reads like a quote but is made of invented numbers is worse than no note at all,
because the user cannot tell which one they are looking at.

THE RULE NOW, IN THREE LAYERS. A research note may only be published if:
  1. the model declares the figures as DEMONSTRATION DATA in the note itself,
  2. the API publishes the BASIS of the note - synthetic_demonstration - and carries a demo_notice,
  3. every option the note describes is LABELLED "demonstration value, not a live quote" in the
     result the user reads.

THE NOTE SAYS WHICH MODEL WROTE IT. The answer also carries the model name and how long the call
took, so a slow local model is visible rather than mysterious.

WHAT THE DEMONSTRATION DATA ACTUALLY IS. It is a synthetic dataset generated locally so the
research path can be exercised without calling a paid service. It exercises the shape of the
answer - the comparison, the trade-offs, the missing information - and it does NOT represent market
prices, availability or any real supplier's terms.

A NODE THAT COULD NOT BE REACHED IS NEVER SUBSTITUTED. Local output is not relabelled as remote
node evidence. When a node is unreachable the result says unavailable and says which node failed,
rather than quietly answering from the local model and calling it the node's answer.`,
  ));

  entries.push(entry(
    'Live provider evidence: every finding says where it came from',
    `THE SPECIALISTS' OWN FIGURES ARE STILL A DEMONSTRATION DATASET. Their prices, lead times and
availabilities are sample values and every surface says so. But the request itself is now answered with
REAL, PUBLIC, KEY-FREE SOURCES, and the two are never mixed.

THE LIVE SOURCES.
  UK Contracts Finder (OCDS)   published procurement notices: real contract titles, real values, the
                                buyer, the supplier, the publication date and a citable notice
                                document URL.
  Find a Tender (OCDS)         a second procurement feed, filtered over tender titles, tender
                                descriptions and the parties named in each release.
  Nominatim (OpenStreetMap)    venue, office, marketplace and supplier-directory listings. These are
                                DIRECTORY AND CONTEXT evidence: they show that a place or a business
                                is listed, NOT that it can quote, that it has stock, or that it is
                                bookable.
  Wikipedia and Wikidata        real entities, summaries, official sites, headquarters.
  Open-Meteo                   real place resolution and a real current weather observation.
  Frankfurter (ECB)            live currency reference rates - reference rates, not dealable quotes.

THE EVIDENCE CLASS IS ON THE ITEM, NOT ON THE BLOCK. Each finding carries its own class:
  live                     a live fact about this request - a published procurement notice with a
                           real value, a current exchange rate, a current observation.
  live_context             retrieved live but CONTEXT only: an entity summary, a directory listing.
                           Never a quote, a price, a stock level or an availability.
  synthetic_demonstration  the local sample dataset. Nothing live stood behind this figure.

A block-level basis is published as well, for readers who only want one answer: live,
live_with_demonstration_prices, or synthetic_demonstration. But a reader who wants to know about ONE
figure reads the class on that figure.

EVERY FINDING NAMES ITS SOURCE. The provider, the source name, the source URL and the retrieval time
travel with the finding, so a reader can go and look at the same source. The retrieval time is the
time the fact was fetched, not the time the answer was assembled.

A PROVIDER THAT FAILS IS NAMED, NOT SKIPPED. When a source cannot be reached the answer carries a
degraded list - the provider and the reason - and marks the result partial. A source that answered
partly is not presented as a source that answered wholly. And when NO source answered, the result
falls back to the demonstration dataset and says so in the basis: synthetic_demonstration.

A PROVIDER THAT ANSWERED SOMETHING ELSE IS NOT EVIDENCE EITHER. A source is only quoted when what
it returned actually mentions what was asked for. See "Relevance: a live source that ignored the
question is not evidence".

THE EVIDENCE IS PERSISTED, ACCOUNT-SCOPED. One row per published finding, keyed to the account, the
project and the request id, so the trail can be read back later. GET /api/evidence?request_id=... returns
that trail for the bound account only.

WHAT THIS DOES NOT MAKE TRUE. A published procurement notice is evidence that a contract was awarded at
a stated value. It is NOT a quote from that supplier for your order. A directory listing is not an
availability check. A reference rate is not a dealable price. The demo dataset remains demo data, and a
live figure sitting next to it does not turn it into a live figure.`,

  ));

  entries.push(entry(
    'Relevance: a live source that ignored the question is not evidence',
    `THE DEFECT THIS GUARDS. The UK Contracts Finder OCDS endpoint accepts a keyword parameter and
IGNORES IT. Every query returns the same newest notices, whether you asked about marble or about
freezers. The first live implementation passed those notices straight through, so a reader asking
about marble was shown a clean-energy contract with a real value and a real URL, and the product
called it evidence about marble. A real number about the wrong subject is more misleading than no
number at all, because it looks checkable.

THE RULE. A notice becomes evidence only if it mentions what was actually asked for. Every release
is searched across its title, its description, its classification, its items, the parties named and
the awarded suppliers. A notice that mentions none of the requested terms is dropped, and what
dropped it is not reported as a finding.

THE MATCH IS RECORDED, NOT ASSUMED. Each surviving finding carries the terms it was matched by, so a
reader can see WHY a notice was offered and judge it rather than take it on trust. The client shows
them: "Matched: freezers, laboratory".

THE TERMS COME FROM THE OWNER'S OWN WORDS. The product noun is read out of the request - the thing
after "source", "supply", "who supplies", "a supplier of" - and the place after a preposition.
Quantities are not search terms: "500 kg" is dropped. Nor is a bare verb: "ship", "book", "rent" and
"price" are the shape of a request, not the subject of it.

THE SECOND DEFECT, IN THE SAME AREA. A source that ANSWERS but holds nothing relevant is not the
same as a source that FAILED, and the two are treated differently. The Contracts Finder is walked
forward through its own cursor across several pages, because one page is one day's notices and the
thing a reader wants may be a fortnight old. Pages are taken politely, with a pause between them.

A RATE LIMIT IS A TEMPORARY CONDITION, NOT A FAILURE. A source that answers 429 is retried with a
backoff, respecting the Retry-After the source itself sent, and only then reported as a degradation.
A source that has just rate limited us is remembered and left alone for a cool-down window, so the
next request reports the degradation immediately instead of hammering a source that has already said
no. The reader is told the source did not answer and why.`,

  ));

  entries.push(entry(
    'The node registry permission: nodes:read',
    `THE DEFECT. The add-on could not read the user's node registry at all. Mosaic exposes the registry
through addonAPI.nodes.list() and addonAPI.nodes.getSavedAims(), and BOTH are protected. The add-on's
manifest declared no permissions, so the installed entry granted none, and Mosaic refused the call:

  The node registry could not be read from Mosaic: [PERMISSION_DENIED] Missing permission "nodes:read"

Mosaic was RIGHT to refuse it. An add-on that asks for nothing is given nothing, and the add-on had
simply never asked.

THE FIX IS IN THE MANIFEST AND THE INSTALL PATH. The manifest now declares exactly one permission:

  "permissions": ["nodes:read"]

nodes:read is in Mosaic's own supported permission vocabulary, and it is not one of the reserved
permissions (wallet:sign, agents:delete, vault:read, vault:write, notifications) that Mosaic will
never grant. Nothing else is asked for, because nothing else is needed.

THE INSTALLER NOW REFUSES A BAD PERMISSION LOUDLY. It carries Mosaic's permission vocabulary and the
reserved list, and it rejects a permission that is not in the vocabulary, a reserved permission, a
duplicate or a non-string - with a readable message instead of an add-on that silently never appears
as a tab. It grants exactly what the manifest declares, prints the granted list, and still preserves
every other add-on entry in the state file and backs the file up before writing it.

A MANIFEST CHANGE NEEDS A REINSTALL. The permission is read when the add-on is installed and when
Mosaic activates it, so the add-on was reinstalled into the profile and Mosaic was reloaded. The
installed manifest and the installed state entry were then read back to confirm the permission was
actually there - a change in the source tree is not a change in the running product.

WHAT THIS DOES NOT GRANT. nodes:read is READ access to a registry of addresses. It is not permission to
call a node, not permission to spend money, and not permission to see a licence key. Node work stays
behind an approval, and the registry's secrets stay in the registry.`,

  ));

  entries.push(entry(
    'Product or place: a notice that names only the place is not about the product',
    `THE DEFECT THIS GUARDS. A procurement notice was kept because it mentioned the PLACE the reader
named - "London" - while saying nothing about the product they asked for. A published contract in
London is a real contract with a real value and a real supplier, and it is STILL not evidence about
marble for a hotel in London. Shown beside the question it answers, it reads as an answer.

THE RULE. The search terms carry their KIND. The product noun - the thing after "source", "supply",
"who supplies", "a supplier of" - is a PRODUCT. A place - the word after "from", "in", "to", "near",
"for a hotel in" - is a PLACE. A notice that names the PRODUCT is ranked first. A notice that names
only the PLACE is kept, because it is real and the reader may want to know what was published there,
but it is ranked below and it says so on its face.

THE CLIENT SHOWS THE DIFFERENCE. A finding that matched only the place carries the line: "Matches
the place you named, not the product - published activity there, not a source for what you asked
for." The terms that caused the match are shown with it, and the stored evidence row keeps both the
terms and their kinds, so the judgement is available after the answer has been delivered.

THE MATCH IS ON WORDS, NOT ON A PHRASE. "laboratory freezers" matches a notice that says "freezers
for a laboratory building" - because that IS the notice the reader wants. Matching a multi-word term
as a phrase would throw away the very result that is right.`));

  entries.push(entry(
    'Naming the thing correctly: a source that answers about the wrong thing is not an answer',
    `THE DEFECT THIS GUARDS. A reader asked to source marble was shown the Wikipedia article for the
TOY, because Wikipedia's search ranks "marbles" by text similarity and the toy came first. The
reader asked about stone and was handed a child's plaything with a real URL and a real extract. A
correct-looking citation about the wrong subject is the same failure as a fabricated one: it survives
a glance.

THE RULE, IN THREE PARTS.

FIRST, ASK FOR THE SINGULAR. English articles are titled in the singular, so the search is made for
it: "marbles" becomes "marble", "freezers" becomes "freezer". This alone moves the rock above the
toy.

SECOND, ASK FOR THE ARTICLE, NOT FOR A SEARCH. Wikipedia's summary endpoint follows redirects, so
"Freezer" resolves to the article "Refrigerator" and "Marble" resolves to the rock. A direct request
for the article is more reliable than a ranked search, and it is cheaper.

THIRD, RANK THE EXACT TITLE FIRST. When a search is still needed, the article whose title IS the
thing asked about comes first, and the rest follow. A reader who wanted marble now gets the rock,
and the reader who wanted freezers gets the appliance rather than a sports trophy.

THE SAME RULE GOVERNS THE OTHER SOURCES. A 404 from Wikipedia is an ANSWER - the source was reached
and there is no article with that name - and it is not reported as a source failure. A source that
could not be reached IS reported, with its reason. The difference between "nothing there" and "the
source did not answer" is the difference between a complete answer and a partial one.`));

  entries.push(entry(
    'The live lookup has a deadline: the answer is never held hostage by a slow source',
    `THE DEFECT THIS GUARDS. The live providers were called on the REQUEST path, so a source that
was slow, or that had rate limited us and was being retried, held the reader's answer behind it. The
first live verifier run failed on exactly this: the business answer took longer than the renderer was
willing to wait, and the verifier reported a timeout.

THE RULE. The whole live lookup has a hard budget, enforced on every call. A provider call that
would exceed it is not attempted, and the provider is reported as NOT ATTEMPTED, with the reason.
The reader is told which source was skipped and why, rather than being left waiting or being shown a
result that is really a substitute.

A RATE LIMIT IS TREATED AS A TEMPORARY CONDITION, NOT AS AN ABSENCE. A source that answers 429 is
retried with a growing pause, and it respects the source's own Retry-After instruction when it gives
one. If it is still blocked, the failure is remembered for a cool-down, so the next request reports
the degradation straight away instead of hammering a source that has already said no. A source that
says "not now" must not be recorded as a source that says "there is nothing".

THE BUDGET IS NOT A CAPABILITY. The synthesis, the specialists and the demonstration dataset do not
depend on the live sources. A live source that answers adds a finding beside them; a live source
that does not answer is reported and the rest of the answer stands.`));

  entries.push(entry(
    'Automatic node discovery: added by capability, not by name',
    `A NODE IS ADDED BY WHAT IT CAN DO. The Concierge never names a node in its own code. It reads the
AIM metadata - the capabilities a slot answers to, the actions it offers, the slot it needs filled in,
and what it costs - and matches a request to a slot BY CAPABILITY.

WHERE THE METADATA COMES FROM. Two places, and both are the real thing rather than a stand-in:
  the node's own /info endpoint, probed by the Concierge, and
  the AIM data Mosaic has already saved for that node, read through the registry.
Whichever answered is used; a node that answers nothing is reported as unreachable and contributes
nothing to discovery.

AUTOMATIC REGISTRATION. The add-on registers the nodes it finds on start-up and on a refresh, so an
available node or AIM is ADDED rather than configured by hand. The registry is read through the
permission, credential-shaped fields are stripped on BOTH the client and the server side, and only the
address, the name and the capability metadata are handed over. The licence key never reaches the API,
the database or the renderer.

AN UNREACHABLE NODE IS STILL AN UNREACHABLE NODE. Registration is not reachability. A node that is
registered but cannot be reached is listed with that status and its error, and it contributes no
specialist - so no request is ever answered from local data while the page claims a remote node did
it.

THE COST IS VISIBLE BEFORE THE CALL. The per-call cost the node advertises is quoted on its own line,
separately from the subscription plan and from the plan estimate, and node-backed work stays
approval-gated.`,

  ));

  entries.push(entry(
    'The AIM manifest contract: how Mosaic 0.1.14 describes a node',
    `MOSAIC 0.1.14 DESCRIBES A NODE IN TWO PLACES, and a client that reads only one of them sees a
node with no name and no abilities. The two places are:

  1. the SAVED MANIFEST - the AIM's identity: its name, its short name, and the ENDPOINTS it
     exposes (each with a uri, its methods, its documentation and example calls);
  2. the node's OWN /info ANSWER - the slot numbers and the PRICE of each slot.

THE CONCIERCE READS BOTH AND RECONCILES THEM BY IDENTITY, NOT BY POSITION. A manifest list and a
price list that disagree about their order are still matched up correctly, because what identifies
a slot is its AIM and its slot NUMBER, not where it happened to sit in a list.

THE MANIFEST SURVIVES SANITISATION. A slot keeps its name, its actions, its documentation and its
identity, so a node that later becomes unreachable is still described honestly rather than
vanishing from the catalogue.

THE PRICE OF THE ENDPOINT IN USE WINS. A node may publish a default price and a different price for
a particular endpoint; the price of the endpoint the slot actually offers is the one that is quoted.

A SLOT WITH ACTIONS BUT NO PRICE IS KEPT. A missing price is a missing FACT, not a missing
CAPABILITY: the slot is still offered, still routed to, and still described as unpriced rather than
being quietly dropped or given a made-up number.

THE SAVED DATA CAN ARRIVE IN EITHER LAYOUT. A saved record may carry the AIMs inside an info/aim
envelope, or directly as a saved aim list, or both; all three are read. Every licence is processed
on its own, so one licence's slots never inherit another licence's name, actions or price.

NOTHING CREDENTIAL-SHAPED SURVIVES - AND THAT INCLUDES THE ROUTE ITSELF. A licence key, an API key
or a token inside a manifest is stripped on the server and in the renderer. So is an ENDPOINT whose
own PATH names a secret, and so is a secret embedded in an endpoint's documentation: the route is
dropped whole rather than filtered field by field, because a secret named in a path is still a
secret named in a path.

THE SAME CONTRACT IS HELD BY THE RENDERER. The renderer's own helpers are checked against the same
fixture the backend is checked against, so what the user sees and what the API returns cannot drift
apart. The renderer's slots are also handed to the backend on registration, and that handover is
checked to keep identity, actions, price and capability intact.`));

  entries.push(entry(
    'A future node activates itself: no change to this product',
    `A NODE THAT DOES NOT EXIST YET MUST NOT REQUIRE A CODE CHANGE WHEN IT ARRIVES. That is the
rule this product is held to, and it is checked rather than asserted:

  - the node's OWN WORDS are mapped onto the product's capability vocabulary, so a node that calls
    itself "Freight Carrier AIM" is discovered for transport work without the product knowing the
    name "Freight Carrier";
  - a capability the product has never heard of still maps, because the vocabulary is shared with
    the intent layer rather than a separate table of node names;
  - the registry, the discovery layer and the routing layer contain NO node name - not as a
    constant, not as a key, not as an address;
  - a node registered with saved AIM metadata contributes its specialists even when it cannot be
    reached, and a node with no metadata contributes nothing;
  - a node-backed specialist carries the node's published price, is quoted on its own line, is not
    authorised until it is granted, and is executed through Mosaic's bridge rather than by the
    Concierge.

So the HyperCycle node, when it is added to the user's registry, is picked up by capability and
priced from its own metadata. This product does not need to know it is coming.`));

  entries.push(entry(
    'Market data: Yahoo Finance, and why it is asked separately',
    `YAHOO FINANCE ANSWERS A DIFFERENT QUESTION from every other live source. The others answer a
question about the thing the reader is SOURCING. Yahoo Finance answers a question about a LISTED
INSTRUMENT, and the two must never be confused - a share price shown next to a supplier price is
an invitation to take one for the other.

SO IT IS ASKED BY THE REQUEST'S OWN WORDS, NOT BY A CAPABILITY. An ordinary buying request says
"price" and "quote" in nearly every sentence, so a capability-driven trigger would put a market
price next to a supplier price. This source is asked only when the reader names a ticker in an
unambiguous ticker context ("$AAPL", "AAPL stock", "NASDAQ:AAPL"), or uses market vocabulary about a
named instrument ("the share price of Shell", "market cap of Apple"), or asks for market measures
(dividend yield, price to earnings).

A BUYING REQUEST IS NEVER TREATED AS A MARKET REQUEST, whatever vocabulary it uses. "20 units of
steel stock" is inventory; "the shares of Shell" is an equity. When a buying marker is present -
supplier, vendor, procurement, sourcing, order, quotation, contract, units, inventory - only an
explicitly named ticker can make this source be asked. A source that is never asked is recorded as
NOT ATTEMPTED, which is a different fact from one that was asked and held nothing.

A MARKET QUOTE IS A LIVE FACT, AND IT SAYS WHAT IT IS. The price of a listed instrument is real and
retrievable, so it is published as live evidence with the symbol, the exchange, the currency, the
day's change and a link to the quote. It is labelled MARKET, and it states in words that it is not a
supplier quote for this request and that nothing was bought, sold or paid for.

IT NEVER ATTACHES TO A BUYING SECTION. The buying specialists carry a finance capability too, so
capability alone would let a market quote sit next to the prices of the things being bought. A
market quote is only attached to a section that does not buy. A market-quote request routes to the
finance specialists, so the answer comes back from the right desk.

A NAME RESOLVES ONLY TO AN INSTRUMENT THAT ANSWERS TO IT. A company name is looked up, and only a
listed equity, ETF, fund or index whose published name actually contains the words that were asked
for is accepted. A currency pair is not a company, and a request about a private company does not
resolve to an unrelated ticker - the reader is never shown a share price for a company they never
asked about. An unknown ticker is an ANSWER from a reachable source (nothing there), not a
degradation.`));

  entries.push(entry(
    'The company register: GLEIF, and what it is good for',
    `THE GLOBAL LEI INDEX (GLEIF) IS A COMPANY REGISTER, not a price list. It answers "does a legal
entity with this name exist, and what is its legal identity?" from the Legal Entity Identifier
Foundation's own records.

WHAT IT IS USED FOR. Confirming that a named company exists as a legal entity, and returning its
LEI, legal name and registered address, with a link to the register entry so the reader can check
it. A multi-word name is matched as a whole, case-insensitively, so "blue marble" does not match a
company called "Marble Holdings".

WHAT IT IS NOT USED FOR. It is not a price, a quote, a stock level, a carrier capacity figure or a
booking. A company register says a company exists; it says nothing about what that company will
charge, whether it can deliver, or whether it has a room free. The Concierge never dresses a
registry entry up as any of those.

THE EVIDENCE CLASS IS DIFFERENT. A register entry is LIVE CONTEXT: it is a real, retrieved,
citable fact about a legal entity, but it is context about a company, not a market answer. It is
labelled as such, with the source, the retrieval time and the register URL.`));

  entries.push(entry(
    'The node catalogue: what to add, and how to add it',
    `A NODE FACTORY is a provider-owned execution service. The Concierge does not implement the
capability; it matches the request to a capability, composes the plan, prices it, asks for
approval, and reads back the evidence. The catalogue exists so a user can see what is available
AND what they could add themselves.

WHAT THE CATALOGUE SHOWS FOR EVERY NODE. The provider, the capability it declares, the SLOT it
needs (the value the caller has to supply, such as an origin city or a budget), the action it
offers, the cost model, the availability, and a worked example of a call.

HOW TO ADD A NODE. In order of increasing work:
  1. Write a capability that the registry does not have yet. The unmet-capability list tells you
     which one to write - it is a ranked list of what users asked for and nothing served.
  2. Implement a provider that declares that capability, the slot it needs, and its cost. It
     answers on the AIM protocol shape the registry already speaks.
  3. Register it. Registration is an OPERATOR action on the loopback machine surface; it is not
     reachable from the public surface, and the public surface returns 404 for it.
  4. Check it. The catalogue shows the node as reachable with its slots, and the request planner
     can then match a request to it by capability.

WHAT THE CATALOGUE REFUSES TO SHOW. Credentials. A node's licence key, token or password is
stripped from anything the API or the renderer returns, on both the client and the server side.
The registry holds the secret; the catalogue holds the capability.

COST IS VISIBLE BEFORE THE CALL. A node call is a paid capability and is priced separately from the
subscription and from the plan estimate. A node that cannot be reached is reported as
unreachable rather than skipped, because a node that vanishes from the list without saying so
looks exactly like a node that does not exist.`,
  ));

  entries.push(entry(
    'Subscription plans: what the entitlement actually changes',
    `THE ENTITLEMENT IS ENFORCED BY THE SERVER, not by the client. The client is told what it may
show; the server decides what it may do.

EVERY ACCOUNT GETS THE WHOLE PRODUCT FOR NOW. That includes the core specialists, the
deterministic routing, capability discovery, the local-model research, the feedback and learning
loop, the unmet-capability list, and the node CATALOGUE - you can see the whole node landscape
whether or not you can call a paid node. Hiding the catalogue would make the product useless for
anyone trying to decide what to build.

WHAT CHARGING WILL CHANGE LATER. Premium models, longer research runs, PAID NODE CALLS, multi-agent
jobs, team governance and advanced evaluation are the paid capabilities. They are already switched
ON for everyone during the launch; charging is what is switched off.

THE SUBSCRIPTION IS NEVER HIDDEN INSIDE AGENT FEES. Three figures are reported separately
and are never added together by mistake:
  subscription    the subscription plan. Individual for a personal workspace, Business for a
                  business workspace. Charged at zero during the launch.
  plan_estimate   the estimated one-off cost of carrying out THIS request.
  agent_fees      fees for premium or specialist work on top.

THE BUDGET AGENT'S QUOTE IS A COMBINED TOTAL. It already includes the component quotes, so it is
NOT added to them again. The result carries a quoted_source field saying whether the headline
figure came from a combiner or from the sum of the line items.`,
  ));

  entries.push(entry(
    'How it runs',
    deploy.task
      ? `The service runs as a Windows logon scheduled task named "${deploy.task}", started through wscript.exe so it
survives the shell closing. It listens on ${API_BASE} (machine surface) and ${WEB_BASE} (web surface).

To check it is up:
  GET ${API_BASE}/api/health
  GET ${WEB_BASE}/api/health

The task is registered by scripts/install_service.py in the project directory. The service itself is server.py at
the project root, and it can also be run in the FOREGROUND as a development fallback:
  .venv/Scripts/python.exe server.py

DO NOT start a second copy. The scheduled task already owns the port and the database, and two instances against
the same SQLite file and the same port is a defect. Check the health endpoint first; if it answers, the service is
already running.`
      : `The service listens on ${API_BASE} and is started from the project directory:
  .venv/Scripts/python.exe server.py

Check it with GET ${API_BASE}/api/health before starting anything, so you do not launch a second instance against
the same port and the same database.`,
  ));

  entries.push(entry(
    'How a request is routed (and why an earlier version failed)',
    `ROUTING IS CAPABILITY-BASED, NOT A LIST OF NAMED CALLS. The Concierge reads the request, works out the
intent, and asks the REGISTRY which specialists declare the capability that intent needs. It does not contain a
table saying "a request about X calls agent Y". When a specialist is added to the registry it becomes reachable
without touching the router.

TWO WORKSPACES, ONE REGISTRY. An intent is first read as PERSONAL or BUSINESS, and the capability it needs is
then translated into that workspace's vocabulary. A business request that asks for the best price for marbles from
Italy resolves to the BUSINESS capability "procurement" and is served by the Procurement Agent, which is what a
company sourcing stock actually needs. The same words in a personal request resolve to the PERSONAL capability
"shopping" and are served by a personal shopping specialist.

A REQUEST THAT NAMES A COMPANY STAYS IN THE BUSINESS WORKSPACE. The business signal is read from the request
itself - "my company", "our business", "for the firm" - so a company request is not silently answered by personal
specialists, and a personal request is not silently answered by business ones.

WHAT WAS WRONG BEFORE, AND WHAT IT COST. The defect was in the CAPABILITY, not in the agent. A business sourcing
request was classified as personal SHOPPING, so the business registry was asked for a "shopping" specialist, found
none, and returned "no_agents_found". The Procurement Agent existed the whole time and was never asked. The same
request now returns the Procurement Agent and a real answer.

WHY "no_agents_found" IS AN APPLICATION ERROR, NOT A TRANSPORT FAILURE. The service answers a well-formed request
that no specialist covers with HTTP 422 and a message naming the capabilities it looked for. That is an ANSWER:
the request arrived, was understood, and no agent covers it.

A REQUEST THAT NO SPECIALIST COVERS IS STILL RECORDED. It is not only an error: the request is
logged as an unmet capability and aggregated into the ranked list of what users asked for that is
not built yet, which is the roadmap signal.

THE CLIENTS NOW SAY SO. The add-on, the web client and the MCP server all carry the HTTP STATUS on a failed call
and report it as an APPLICATION ERROR with the server's own message. Only a genuine connection failure - the
service not answering at all - is reported as "unreachable". Before the fix, every non-2xx response was labelled
"API unreachable", which sent the reader looking for a networking fault that did not exist.

DISCLOSURE IS NOT WIDENED BY THE FIX. Translating a capability does not grant a specialist any new profile field.
A field still reaches an agent only when the agent's own declared capabilities call for it AND the owner has
explicitly granted it. Everything else stays withheld and is listed as withheld.

A REQUEST THAT NAMES NO PRODUCT STILL ROUTES BY ITS VERB. The routing table keys on what the request is DOING,
not on what it is about. "My company needs to source marble from Italy" is PROCUREMENT because of the word
"source" - the same way "to buy" is. An earlier version of the table had "sourcing" but not "source", so the
request matched NO pattern at all and fell through to the low-confidence general fallback, which fanned the work
out to five unrelated specialists instead of the one that could answer it. The general fallback is a safety net,
not a router: it must not be what a normal request lands on.

MONEY COMING IN IS NOT MONEY GOING OUT. "How do we raise capital", "we need funding" and "our cash flow" are
FINANCE. They must not be routed to procurement, which is where money goes OUT. The two directions have different
specialists and different answers.`,
  ));

  entries.push(entry(
    'How it is verified',
    `The acceptance suite runs against a throwaway database and never touches live data:

  .venv/Scripts/python.exe tests/suite.py

It covers intent routing, capability-based discovery, orchestration, unified result synthesis, the permission model,
approval lifecycle, selective disclosure, workspace isolation and the HTTP surface itself (origin guard, mode
validation, static serving, traversal defence, approval decisions over HTTP). It also covers the ACCOUNT layer:
registration and login, session and CSRF handling, and the proof that one account cannot read another account's
projects, profiles, approvals or memory.

It also covers the LIVING-AGENT layer: feedback recording and reading, the learning loop's counters and revisions,
the unmet-capability list, the research route and its PROVENANCE contract - that a research note published from
synthetic material declares basis synthetic_demonstration and labels every figure as a demonstration value rather
than a live quote - the node catalogue and its degraded status when a node cannot be reached, account and workspace
isolation of the feedback and learning tables, and the fact that the operator-only routes are NOT exposed on the
public surface.

It also covers the LIVE-EVIDENCE layer, offline and against real sources. The relevance matcher is
proved against the defects it guards: a shared four-letter prefix is NOT a slip, so "freehills"
does NOT match "freezers"; an organisation name is NOT the subject, so "Blue Marble Research
Ltd" is NOT evidence about marble; a product word matches WHOLE WORDS, so "marble" does NOT
match "Marbella"; and an adjacent swap IS one slip, so "marbel" matches "marble". The searched
ledger is proved request-scoped, so one request's record cannot describe another request's
sources. The provider budget is proved to be enforced per source and on the whole request, and
that our own budget running out is NEVER reported as the source failing.

The MCP server is verified with a real MCP client over stdio, which spawns the server, performs the handshake, lists
the tools and calls each one against the running API:

  node addon/mcp/_verify_client.mjs

That harness asserts something a hand-written list cannot: that there is NO tool on the surface whose name suggests
it could place, send, buy, book, pay or sign. The safety property is the absence of the capability, so the check
has to be made against the live tool list.

The WEB surface is verified the same way, through the PUBLIC hostname rather than against the local port:

  node addon/scripts/verify_public.mjs <public-url>

That harness registers a disposable account, reads and writes a profile, proves a write without the CSRF token is
refused, proves a second account cannot see the first one's rows, and proves the machine surface is NOT the one
the tunnel published. It also proves the invitation gate: a registration with no code is
refused, a registration with an unknown code is refused, and a registration with a valid code succeeds. Free
registration, with no code, is expected to SUCCEED. The code is minted from the LOOPBACK machine surface, never
over the tunnel.`,
  ));

  entries.push(entry(
    'Not matched is not the same as matched-and-not-the-product',
    `THE DEFECT THIS GUARDS. A finding that carries NO matched terms at all was being labelled
"matches_product: false" - which reads as "we found it, and it is not about your product". That is
a different claim. The finding was not matched by any term; the question of whether it is about the
product was never reached. Flattening the two states makes a weak result look like a considered
one, and it makes the stored evidence lie about how it was found.

THE THREE STATES, AND THEY STAY SEPARATE.

TRUE - the product term was named in the source. This is a product match.
FALSE - a term was matched, but it was the PLACE, not the product. The finding is kept, ranked
  lower, and marked on its face.
NULL - no term matched at all, so the question does not apply. The finding is context - a live
  reference rate, an entity summary - and it says nothing about whether it is about the product.

A NOT NULL COLUMN CANNOT HOLD THE THIRD ONE. The live evidence table stores the state as a nullable
column, and an install that already has the older NOT NULL column is rebuilt at startup, with its
rows copied across unchanged. The three states then round-trip through storage exactly as they were
published: true, false and null come back as three different values, not as two.

WHY IT MATTERS TO THE READER. A reader asking about marble should not have to wonder whether a
London contract was rejected as irrelevant or was never considered. The terms that caused each
match are stored and shown, so the reason is available after the answer has been delivered, not
only while it was being built.`));


  entries.push(entry(
    'The evidence is shown on every surface, not only on the web page',
    `THE DEFECT THIS GUARDS. The live evidence - the source, the URL, the retrieval time, the
evidence class, the terms that caused the match - was rendered by the web page and by MCP. The
Mosaic add-on panel showed the answer and the demonstration notice but NOT the live evidence. A
reader working inside Mosaic, which is where the product is actually used, saw less than a reader
who happened to open the website. The same source, the same request, a different amount of truth
depending on the window.

THE RULE. There is ONE evidence block, and it is rendered by every surface that shows an answer:
the web page, the MCP tools, and the Mosaic renderer panel. Each of them shows the same things -
the findings, the evidence class of each finding, the source, the URL, the retrieval time, the
matched terms, the place-only caveat, and the list of sources that did NOT answer.

THE DEGRADED LIST IS PART OF THE ANSWER. A source that failed is named with its reason. It is not
quietly dropped, and nothing is silently substituted for it. A partial result says it is partial.

THE PLACE-ONLY CAVEAT IS SHOWN EVERYWHERE. It is written with a strict false check, so a null
match - a finding that was not term-matched at all - is never mislabelled as a place-only match.
That distinction is the difference between "we checked and it was not about your product" and "we
never matched it in the first place".`));

  entries.push(entry(
    'The right entity, and the right shape of a fact',
    `THE DEFECT THIS GUARDS. Two things went wrong in the same place - the facts a live source
returned about a thing.

FIRST, THE WRONG ENTITY. A reader asked about London got a hamlet in North Maluku, because
Wikidata's search happily returns anything that shares the name and the hamlet happened to rank
first. It had a real URL and real facts about a real place, and it was not the place the reader
meant. The reader asked for a supplier or a product IN a place, and the place itself was accepted
as the answer.

SECOND, THE WRONG SHAPE. A procurement notice carried a classification as a raw structure, and it
was printed as one: a scheme, an id and a description, in braces, in the middle of a sentence a
person is trying to read.

THE RULE, IN TWO PARTS.

PROMINENCE BEFORE THE LABEL. The number of Wikipedias an entity is written in is how widely it is
known. The city of London is in hundreds of them. The hamlet that shares its name is in a handful.
The prominence is bucketed rather than raw, so an obscure entity cannot win on the strength of an
exact label alone - a label match breaks a tie inside a band, it does not create one. The candidate
whose label IS the term, and which is well known, wins outright. An entity that is itself a PLACE
is never offered as the supplier or the product in that place.

A READABLE FACT. The classification is written as "CPV 38000000 - Laboratory, optical and precision
equipments". A Q-id is kept whole - "Q84", not "84" - because a truncated id cannot be looked up,
and a bare number means nothing to a reader.

WHAT THIS DOES NOT CHANGE. A source that cannot answer still says it could not answer. The entity
rules decide WHICH entity is the answer; they never manufacture one.`));

  entries.push(entry(
    'One slip, not many: how a misspelled product is matched',
    `THE DEFECT THIS GUARDS. A reader typed "marbels". The matcher accepted any pair of words that
shared a four-letter prefix, so "freehills" matched "freezers" - a completely different product
- and the answer confidently reported a rail contract about freezers as evidence about
freezers. A live, correctly-sourced, correctly-priced notice about the wrong thing is still the
wrong answer.

THE RULE. A product word matches a source word when it is the same word, the same word with its
plural ending, or ONE genuine slip away - and one slip means exactly one:

  * one letter substituted: "marbel" for "marble" is not this one, but "marblle" is an
    insertion and "marbl" is a deletion.
  * two letters SWAPPED: "marbel" for "marble" is one slip, because an adjacent transposition is
    one slip and not two. This is measured with a distance that counts a swap as one edit.
  * a shared prefix is NOT a slip. "freehills" and "freezers" share four letters and differ in
    six. That is not a typo, it is a different word, and it is rejected.

THE BOUNDS ARE TIGHT ON PURPOSE. A slip is only forgiven for a word of five letters or more, and
only one slip is forgiven. Beyond that the words are simply different words. A word of four
letters is not allowed to be wrong: there are not enough of them for one mistake to be
recognisable rather than merely convenient.

COMPARING WHOLE WORDS, NOT PIECES OF TEXT. The matcher compares tokens, not substrings. "marble"
does NOT match "Marbella", even though "Marbella" contains the letters of "marble" - a resort in
Spain is not a rock. A substring match would have reported a Spanish resort hotel as evidence
about marble.

WHAT THE READER SEES. The finding carries the term that matched, so the reader can judge the
match rather than take it on trust.`));

  entries.push(entry(
    'The contract is about something, and it is bought by someone',
    `THE DEFECT THIS GUARDS. A reader asked about marble. The answer included a published notice
whose text mentioned "Blue Marble Research Ltd" - a company whose NAME contained the word
marble. The notice was real, it had a real value, a real buyer and a real URL, and it was not
about marble. A source that mentions your word inside an organisation name is not evidence
about your product.

THE RULE. A published notice has two kinds of text, and they are judged differently.

WHAT THE CONTRACT IS ABOUT - the tender title, the description, the classification and the
items. A product term must be found HERE. If the product word appears only here, the notice is
about the product.

WHO THE CONTRACT IS WITH - the parties, the buyer and the awarded supplier. A PLACE term may be
found here, because a notice published in a country is legitimate context for a reader who asked
about that country. A PRODUCT term may NOT be found only here.

WHY PLACE IS TREATED DIFFERENTLY. A reader who asked about marble FROM ITALY wants to know what
is happening in Italy. A notice whose buyer or supplier is in Italy is relevant context. But a
reader who asked about marble wants marble, and "Blue Marble Research Ltd" is a company that
happens to be named marble - its contracts are about whatever it buys, not about marble.

WHAT THIS DOES NOT DO. It does not refuse the notice. The notice still appears with its real
value, buyer, supplier and URL, and it is marked with the terms that matched so the reader can
see that the match was on the place, not the product.`));

  entries.push(entry(
    'Searched and held nothing: what each source was asked',
    `THE DEFECT THIS GUARDS. The answer could say "nothing was published about that" whether or
not anyone had actually looked. A source that was never reached, a source that was asked and held
nothing, and a source that was asked and found something all produced the same silence, so a
reader could not tell which had happened.

THE RULE. Every source that was asked is RECORDED, with what it was asked and what it held, and
the record is published with the answer on every surface - the web page, the MCP tool and the
Mosaic add-on.

THE STATES, AND WHAT EACH ONE MEANS.

  searched       - the source was walked and it held what it held. The count of notices
                   examined and the count of relevant notices are both given.
  partial        - the source was walked but the walk was cut short by the budget. The answer
                   says what was found BEFORE the cut.
  cached         - the source was NOT walked this time; the answer comes from an earlier walk.
                   The count of notices examined is the count from THAT earlier walk, because
                   that is how many notices were looked at before the answer was decided. It is
                   not zero.
  rate_limited   - the source was asked and said "not now". The source is healthy; the request
                   rate was too high. It is never described as a broken source.
  failed         - the source was asked and could not be read.
  not_attempted  - the source was NOT asked this time at all, because the budget ran out first
                   or the source was backing off after an earlier rate limit. Nothing was
                   examined, because nothing was looked at.

WHY "NOT ATTEMPTED" IS ITS OWN STATE. Reporting a skipped source as one that was searched and
failed would blame a healthy source for the shape of our budget, and would tell the reader
their question was answered by a source that never looked. The state says what happened.

HOW A READER READS IT. "UK Contracts Finder - no relevant notice in 400 examined" means the
source was searched properly and held nothing about this product. "UK Contracts Finder - not
asked this time" means we did not look. "UK Contracts Finder - the source asked us to slow down"
means come back in a moment. These are three different answers and none of them is "there is
nothing there".`));

  entries.push(entry(
    'The sources are asked at the same time, each under its own ceiling',
    `THE DEFECT THIS GUARDS. The sources were asked one after another. The procurement sources
have to walk a published feed, which takes seconds, and the sources after them waited. By the
time the request's budget ran out, the later sources had never been asked at all - so the
answer said "nothing found" about sources that had never looked. The answer was wrong as well
as slow.

THE RULE. The sources are asked CONCURRENTLY. A source that answers in a fraction of a second
does not wait behind one that has to walk a feed. Each source still gets its OWN ceiling, so one
source that runs away cannot hold the whole request up, and the whole request still has a hard
deadline on top of that.

The effective limit for any source is the TIGHTER of the two: its own ceiling, and what is left
of the request budget. A source's own ceiling is set from what that source legitimately needs -
the procurement walk needs longer than a single-answer source - because a budget that cannot
cover a source's own work turns a healthy source into a reported failure.

OUR OWN BUDGET IS NOT THE SOURCE'S FAULT. When the budget is used up before a source has
finished answering, the answer says the live-lookup budget was used up before this source
finished answering. It does NOT say the source timed out, and it does NOT put the source into a
penalty period - the source did nothing wrong.

A RATE LIMIT IS A PAUSE, NOT A WITHDRAWAL. A source that rate limited us is left alone for two
minutes before it is asked again. Fifteen minutes of silence over one rate-limited request
would leave a reader without a source that is perfectly healthy.`));

  return entries;
}

async function main() {
  const [tools, api] = await Promise.all([probeMcpTools(), probeApi()]);
  const routes = readRoutes();
  const webRoutes = readWebRoutes();
  const deploy = readDeployment();

  const toolList = Array.isArray(tools) ? tools : [];
  const toolCount = toolList.length;
  const apiUp = api.health && !api.health.error ? true : false;

  const health = api.health || {};
  const meta = api.meta || {};

  const entries = buildEntries({
    toolList,
    api,
    meta,
    health,
    routes,
    webRoutes,
    deploy,
    apiUp,
  });

  const payload = {
    box: {
      name: BOX_NAME,
      description: buildDescription(toolCount, toolNamesFor(toolList)),
      sourceType: 'manual',
    },
    entries,
  };

  fs.writeFileSync(OUT, JSON.stringify(payload, null, 2), 'utf8');
  console.log(`Wrote ${OUT}`);
  console.log(`  box        : ${BOX_NAME} (${payload.box.description.length} char description)`);
  console.log(`  entries    : ${entries.length}`);
  entries.forEach((e) => console.log(`    - ${e.label} (${e.content.length} chars)`));


  console.log(`  tools seen : ${toolList.length ? toolList.map((t) => t.name).join(', ') : 'UNREACHABLE'}`);
  console.log(`  api        : ${apiUp ? 'reachable' : 'UNREACHABLE'}`);
}

// Only run when this file is the entry point. Importing it, to inspect the
// entries, must not probe a server or overwrite box-content.json.
const IS_ENTRY_POINT =
  process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (IS_ENTRY_POINT) {
  main().catch((err) => {
    console.error('failed to build the box content:', err?.stack || err);
    process.exit(1);
  });
}

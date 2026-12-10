/**
 * MCP server for the Mosaic Agent Concierge.
 *
 * The Mosaic assistant gets one front door and four supporting tools:
 *
 *   concierge_ask            - the Concierge: one request in the user's own
 *                              words, one combined result out
 *   concierge_control_centre - active projects, agents working, approvals
 *                              awaiting the owner, tasks completed
 *   concierge_approvals      - the approval requests the Concierge raised
 *   concierge_decide         - record the OWNER's decision on an approval
 *
 * Design notes that matter here:
 *
 *  - The tools talk to the local HTTP API rather than to the SQLite file.
 *    The API is the product's public surface, so every rule - the intent
 *    router, capability-based discovery, the permission gate, selective
 *    disclosure - lives in exactly one place.
 *
 *  - There is NO tool that books, pays, sends, signs or orders. The
 *    Concierge prepares a draft and raises an approval request; only the
 *    owner carries it out. `concierge_decide` records the owner's decision
 *    and it does NOT execute anything either - it marks the request
 *    approved or declined so the owner can then act outside the product.
 *    The safety property is enforced by the absence of a tool.
 *
 *  - The synthetic-data notice travels WITH the figures, on every tool
 *    that carries them. An assistant that reads the numbers and not the
 *    notice would present a fictional demo dataset as real prices and
 *    real availability, and the user would have no way to tell.
 *
 *  - The two workspaces never mix. Every tool takes a `mode` of
 *    "personal" or "business", and the API keeps the two apart. The
 *    assistant should pass the mode that matches the user's request, and
 *    the default is "personal".
 *
 *  - No credentials. The API is reached over loopback and the server holds
 *    no secret of any kind.
 *
 *  - stdout is reserved for the MCP protocol. Diagnostics go to stderr,
 *    because a stray log line on stdout corrupts the JSON-RPC framing.
 */
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { z } from 'zod';

/** Base URL of the local API. Configured by mcp/setup.js; never a secret. */
const API_BASE = String(
  process.env.AC_API_BASE || 'http://127.0.0.1:8810',
).replace(/\/+$/, '');

const server = new McpServer({
  name: 'agent-concierge',
  version: '1.0.0',
});

/* ------------------------------------------------------------------ *
 * HTTP helpers
 * ------------------------------------------------------------------ */

async function api(method, path, { body, params } = {}) {
  const url = new URL(API_BASE + path);
  for (const [k, v] of Object.entries(params || {})) {
    if (v !== undefined && v !== null && v !== '') url.searchParams.set(k, String(v));
  }
  let res;
  try {
    res = await fetch(url, {
      method,
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (err) {
    throw new Error(
      `Cannot reach the Agent Concierge API at ${API_BASE} (${err.message}). ` +
        'It runs as a logon scheduled task named "Mosaic Agent Concierge"; check it ' +
        'in Task Scheduler, or start it with "python server.py" in the project directory.',
    );
  }
  const raw = await res.text();
  let parsed = null;
  try {
    parsed = raw ? JSON.parse(raw) : null;
  } catch {
    parsed = { error: raw };
  }
  if (!res.ok) {
    // The API ANSWERED: this is a refusal of the request, not a
    // connectivity problem. The status travels with the error so the
    // caller can report the two differently.
    const msg = parsed?.message || parsed?.error || raw || `HTTP ${res.status}`;
    const err = new Error(
      `The Concierge rejected this request (HTTP ${res.status}): ${msg}`,
    );
    err.status = res.status;
    err.data = parsed;
    throw err;
  }
  return parsed;
}

const apiGet = (path, params) => api('GET', path, { params });
const apiPost = (path, body) => api('POST', path, { body });

function text(payload) {
  return {
    content: [
      {
        type: 'text',
        text: typeof payload === 'string' ? payload : JSON.stringify(payload, null, 2),
      },
    ],
  };
}

/** Compact table so the assistant gets readable text, not a wall of JSON. */
function table(headers, rows, emptyNote) {
  const head = headers.join(' | ');
  const lines = rows.map((r) =>
    r.map((c) => (c === null || c === undefined ? '' : String(c))).join(' | '),
  );
  // The headings are always printed. An optional note explains an empty
  // table, so the reader sees what the panel reports and why it is empty
  // rather than being shown a bare grid.
  if (!lines.length && emptyNote) return `${head}\n${'-'.repeat(head.length)}\n${emptyNote}`;
  return [head, '-'.repeat(head.length), ...lines].join('\n');
}

const gbp = (n) =>
  n === null || n === undefined ? '-' : `£${Number(n).toFixed(2)}`;

/**
 * The symbol for a currency code. A live notice can carry any currency,
 * so the amount is shown in ITS OWN currency rather than assumed to be
 * pounds.
 */
const currencySymbol = (code) => {
  const known = { GBP: '£', USD: '$', EUR: '€' };
  const key = String(code || 'GBP').toUpperCase();
  return known[key] || code || 'GBP';
};

/**
 * The live-evidence notice. It travels with every answer that carries
 * live findings, because a live fact beside a demonstration figure must
 * never be read as one of them.
 */
const LIVE_NOTICE = [
  '',
  'LIVE EVIDENCE: the findings below were retrieved from live public sources',
  'just now. Each one names its source and its evidence class. LIVE is a live',
  'fact about this request; CONTEXT is retrieved live but is context only (an',
  'entity summary, a directory listing) and is NOT a quote, price, stock level',
  'or availability. Demonstration prices and lead times elsewhere in this',
  'result remain demonstration values.',
].join('\n');

/**
 * Render the live findings. Each item is one line: the evidence class,
 * the source, the value, and the URL it can be checked at.
 */
  // What a searched source HELD, said in words the reader can judge.
  //
  // A source that was asked and held nothing relevant is NOT the same as
  // a source that was never asked, and a source answered from the cache
  // was not asked again either. The status decides the wording, so
  // "no relevant notice in 0 examined" never appears for a source that
  // was never looked at.
  function searchedHolding(s) {
    const held = s.matched || 0;
    const examined = s.examined || 0;
    const status = s.status || 'searched';
    const seen = examined ? ` (out of ${examined} examined)` : '';
    if (status === 'cached') {
      return (held
        ? `${held} relevant notice${held === 1 ? '' : 's'}`
        : 'no relevant notice') + seen
        + ' (from an earlier search, not looked up again)';
    }
    if (status === 'not_attempted') {
      return 'not asked this time';
    }
    if (status === 'rate_limited') {
      return 'the source asked us to slow down';
    }
    if (status === 'failed') {
      return 'the source could not be read';
    }
    if (status === 'partial') {
      return (held
        ? `${held} relevant notice${held === 1 ? '' : 's'}`
        : 'no relevant notice') + seen
        + ' before the search was cut short';
    }
    if (held) {
      return `${held} relevant notice${held === 1 ? '' : 's'}`;
    }
    if (examined) {
      return `no relevant notice in ${examined} examined`;
    }
    return 'no relevant notice';
  }
function liveEvidenceLines(r) {
  const findings = r.live_findings ?? [];
  const degraded = r.live_degraded ?? r.provenance?.degraded ?? [];
  const searched = r.live_searched ?? r.provenance?.searched ?? [];
  const lines = [];
  if (findings.length) {
    lines.push('', `--- LIVE EVIDENCE (${findings.length} finding(s)) ---`);
    for (const f of findings) {
      // A market quote is a live fact about a LISTED INSTRUMENT, and it
      // is labelled as one so it cannot be read as a supplier quote.
      const cls = f.kind === 'market_quote'
        ? 'MARKET (a listed instrument, not a supplier quote)'
        : (f.evidence === 'live' ? 'LIVE' : 'CONTEXT (not a quote)');
      const value =
        f.amount !== undefined && f.amount !== null && f.currency
          ? `${currencySymbol(f.currency)}${Number(f.amount).toLocaleString(
              'en-GB',
              { minimumFractionDigits: 0, maximumFractionDigits: 2 },
            )}`
          : (f.value ?? '');
      const parts = [
        `* [${cls}] ${f.source || f.provider || 'unknown'}`,
        f.title ? `| ${f.title}` : '',
        value ? `| ${value}` : '',
        f.retrieved_at ? `| retrieved ${f.retrieved_at}` : '',
        f.url ? `| ${f.url}` : '',
      ].filter(Boolean);
      lines.push(parts.join(' '));
      if (f.detail) lines.push(`    ${f.detail}`);
      if (f.matched_terms && f.matched_terms.length) {
        lines.push(`    matched: ${f.matched_terms.join(', ')}`);
      }
      if (f.matches_product === false) {
        // A notice that named only the PLACE is real published
        // activity, but it is not about the product the caller asked
        // for. Saying so keeps a coincidence from being passed off
        // as an answer.
        lines.push(
          '    NOTE: this matches the PLACE you named, not the product -',
          '    published activity there, not a source for what you asked for.',
        );
      }
    }
  }
  if (searched.length) {
    // What was SEARCHED, and what it held. A source that was asked and
    // held nothing relevant says so, so a caller can tell "nothing was
    // published about that" from "we never looked".
    lines.push(
      '',
      `--- SOURCES THAT WERE SEARCHED (${searched.length}) ---`,
      'These sources were asked about this request. What each one held is',
      'stated, so an empty result is never mistaken for a source that was',
      'never reached.',
      ...searched.map((s) =>
        `* ${s.source || s.provider || 'unknown'} - ${searchedHolding(s)}`),
    );
  }
  if (degraded.length) {
    lines.push(
      '',
      `--- SOURCES THAT DID NOT ANSWER (${degraded.length}) ---`,
      'These sources were asked and could not answer, so this result is',
      'PARTIAL. Nothing was silently substituted for them.',
      ...degraded.map(
        (d) =>
          `* ${d.provider || 'unknown'}${d.reason ? ` (${d.reason})` : ''}`,
      ),
    );
  }
  return lines;
}

/**
 * The synthetic-data notice. It is repeated on every tool that carries
 * figures, because the notice is a product promise, not a footer.
 */
const DATA_NOTICE = [
  '',
  'SYNTHETIC DEMONSTRATION DATA. Every price, quote, lead time and availability',
  'below comes from the bundled demonstration dataset. It is NOT real market data,',
  'NOT a real quote, and NOT a real booking. Never present these figures as live.',
].join('\n');

/**
 * The no-execution notice. This is the product's central safety claim, so it
 * travels with every result that could be acted on.
 */
const NO_EXECUTION_NOTICE = [
  '',
  'NO EXECUTION: nothing here has been booked, paid for, ordered, sent or signed.',
  'The Concierge prepares drafts and raises approval requests. Only the owner acts',
  'on them, outside this product.',
].join('\n');

/* ------------------------------------------------------------------ *
 * The Concierge
 * ------------------------------------------------------------------ */

server.tool(
  'concierge_ask',
  'The Agent Concierge. Give it a request in the user\'s own words and it returns ONE combined result. It understands the intent, discovers specialist agents BY CAPABILITY (not by hard-coded names), delegates the pieces to them, negotiates prices, lead times and availability, and synthesises one answer with the estimated total cost, the recommended options, anything still missing, and any approval requests it raised. Use this for any request the user makes: travel ("I want to spend two weeks in Cameroon in August"), personal admin ("renew my passport"), shopping ("compare prices for a laptop"), research, or business ("prepare our marketing campaign and get supplier quotes for office furniture"). A request naming two pieces of work is split and both are coordinated. IMPORTANT: the Concierge does NOT book, pay, order, send or sign - it prepares drafts and asks the owner for approval. ALL figures are synthetic demonstration data.',
  {
    request: z
      .string()
      .min(2)
      .optional()
      .describe(
        'The request in the user\'s own words, e.g. "I want to spend two weeks in Cameroon in August. Help me organise everything."',
      ),
    text: z
      .string()
      .min(2)
      .optional()
      .describe(
        'Alias for `request`. Provide one or the other, not both. "request" ' +
        'is the preferred name.',
      ),
    mode: z
      .enum(['personal', 'business'])
      .optional()
      .describe(
        'Which workspace the request belongs to. "personal" (default) for travel, shopping, education, research and personal administration; "business" for operations, marketing, procurement, finance, sales and business administration. The Concierge detects this from the request too, so pass it only when the user has made the workspace explicit.',
      ),
  },
  async ({ request, text: textArg, mode }) => {
    // "request" is the preferred name; "text" is an accepted alias. One of
    // them must be present, and the error says which.
    const userText = (request ?? textArg ?? '').trim();
    if (!userText) {
      throw new Error(
        'concierge_ask needs the user\'s request. Provide it as "request" ' +
        '(or "text"): e.g. "I want to spend two weeks in Cameroon in August."',
      );
    }
    let r;
    try {
      r = await apiPost('/api/concierge/ask', { text: userText, mode: mode || 'personal' });
    } catch (err) {
      if (err.status) {
        // The API answered and refused the request. That is not the same
        // thing as the API being unreachable, and the two must not be
        // reported as the same thing.
        return text(
          [
            `Request : ${userText}`,
            `The Concierge could not complete this request: ${err.message}`,
          ].join('\n'),
        );
      }
      throw err;
    }
    if (r.error) {
      return text(
        [
          `Request : ${userText}`,
          `The Concierge could not start: ${r.error}.`,
          r.message ?? '',
          r.intent ? `Detected intent: ${r.intent.intent} (${r.intent.mode})` : '',
        ]
          .filter(Boolean)
          .join('\n'),
      );
    }

    const lines = [
      `Request : ${request}`,
      `Workspace : ${r.intent?.mode ?? mode ?? 'personal'}`,
      `Understood as : ${r.intent?.label ?? r.intent?.intent ?? 'general'} (confidence: ${r.intent?.confidence ?? 'n/a'})`,
      `Project : ${r.project?.title ?? '(unnamed)'} [${r.project?.status ?? '?'}]`,
      '',
      '--- WHAT THE CONCIERGE DID ---',
      ...(r.sections ?? []).map((s) => {
        const head = `* ${s.agent_name} (${s.agent_id}, ${s.agent_source ?? 'internal'}): ${s.summary ?? ''}`;
        const opts = (s.options ?? [])
          .map(
            (o) =>
              `    - ${o.label ?? '?'} | ${gbp(o.price)} | ${o.lead_time ?? 'lead time n/a'} | ${o.available ? 'available' : 'NOT available'}${o.note ? ' | ' + o.note : ''}`,
          )
          .join('\n');
        return opts ? `${head}\n${opts}` : head;
      }),
    ];

    const quotes = r.quotes ?? [];
    if (quotes.length) {
      lines.push('', `--- NEGOTIATED (${quotes.length} quote(s)) ---`);
      lines.push(
        table(
          ['Agent', 'Item', 'Price', 'Lead time', 'Currency', 'Kind of money'],
          quotes.map((q) => [
            q.agent_id,
            q.item || '-',
            gbp(q.price),
            q.delivery_estimate ?? '-',
            q.currency ?? 'GBP',
            q.quote_type || 'plan_estimate',
          ]),
        ),
      );
    }

    // Three kinds of money, three separate lines. The MCP server MAPS the
    // API's canonical pricing block and never computes a price of its own
    // and never folds the subscription into a fee.
    const pricing = r.pricing;
    if (pricing) {
      const sub = pricing.subscription ?? {};
      const est = pricing.plan_estimate ?? {};
      const fees = pricing.agent_fees ?? {};
      // Is the subscription being charged? During the launch it is not,
      // so the amount is not a bill and a period beside it would mislead.
      const subCharged = sub.charged !== false;
      const cycle = subCharged
        ? (sub.billing_interval === 'year' ? '/year' : '/month')
        : '';
      lines.push(
        '',
        '--- COST ---',
        `Subscription plan        : ${gbp(sub.amount)}${cycle} ${sub.currency ?? 'GBP'}` +
          `${sub.label ? ` (${sub.label})` : ''}` +
          `${subCharged ? '' : ' - not charged during the launch'}`,
        '  Routine use of the core specialist panel is included in the subscription plan.',
        `One-off estimate    : ${gbp(est.total)} ${est.currency ?? 'GBP'}` +
          ' (estimate of what the plan itself will cost, not a charge)',
        `Premium fees        : ${gbp(fees.total)} ${fees.currency ?? 'GBP'}`,
      );
      for (const item of fees.items ?? []) {
        lines.push(
          `  - ${item.item ?? item.agent_id ?? 'premium fee'} : ${gbp(item.amount)} ${item.currency ?? 'GBP'}`,
        );
      }
    } else {
      lines.push(
        '',
        '--- COST ---',
        `Estimated plan cost : ${gbp(r.totals?.quoted_total)} ${r.totals?.currency ?? 'GBP'}`,
        `Agent fees          : ${gbp(r.totals?.agent_fees)} ${r.totals?.currency ?? 'GBP'}`,
      );
    }

    const missing = (r.sections ?? [])
      .flatMap((s) => (s.missing ?? []).map((m) => `${s.agent_name}: ${m}`))
      .filter(Boolean);
    if (missing.length) {
      lines.push('', '--- STILL MISSING ---', ...missing.map((m) => `* ${m}`));
    }

    const approvals = r.approvals ?? [];
    if (approvals.length) {
      lines.push(
        '',
        `--- AWAITING THE OWNER (${approvals.length}) ---`,
        ...approvals.map(
          (a) => `* ${a.subject ?? a.action_class} | ${gbp(a.amount)} | ${a.action_class} | id ${a.id}`,
        ),
        'Use concierge_approvals to list these and concierge_decide to record the owner\'s decision.',
      );
    }

    const discovered = r.discovered_agents ?? [];
    if (discovered.length) {
      lines.push(
        '',
        '--- AGENTS DISCOVERED ---',
        ...discovered.map(
          (a) => `* ${a.name ?? a.id} (${a.id}) | ${a.source} | match ${a.match_score ?? '-'}${a.authorised ? '' : ' | NOT AUTHORISED'}`,
        ),
      );
    }

    lines.push(...liveEvidenceLines(r));
    if ((r.live_findings ?? []).length) {
      lines.push(LIVE_NOTICE);
    }

    lines.push('', NO_EXECUTION_NOTICE, DATA_NOTICE);
    return text(lines.join('\n'));
  },
);

/* ------------------------------------------------------------------ *
 * Control centre
 * ------------------------------------------------------------------ */

server.tool(
  'concierge_control_centre',
  'Read-only: the user\'s agent control centre - active projects, agents working, approvals awaiting the owner, tasks completed, and the workspace permission level. Use this for "what are you working on?", "what needs my approval?" and "how much have you done?".',
  {
    mode: z
      .enum(['personal', 'business'])
      .optional()
      .describe('Limit to one workspace. Omit for both.'),
  },
  async ({ mode }) => {
    const d = await apiGet('/api/control-centre', mode ? { mode } : {});
    const body = [
      'Agent control centre',
      `Active projects    : ${d.active_projects}`,
      `Agents working    : ${d.agents_working}`,
      `Awaiting approval : ${d.awaiting_approval}`,
      `Tasks completed   : ${d.tasks_completed}`,
      `Permission level  : ${d.permission_level}`,
      '',
      '--- TOTALS ---',
      `Projects ever        : ${d.totals?.projects ?? 0}`,
      `Tasks ever           : ${d.totals?.tasks ?? 0}`,
      `Agents registered    : ${d.totals?.agents_registered ?? 0}`,
      `Approvals decided    : ${d.totals?.approvals_decided ?? 0}`,
    ];

    const pending = d.pending ?? [];
    if (pending.length) {
      body.push(
        '',
        `--- AWAITING THE OWNER (${pending.length}) ---`,
        table(
          ['Subject', 'Action class', 'Amount', 'Status'],
          pending.map((p) => [p.subject, p.action_class, gbp(p.amount), p.status]),
        ),
      );
    }

    const recent = d.recent_decisions ?? [];
    if (recent.length) {
      body.push(
        '',
        '--- RECENT DECISIONS ---',
        table(
          ['Subject', 'Status', 'Amount', 'Decided by'],
          recent.map((p) => [p.subject, p.status, gbp(p.amount), p.decided_by ?? '-']),
        ),
      );
    }

    body.push('', NO_EXECUTION_NOTICE, DATA_NOTICE);
    return text(body.join('\n'));
  },
);

/* ------------------------------------------------------------------ *
 * Approvals
 * ------------------------------------------------------------------ */

server.tool(
  'concierge_approvals',
  'Read-only: the approval requests the Concierge has raised - each one a proposed action (a booking, an order, an email, a signed document) that the Concierge has prepared but NOT carried out. Use this for "what is waiting for me?" and "what did you prepare for me?".',
  {
    mode: z
      .enum(['personal', 'business'])
      .optional()
      .describe('Limit to one workspace. Omit for both.'),
    status: z
      .enum(['pending', 'approved', 'declined'])
      .optional()
      .describe('Filter by status. Omit for all.'),
  },
  async ({ mode, status }) => {
    const params = {};
    if (mode) params.mode = mode;
    if (status) params.status = status;
    const d = await apiGet('/api/approvals', params);
    const rows = d.approvals ?? [];
    const body = [
      'Approval requests',
      `${rows.length} request(s). ${d.pending ?? 0} pending.`,
      '',
      table(
        ['Id', 'Subject', 'Action class', 'Amount', 'Status', 'Requested'],
        rows.map((a) => [
          a.id,
          a.subject ?? '-',
          a.action_class,
          gbp(a.amount),
          a.status,
          a.requested_at ?? '-',
        ]),
      ),
      '',
      'Each row is a PREPARED proposal awaiting the owner. Nothing has been done.',
      NO_EXECUTION_NOTICE,
      DATA_NOTICE,
    ];
    return text(body.join('\n'));
  },
);

server.tool(
  'concierge_decide',
  'Record the OWNER\'S decision on an approval request: "approved" or "declined". This is the only write tool here, and it records the human\'s decision - it does NOT execute the action. Approving a request tells the Concierge the owner accepts the proposal; the owner then books, pays, sends or signs themselves, outside this product. Always confirm the decision with the user before calling this.',
  {
    approval_id: z.string().min(1).describe('The id of the approval request.'),
    decision: z
      .enum(['approve', 'approved', 'accept', 'yes', 'reject', 'rejected',
        'decline', 'declined', 'no', 'deny'])
      .describe(
        'The owner\'s decision. "approve"/"approved" accepts the proposal; ' +
        '"reject"/"rejected"/"decline"/"declined" refuses it. Both the ' +
        'imperative and past-tense spellings are accepted because a ' +
        'language model writes the past tense more often than the imperative.',
      ),
    note: z
      .string()
      .optional()
      .describe('Optional note from the owner, stored with the decision.'),
    decided_by: z
      .string()
      .optional()
      .describe('Who decided. Defaults to "owner".'),
  },
  async ({ approval_id, decision, note, decided_by }) => {
    const r = await apiPost('/api/approvals/decide', {
      approval_id,
      decision,
      note: note ?? '',
      decided_by: decided_by ?? 'owner',
    });
    const a = r.approval ?? {};
    const body = [
      `Approval ${a.id ?? approval_id}: ${a.status ?? decision}`,
      `Subject : ${a.subject ?? '-'}`,
      `Action  : ${a.action_class ?? '-'}`,
      `Amount  : ${gbp(a.amount)}`,
      a.decision_note ? `Note    : ${a.decision_note}` : '',
      '',
      NO_EXECUTION_NOTICE,
      DATA_NOTICE,
    ]
      .filter(Boolean)
      .join('\n');
    return text(body);
  },
);

/* ------------------------------------------------------------------ *
 * Feedback
 *
 * The user rates an answer. The rating is what the learning loop
 * learns from, so it is recorded against the agent that answered and
 * (when the API gave one) the request that produced it.
 *
 * This tool records an opinion. It does not book, pay, send or sign.
 * ------------------------------------------------------------------ */

server.tool(
  'concierge_feedback',
  'Record the user\'s rating (1-5) of a Concierge answer, with an optional comment. Use this when the user says whether an answer was useful, asks to leave feedback, or when the user rates a previous result. The rating is attached to the agent that answered so the product can learn which specialists help. This records an opinion only - it executes nothing.',
  {
    agent_id: z
      .string()
      .min(1)
      .describe('The id of the agent that produced the answer being rated.'),
    rating: z
      .number()
      .int()
      .min(1)
      .max(5)
      .describe('The rating: 1 = not useful, 5 = exactly what was needed.'),
    comment: z
      .string()
      .optional()
      .describe('Optional free-text comment from the user.'),
    request_id: z
      .string()
      .optional()
      .describe('Optional id of the request the answer came from.'),
    mode: z
      .enum(['personal', 'business'])
      .optional()
      .describe('Which workspace the rated answer belonged to. "personal" (default) or "business".'),
  },
  async ({ agent_id, rating, comment, request_id, mode }) => {
    const body = { agent_id, rating };
    if (comment) body.comment = comment;
    if (request_id) body.request_id = request_id;
    if (mode) body.mode = mode;

    let r;
    try {
      r = await apiPost('/api/feedback', body);
    } catch (err) {
      if (err.status) {
        // The API answered and refused the rating (a bad rating, most
        // likely). Report it as the refusal it is.
        return text(
          [
            `Feedback was not accepted: ${err.message}`,
            `Agent : ${agent_id}`,
            `Rating: ${rating}`,
          ].join('\n'),
        );
      }
      throw err;
    }

    const out = [
      `Feedback recorded: ${r.feedback_id ?? '(no id returned)'}`,
      `Agent     : ${agent_id}`,
      `Rating    : ${rating}`,
      r.accepted === false ? 'Accepted  : NO - the API did not accept it.' : 'Accepted  : yes',
      request_id ? `Request   : ${request_id}` : '',
      '',
      'The rating is stored for the learning loop. Nothing was executed.',
    ]
      .filter(Boolean)
      .join('\n');
    return text(out);
  },
);

/* ------------------------------------------------------------------ *
 * Learning
 *
 * How the product is doing on its own answers: the loop that runs in
 * the background, and the per-agent score and sample count it has
 * learned from the ratings the user gave.
 * ------------------------------------------------------------------ */

server.tool(
  'concierge_learning',
  'Read-only: how the Concierge is learning from the ratings users have given. Returns the background learning loop status (running, last run, number of runs, number of revisions) and, per agent, the score, the number of samples behind it and the current revision. Use this for "how is the Concierge doing?", "which agents are performing best?" or "what has the system learned?".',
  {
    mode: z
      .enum(['personal', 'business'])
      .optional()
      .describe(
        'Which workspace to report on. Accepted for symmetry with the ' +
          'other tools; the API scopes the answer to the calling account.',
      ),
  },
  async ({ mode }) => {
    // No mode is sent on the wire: the API scopes the answer to the
    // calling account, and sending a mode the account does not hold
    // would be refused.
    const d = await apiGet('/api/learning');
    const loop = d.loop ?? {};
    const agents = d.agents ?? [];
    const revisions = d.revisions ?? [];
    const pending = d.pending ?? [];
    const pendingNotice = d.pending_notice;

    const body = [
      'Learning loop',
      `Status      : ${loop.running ? 'running' : 'stopped'}`,
      `Last run    : ${loop.last_run_at ?? 'never'}`,
      `Runs        : ${loop.runs ?? 0}`,
      `Revisions   : ${loop.revisions ?? 0}`,
      loop.interval_s !== undefined ? `Interval    : ${loop.interval_s}s` : '',
      '',
      '--- PER-AGENT SCORE ---',
      // The column headings are printed even when there are no rows, so a
      // reader can see what the panel reports. A heading that only appears
      // once there is something to show makes an empty panel look like a
      // panel that reports nothing at all.
      table(
        ['Agent', 'Mode', 'Score', 'Samples', 'Revision', 'Updated'],
        agents.map((a) => [
          a.agent_id,
          a.mode ?? '-',
          a.score ?? '-',
          a.samples ?? 0,
          a.revision ?? '-',
          a.updated_at ?? '-',
        ]),
        agents.length ? null : '(no rating has reached the scoring threshold yet)',
      ),
      // Ratings that HAVE been given but do not count yet. Saying "no
      // feedback" here would be false: the user rated an answer.
      ...(pending.length
        ? [
            '',
            '--- RECORDED, NOT COUNTED YET ---',
            table(
              ['Agent', 'Mode', 'Ratings', 'Average', 'Needed'],
              pending.map((a) => [
                a.agent_id,
                a.mode ?? '-',
                a.samples ?? 0,
                a.average_rating ?? '-',
                a.needed ?? '-',
              ]),
            ),
            pendingNotice ||
              'A score needs more than one rating before it can change any ranking.',
          ]
        : []),
      '',
      '--- REVISIONS ---',
      revisions.length
        ? revisions
            .map(
              (r) =>
                `* ${r.agent_id} revision ${r.revision} | ${r.created_at ?? '-'} | ${r.note ?? ''}`,
            )
            .join('\n')
        : 'No revisions yet.',
    ];
    return text(body.filter((l) => l !== undefined).join('\n'));
  },
);

/* ------------------------------------------------------------------ *
 * Transport
 * ------------------------------------------------------------------ */

async function main() {
  const transport = new StdioServerTransport();
  await server.connect(transport);
  process.stderr.write(`agent-concierge MCP server ready (api ${API_BASE})\n`);
}

main().catch((err) => {
  process.stderr.write(`agent-concierge MCP server failed: ${err?.stack || err}\n`);
  process.exit(1);
});

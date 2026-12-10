/*
 * Agent Concierge - renderer.
 *
 * The page is the Concierge's front door in Mosaic. It talks to the local
 * API over loopback; every rule (intent routing, discovery, the permission
 * gate, selective disclosure) lives in the service, not here. This file
 * presents the results and collects the owner's decisions.
 *
 * Two things this file is careful about:
 *
 *  - The workspace (personal / business) is explicit in the UI and is sent
 *    with every call, because the two workspaces never mix and the user
 *    must be able to see which one they are looking at.
 *
 *  - An approval decision is the OWNER's, not the page's. The buttons post
 *    the owner's choice to the API, and the API records it. Nothing in this
 *    file performs an approved action - there is nothing here that can.
 */
(function () {
  'use strict';

  var CFG = window.AC_ADDON_CONFIG || {};
  var BASE = String(CFG.apiBaseUrl || 'http://127.0.0.1:8810').replace(/\/+$/, '');

  var state = {
    mode: 'personal',
    tab: 'ask',
    lastResult: null,
    levels: {},
  };

  /* ---------------------------------------------------------------- *
   * DOM helpers
   * ---------------------------------------------------------------- */
  function $(id) { return document.getElementById(id); }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }

  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  function money(n) {
    if (n === null || n === undefined || n === '') return '-';
    return '£' + Number(n).toFixed(2);
  }

  // Three kinds of money, three separate lines.
  //
  // The renderer MAPS the API's canonical pricing block; it never
  // computes a price of its own and never merges the subscription into
  // a fee. The flat `totals` view is only used when the API sent no
  // pricing block at all.
  function renderPricing(pricing, totals) {
    var wrap = el('div', 'pricing-block');

    if (!pricing) {
      totals = totals || {};
      var fallback = el('div', 'totals');
      fallback.appendChild(el('span', null,
        'Estimated plan cost  ·  agent fees ' + money(totals.agent_fees)));
      fallback.appendChild(el('strong', null, money(totals.quoted_total)));
      wrap.appendChild(fallback);
      return wrap;
    }

    var sub = pricing.subscription || {};
    var est = pricing.plan_estimate || {};
    var fees = pricing.agent_fees || {};

    // Is the subscription being charged? During the launch it is not, so
    // the amount is not a bill and a period beside it would mislead.
    var subCharged = sub.charged !== false;
    var cycle = subCharged
      ? (sub.billing_interval === 'year' ? '/year' : '/month')
      : '';
    var subRow = el('div', 'pricing-row subscription');
    subRow.appendChild(el('span', null,
      'Subscription plan' + (sub.label ? ' · ' + sub.label : '')));
    subRow.appendChild(el('strong', null, money(sub.amount) + cycle));
    wrap.appendChild(subRow);
    wrap.appendChild(el('div', 'pricing-row note',
      'Routine use of the core specialist panel is included in the subscription plan.'));
    if (!subCharged) {
      wrap.appendChild(el('div', 'pricing-row note launch',
        sub.note || 'No payment is taken during the launch.'));
    }

    var estRow = el('div', 'pricing-row');
    estRow.appendChild(el('span', null, 'One-off plan estimate'));
    estRow.appendChild(el('strong', null, money(est.total)));
    wrap.appendChild(estRow);

    var feeRow = el('div', 'pricing-row premium');
    feeRow.appendChild(el('span', null, 'Premium specialist fees'));
    feeRow.appendChild(el('strong', null, money(fees.total)));
    wrap.appendChild(feeRow);

    (fees.items || []).forEach(function (item) {
      var row = el('div', 'pricing-row item');
      row.appendChild(el('span', null, item.item || item.agent_id || ''));
      row.appendChild(el('span', null, money(item.amount)));
      wrap.appendChild(row);
    });

    return wrap;
  }

  function when(iso) {
    if (!iso) return '-';
    // The API speaks UTC ISO strings. Render them as-is with the timezone
    // stated, rather than silently converting to the viewer's local zone -
    // a silent conversion makes two records look out of order.
    return String(iso).replace('T', ' ').replace(/\+.*$/, '') + ' UTC';
  }

  function banner(message, kind) {
    var b = $('banner');
    clear(b);
    if (!message) { b.classList.add('hidden'); return; }
    b.className = 'banner ' + (kind || 'info');
    b.textContent = message;
  }

  /* ---------------------------------------------------------------- *
   * API
   * ---------------------------------------------------------------- */
  async function api(path, options) {
    var opts = options || {};
    var url = BASE + path;
    if (opts.params) {
      var q = new URLSearchParams(opts.params).toString();
      if (q) url += '?' + q;
    }
    var init = { method: opts.method || 'GET', headers: { Accept: 'application/json' } };
    if (opts.body) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    var res = await fetch(url, init);
    var raw = await res.text();
    var data = null;
    try { data = raw ? JSON.parse(raw) : null; } catch (e) { data = { error: raw }; }
    if (!res.ok) {
      // The API ANSWERED, so this is an application-level refusal and
      // not a connectivity failure. The status and the payload travel
      // with the error so the caller can tell the two apart.
      var msg = (data && (data.message || data.error)) || ('HTTP ' + res.status);
      var err = new Error(msg);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  async function setApiState(ok, detail) {
    var p = $('api-state');
    p.className = 'pill ' + (ok ? 'pill-ok' : 'pill-bad');
    p.textContent = ok ? 'local API' : 'API unreachable';
    p.title = detail || '';
  }

  /* ---------------------------------------------------------------- *
   * Ask
   * ---------------------------------------------------------------- */
  async function ask(text) {
    banner('Working - the Concierge is coordinating the specialists...', 'info');
    $('ask-answer').innerHTML = '';
    var out;
    try {
      out = await api('/api/concierge/ask', {
        method: 'POST',
        body: { text: text, mode: state.mode, source: 'addon' },
      });
    } catch (err) {
      if (err.status) {
        // The API answered - it refused the request, it did not go away.
        banner('The Concierge could not complete that request: ' + err.message, 'warn');
        setApiState(true, 'HTTP ' + err.status);
        return;
      }
      banner('The Concierge could not be reached: ' + err.message, 'bad');
      setApiState(false, err.message);
      return;
    }
    if (out && out.error) {
      banner('The Concierge could not start: ' + (out.message || out.error), 'warn');
      return;
    }
    state.lastResult = out;
    renderResult(out);
    renderFeedback(out);
    renderPlan(out);
    banner('', null);
    loadControlCentre();
    loadProjects();
    maybePollResearch(out);
  }

  /* ---------------------------------------------------------------- *
   * Feedback
   *
   * A small rating strip under the answer. The rating is posted with
   * the agent that answered, so the learning loop knows WHICH agent
   * was useful. The buttons are disabled once a rating is accepted.
   * ---------------------------------------------------------------- */

  function answerAgentId(r) {
    var sections = (r && r.sections) || [];
    for (var i = 0; i < sections.length; i++) {
      if (sections[i] && sections[i].agent_id) return sections[i].agent_id;
    }
    if (r && r.agent_id) return r.agent_id;
    return '';
  }

  function renderFeedback(r) {
    var box = $('ask-answer');
    if (!box) return;

    var agentId = answerAgentId(r);
    var requestId = (r && r.request_id) || '';
    var chosen = 0;

    var wrap = el('div', 'card inline feedback');
    wrap.id = 'feedback-box';
    wrap.appendChild(el('span', 'muted', 'Was this useful?'));

    var buttons = el('span', 'fb-buttons');
    var ratingButtons = [];
    for (var i = 1; i <= 5; i++) {
      (function (n) {
        var b = el('button', 'btn fb-rate', String(n));
        b.type = 'button';
        b.setAttribute('data-rating', String(n));
        b.addEventListener('click', function () {
          if (chosen) return;
          chosen = n;
          postRating(n, '');
        });
        ratingButtons.push(b);
        buttons.appendChild(b);
      })(i);
    }
    wrap.appendChild(buttons);

    var stateLine = el('span', 'muted fb-state');
    stateLine.id = 'fb-state';
    wrap.appendChild(stateLine);

    var comment = el('div', 'fb-comment hidden');
    comment.id = 'fb-comment';
    var input = el('input');
    input.type = 'text';
    input.id = 'fb-comment-text';
    input.maxLength = 500;
    input.placeholder = 'Optional: what was wrong or missing?';
    comment.appendChild(input);
    var send = el('button', 'btn', 'Send');
    send.type = 'button';
    send.id = 'fb-comment-send';
    send.addEventListener('click', function () {
      var text = (input.value || '').trim();
      if (!text) {
        banner('Write a comment first, or leave it out.', 'warn');
        return;
      }
      postRating(chosen, text);
    });
    comment.appendChild(send);
    wrap.appendChild(comment);

    function postRating(rating, commentText) {
      if (!rating) return;
      var body = { rating: rating, mode: state.mode };
      if (agentId) body.agent_id = agentId;
      if (requestId) body.request_id = requestId;
      if (commentText) body.comment = commentText;
      api('/api/feedback', { method: 'POST', body: body })
        .then(function (data) {
          if (data && data.accepted === false) {
            throw new Error('The feedback was not accepted.');
          }
          ratingButtons.forEach(function (b) {
            b.disabled = true;
            b.classList.add('is-chosen');
          });
          stateLine.textContent = commentText
            ? 'Thanks - your comment was recorded.'
            : 'Thanks - rating recorded.';
          if (!commentText) {
            comment.classList.remove('hidden');
          } else {
            input.value = '';
            input.disabled = true;
            send.disabled = true;
          }
          banner('Thanks - your rating was recorded.', 'info');
        })
        .catch(function (err) {
          banner('The rating was not recorded: ' + err.message, 'bad');
        });
    }

    box.appendChild(wrap);
  }

  /* ---------------------------------------------------------------- *
   * Research polling
   *
   * A local model may still be working on the research for a request.
   * The answer is already on screen; this only adds a supplementary
   * block when the local model finishes. If it never becomes ready, the
   * deterministic answer stands on its own.
   * ---------------------------------------------------------------- */

  var researchTimer = null;

  function stopResearch() {
    if (researchTimer) {
      window.clearTimeout(researchTimer);
      researchTimer = null;
    }
  }

  function maybePollResearch(r) {
    stopResearch();
    var research = r && r.research;
    if (!research || research.status !== 'pending') return;
    var requestId = r.request_id;
    if (!requestId) return;
    var attempts = 0;
    var MAX_ATTEMPTS = 40;

    function poll() {
      attempts += 1;
      api('/api/research', { params: { request_id: requestId } })
        .then(function (data) {
          if (!data) return;
          if (data.status === 'ready') {
            stopResearch();
            renderResearch(data);
            return;
          }
          if (data.status === 'unavailable') {
            stopResearch();
            return;
          }
          if (attempts >= MAX_ATTEMPTS) {
            stopResearch();
            return;
          }
          researchTimer = window.setTimeout(poll, 2000);
        })
        .catch(function () {
          // A failed poll is not a failed answer. Stop quietly.
          stopResearch();
        });
    }
    researchTimer = window.setTimeout(poll, 2000);
  }

  function renderResearch(data) {
    var box = $('ask-answer');
    if (!box) return;
    var old = document.getElementById('research-box');
    if (old && old.parentNode) old.parentNode.removeChild(old);

    var block = el('div', 'card inline');
    block.id = 'research-box';
    block.appendChild(el('h3', null, 'Local model research'));
    // Two facts, both of them published. The note was WRITTEN locally,
    // and what it writes about is the demonstration dataset. Showing only
    // the first would let a reader take a sample price for a real one.
    block.appendChild(el('p', 'muted',
      'Written by a local model on this machine. It is supplementary to the '
      + 'answer above, not a source of quotes.'));
    if (data.demo_notice) {
      block.appendChild(el('p', 'notice notice-demo', data.demo_notice));
    }
    block.appendChild(el('div', 'summary', data.text || ''));
    if (data.model) block.appendChild(el('p', 'muted', 'Model: ' + data.model));
    box.appendChild(block);
  }

  // The currency symbol for a code. The pricing cards use the symbol, so
  // the node catalogue must use the same one or the panel contradicts
  // itself.
  function currencySymbol(code) {
    var known = { GBP: '\u00a3', USD: '$', EUR: '\u20ac' };
    var key = String(code || 'GBP').toUpperCase();
    return known[key] || (code || 'GBP');
  }

  // The LIVE EVIDENCE block.
  //
  // The specialists' own figures are sample values, so the live findings
  // are published separately, each one carrying its own source, its own
  // evidence class and the terms it was found by. A reader can check
  // each one instead of taking the answer on trust.
  // What a searched source HELD, said in words the reader can judge.
  //
  // A source that was asked and held nothing relevant is NOT the same as
  // a source that was never asked, and a source answered from the cache
  // was not asked again either. The status decides the wording, so
  // "no relevant notice in 0 examined" never appears for a source that
  // was never looked at.
  function searchedHolding(s) {
    var held = s.matched || 0;
    var examined = s.examined || 0;
    var status = s.status || 'searched';
    var seen = examined ? ' (out of ' + examined + ' examined)' : '';
    if (status === 'cached') {
      return (held
        ? held + ' relevant notice' + (held === 1 ? '' : 's')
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
        ? held + ' relevant notice' + (held === 1 ? '' : 's')
        : 'no relevant notice') + seen
        + ' before the search was cut short';
    }
    if (held) {
      return held + ' relevant notice' + (held === 1 ? '' : 's');
    }
    if (examined) {
      return 'no relevant notice in ' + examined + ' examined';
    }
    return 'no relevant notice';
  }

  function renderLiveEvidence(r) {
    var findings = r.live_findings || [];
    var degraded = r.live_degraded || [];
    var searched = r.live_searched || [];
    if (!findings.length && !degraded.length && !searched.length) {
      return null;
    }

    var card = el('section', 'card inline live-evidence');
    // A stable handle, so the live verifier can prove WHAT was shown
    // rather than guessing at the layout.
    card.id = 'live-evidence';
    var h = el('h3', null, 'Live evidence');
    h.appendChild(el('span', 'tag', r.live_basis || 'live'));
    card.appendChild(h);

    if (r.live_partial) {
      card.appendChild(el('p', 'notice',
        'PARTIAL: some sources did not answer, so this result is '
        + 'incomplete. Nothing was silently substituted for them.'));
    }

    findings.forEach(function (f) {
      var row = el('div', 'finding');
      // A MARKET quote is a live fact about a LISTED INSTRUMENT, and it
      // is labelled as one so it can never be read as a supplier quote
      // for the thing being bought.
      var label = el('span', 'finding-label',
        f.kind === 'market_quote'
          ? 'MARKET \u2014 a listed instrument, not a supplier quote'
          : (f.evidence === 'live' ? 'LIVE' : 'CONTEXT'));
      row.appendChild(label);
      var title = el('span', 'finding-value', f.title || f.source || '');
      row.appendChild(title);
      if (f.value) {
        row.appendChild(el('span', 'finding-note', String(f.value)));
      }
      card.appendChild(row);

      if (f.detail) {
        card.appendChild(el('p', 'muted', String(f.detail).slice(0, 400)));
      }
      if (f.matched_terms && f.matched_terms.length) {
        card.appendChild(el('p', 'muted',
          'Matched: ' + f.matched_terms.join(', ')));
      }
      if (f.matches_product === false) {
        // A notice that named only the PLACE is real published
        // activity, but it is not about the product that was asked for.
        card.appendChild(el('p', 'muted match-place-only',
          'Matches the place you named, not the product - published '
          + 'activity there, not a source for what you asked for.'));
      }
      if (f.source) {
        card.appendChild(el('p', 'muted', 'Source: ' + f.source));
      }
      if (f.url) {
        var link = el('p', 'muted');
        var a = document.createElement('a');
        a.href = f.url;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = f.url;
        link.appendChild(a);
        card.appendChild(link);
      }
      if (f.retrieved_at) {
        card.appendChild(el('p', 'muted', 'Retrieved ' + f.retrieved_at));
      }
    });

    if (searched.length) {
      // What was SEARCHED, and what it held. A source that was asked and
      // held nothing relevant says so, so a reader can tell "nothing was
      // published about that" from "we never looked".
      card.appendChild(el('h3', null, 'Sources that were searched'));
      searched.forEach(function (s) {
        card.appendChild(el('p', 'muted',
          (s.source || s.provider || 'unknown') + ' \u2014 '
          + searchedHolding(s)));
      });
    }

    if (degraded.length) {
      // Honesty about what did NOT answer. A source that failed is named
      // with its reason rather than quietly dropped.
      card.appendChild(el('h3', null, 'Sources that did not answer'));
      degraded.forEach(function (d) {
        card.appendChild(el('p', 'muted',
          (d.provider || 'unknown')
          + (d.reason ? ' (' + d.reason + ')' : '')));
      });
    }
    return card;
  }

  function renderResult(r) {
    var box = $('ask-answer');
    clear(box);

    var head = el('div', 'result-head');
    head.appendChild(el('strong', null,
      'Understood as: ' + (r.intent ? r.intent.label : 'general') +
      ' (' + state.mode + ' workspace)'));
    head.appendChild(el('span', 'muted',
      ' · project ' + (r.project ? r.project.id : '') +
      ' · ' + (r.project ? r.project.status : '')));
    box.appendChild(head);

    var sections = r.sections || [];
    sections.forEach(function (s) {
      var card = el('section', 'card inline');
      var h = el('h3', null, s.agent_name);
      h.appendChild(el('span', 'tag', s.agent_source || 'internal'));
      if (s.status && s.status !== 'done') {
        h.appendChild(el('span', 'tag tag-warn', s.status));
      }
      card.appendChild(h);
      card.appendChild(el('p', 'summary', s.summary || ''));

      (s.findings || []).forEach(function (f) {
        var row = el('div', 'finding');
        row.appendChild(el('span', 'finding-label', f.label));
        row.appendChild(el('span', 'finding-value', f.value));
        if (f.note) row.appendChild(el('span', 'finding-note', f.note));
        card.appendChild(row);
      });

      var opts = s.options || [];
      if (opts.length) {
        var t = el('table', 'opts');
        var head2 = el('tr');
        ['Option', 'Price', 'Lead time', 'Availability', ''].forEach(function (h2) {
          head2.appendChild(el('th', null, h2));
        });
        t.appendChild(head2);
        opts.forEach(function (o) {
          var tr = el('tr');
          tr.appendChild(el('td', null, o.label || ''));
          tr.appendChild(el('td', 'num', money(o.price)));
          tr.appendChild(el('td', null, o.lead_time || '-'));
          tr.appendChild(el('td', o.available ? 'ok' : 'muted',
            o.available ? 'available' : 'not available'));
          tr.appendChild(el('td', 'muted', o.note || ''));
          t.appendChild(tr);
        });
        card.appendChild(t);
      }

      var missing = s.missing || [];
      if (missing.length) {
        var m = el('div', 'missing');
        m.appendChild(el('strong', null, 'Still missing: '));
        m.appendChild(el('span', null, missing.join('; ')));
        card.appendChild(m);
      }

      box.appendChild(card);
    });

    box.appendChild(renderLiveEvidence(r));

    box.appendChild(renderPricing(r.pricing, r.totals));

    var appr = r.approvals || [];
    if (appr.length) {
      var a = el('div', 'notice');
      a.appendChild(el('strong', null,
        appr.length + ' item(s) need your approval before anything happens. '));
      a.appendChild(el('span', null,
        'They are waiting in the Approvals tab. Nothing has been booked, paid for, ordered, sent or signed.'));
      box.appendChild(a);
    }

    // The synthetic-data notice travels WITH the figures. A result panel
    // full of prices and quotes but no notice is the one thing that must
    // not happen here: the owner would read the numbers as real prices.
    if (r.demo_notice) {
      // The API already writes the label into the notice text; adding it
      // again here printed "Demonstration data." twice.
      var d = el('div', 'notice notice-demo');
      d.appendChild(el('span', null, r.demo_notice));
      box.appendChild(d);
    }
  }

  function renderPlan(r) {
    var box = $('ask-plan');
    clear(box);
    var intent = r.intent || {};

    var grid = el('div', 'plan-grid');
    [['Intent', intent.label || intent.intent || '-'],
     ['Mode', intent.mode || '-'],
     ['Confidence', intent.confidence || '-'],
     ['Capabilities', capabilityList(intent.capabilities).join(', ') || '-'],
     ['Permission level', String(r.permission_level === undefined ? '-' : r.permission_level)],
     ['Agents coordinating', String((r.sections || []).length)]].forEach(function (pair) {
      var cell = el('div', 'plan-cell');
      cell.appendChild(el('span', 'plan-label', pair[0]));
      cell.appendChild(el('span', 'plan-value', pair[1]));
      grid.appendChild(cell);
    });
    box.appendChild(grid);

    var disc = r.discovered_agents || [];
    if (disc.length) {
      var list = el('div', 'agents');
      disc.forEach(function (a) {
        var item = el('div', 'agent');
        item.appendChild(el('strong', null, a.name || a.id));
        item.appendChild(el('span', 'muted', ' ' + a.id + ' · ' + a.source));
        if (!a.authorised) {
          item.appendChild(el('span', 'tag tag-warn', 'not authorised'));
        }
        list.appendChild(item);
      });
      box.appendChild(list);
    }
  }

  /* ---------------------------------------------------------------- *
   * Projects
   * ---------------------------------------------------------------- */
  async function loadProjects() {
    var box = $('projects-list');
    try {
      var d = await api('/api/projects', { params: { mode: state.mode } });
      clear(box);
      var list = d.projects || [];
      if (!list.length) {
        box.appendChild(el('p', 'hint', 'No projects in this workspace yet.'));
        return;
      }
      list.forEach(function (p) {
        var item = el('button', 'project');
        item.type = 'button';
        item.appendChild(el('strong', null, p.title));
        item.appendChild(el('span', 'muted', ' · ' + p.status + ' · ' + when(p.updated_at)));
        item.addEventListener('click', function () { showProject(p.id); });
        box.appendChild(item);
      });
    } catch (err) {
      clear(box);
      box.appendChild(el('p', 'hint bad', err.message));
    }
  }

  async function showProject(id) {
    var box = $('project-detail');
    clear(box);
    try {
      var d = await api('/api/projects/' + encodeURIComponent(id));
      box.appendChild(el('h3', null, (d.project || {}).title || id));
      box.appendChild(el('p', 'muted',
        'Intent: ' + (d.project || {}).intent + ' · status: ' + (d.project || {}).status));

      (d.tasks || []).forEach(function (t) {
        var out = t.output || {};
        var card = el('div', 'task');
        card.appendChild(el('strong', null, t.title));
        card.appendChild(el('span', 'muted', ' · ' + t.status + ' · ' + money(t.cost)));
        if (out.summary) card.appendChild(el('p', 'summary', out.summary));
        box.appendChild(card);
      });

      var appr = d.approvals || [];
      if (appr.length) {
        box.appendChild(el('h4', null, 'Approval requests'));
        appr.forEach(function (a) {
          var card = el('div', 'task');
          card.appendChild(el('strong', null, a.subject));
          card.appendChild(el('span', 'muted',
            ' · ' + a.action_class + ' · ' + money(a.amount) + ' · ' + a.status));
          box.appendChild(card);
        });
      }
    } catch (err) {
      box.appendChild(el('p', 'hint bad', err.message));
    }
  }

  /* ---------------------------------------------------------------- *
   * Control centre and approvals
   * ---------------------------------------------------------------- */
  async function loadControlCentre() {
    var kpis = $('kpis');
    try {
      var cc = await api('/api/control-centre', { params: { mode: state.mode } });
      clear(kpis);
      [['Active projects', cc.active_projects],
       ['Agents working', cc.agents_working],
       ['Awaiting approval', cc.awaiting_approval],
       ['Tasks completed', cc.tasks_completed]].forEach(function (pair) {
        var c = el('div', 'kpi');
        c.appendChild(el('span', 'kpi-value', pair[1]));
        c.appendChild(el('span', 'kpi-label', pair[0]));
        kpis.appendChild(c);
      });

      var list = $('approvals-list');
      clear(list);
      var pending = cc.pending || [];
      if (!pending.length) {
        list.appendChild(el('p', 'hint', 'Nothing is waiting for your approval.'));
      } else {
        pending.forEach(function (a) {
          var card = el('div', 'approval');
          card.appendChild(el('strong', null, a.subject));
          card.appendChild(el('span', 'muted',
            ' · ' + a.action_class + ' · ' + money(a.amount) + ' · ' + when(a.requested_at)));
          card.appendChild(el('p', 'muted',
            'The Concierge prepared this. Approving it records your decision - it does not perform the action.'));
          var row = el('div', 'row');
          var approve = el('button', 'btn btn-primary', 'Approve');
          approve.type = 'button';
          approve.addEventListener('click', function () { decide(a.id, 'approve'); });
          var decline = el('button', 'btn', 'Decline');
          decline.type = 'button';
          decline.addEventListener('click', function () { decide(a.id, 'reject'); });
          row.appendChild(approve);
          row.appendChild(decline);
          card.appendChild(row);
          list.appendChild(card);
        });
      }
    } catch (err) {
      clear(kpis);
      kpis.appendChild(el('p', 'hint bad', err.message));
    }
  }

  async function decide(id, decision) {
    try {
      await api('/api/approvals/decide', {
        method: 'POST',
        body: { approval_id: id, decision: decision, decided_by: 'owner' },
      });
      banner('Your decision (' + decision + ') was recorded. '
        + 'The action itself is yours to carry out.', 'info');
      loadControlCentre();
      loadProjects();
    } catch (err) {
      banner('The decision was not recorded: ' + err.message, 'bad');
    }
  }

  /* ---------------------------------------------------------------- *
   * Profile
   * ---------------------------------------------------------------- */
  async function loadProfile() {
    var box = $('profile-body');
    try {
      var p = await api('/api/profile', { params: { mode: state.mode } });
      var reg = await api('/api/agents', { params: { mode: state.mode } });
      clear(box);

      var authorised = p.authorised_agents || [];
      var shares = p.shares || [];
      var fields = p.fields_schema || {};
      var registry = reg.agents || [];

      var grantedFor = function (field, agentId) {
        return shares.some(function (s) {
          return s.field === field && s.agent_id === agentId;
        });
      };

      box.appendChild(el('h3', null, 'Share a field with one specialist'));
      box.appendChild(el('p', 'hint',
        'A specialist receives a profile field only when you have granted it here AND the field '
        + 'is relevant to what that specialist does. Everything else is withheld, and the '
        + 'Concierge tells you what it held back.'));

      var authorisedRegistry = registry.filter(function (a) {
        return authorised.indexOf(a.id) !== -1;
      });
      var shareable = authorisedRegistry.length ? authorisedRegistry : registry;

      if (!shareable.length) {
        box.appendChild(el('p', 'hint', 'No agents are available in this workspace.'));
      } else {
        var t = el('table', 'opts share-table');
        var head = el('tr');
        ['Field', 'Specialist', 'Shared'].forEach(function (h) { head.appendChild(el('th', null, h)); });
        t.appendChild(head);
        var offered = 0;
        Object.keys(fields).forEach(function (field) {
          var spec = fields[field];
          shareable.forEach(function (a) {
            // A field is only meaningful to a specialist whose OWN
            // capabilities overlap the field's capabilities. The server
            // applies the same rule when it builds the disclosure, so
            // offering the pairing here matches what will actually happen.
            var aCaps = capabilityList(a.capabilities);
            var relevant = (spec.capabilities || []).some(function (c) {
              return aCaps.indexOf(c) !== -1;
            });
            if (!relevant) return;
            offered++;
            var tr = el('tr');
            tr.appendChild(el('td', null, spec.label || field));
            tr.appendChild(el('td', null, a.name));
            var td = el('td');
            var on = grantedFor(field, a.id);
            var btn = el('button', 'btn' + (on ? ' btn-primary' : ''), on ? 'Shared' : 'Share');
            btn.type = 'button';
            btn.addEventListener('click', function () {
              share(field, a.id, !on);
            });
            td.appendChild(btn);
            tr.appendChild(td);
            t.appendChild(tr);
          });
        });
        if (!offered) {
          box.appendChild(el('p', 'hint',
            'No profile field is relevant to the agents in this workspace.'));
        } else {
          box.appendChild(t);
        }
      }

      box.appendChild(el('h3', null, 'Authorised agents'));
      box.appendChild(el('p', 'hint',
        'Authorised agents can be discovered for work in this workspace. '
        + 'Authorising an agent does NOT give it your profile - you still share fields one by one above.'));
      var ul = el('div', 'agents');
      registry.forEach(function (a) {
        var item = el('div', 'agent');
        var line = el('div');
        line.appendChild(el('strong', null, a.name));
        line.appendChild(el('span', 'muted', ' · ' + a.id));
        item.appendChild(line);
        var btn = el('button', 'btn' + (authorised.indexOf(a.id) !== -1 ? ' btn-primary' : ''),
          authorised.indexOf(a.id) !== -1 ? 'Authorised' : 'Authorise');
        btn.type = 'button';
        btn.addEventListener('click', function () {
          authorise(a.id, authorised.indexOf(a.id) === -1);
        });
        item.appendChild(btn);
        ul.appendChild(item);
      });
      box.appendChild(ul);
    } catch (err) {
      clear(box);
      box.appendChild(el('p', 'hint bad', err.message));
    }
  }

  async function authorise(agentId, granted) {
    try {
      await api('/api/profile/authorise', {
        method: 'POST',
        body: { agent_id: agentId, authorised: granted, mode: state.mode },
      });
      loadProfile();
    } catch (err) {
      banner('The authorisation change was not saved: ' + err.message, 'bad');
    }
  }

  async function share(field, agentId, granted) {
    try {
      await api('/api/profile/share', {
        method: 'POST',
        body: { field: field, agent_id: agentId, granted: granted, mode: state.mode },
      });
      loadProfile();
    } catch (err) {
      banner('The sharing change was not saved: ' + err.message, 'bad');
    }
  }

  async function loadLevels() {
    var sel = $('level');
    if (sel.options.length) return;
    var meta = await api('/api/meta');
    state.levels = meta.permission_levels || {};
    clear(sel);
    Object.keys(state.levels).forEach(function (k) {
      var o = el('option', null, 'Level ' + k + ' - ' + state.levels[k]);
      o.value = k;
      sel.appendChild(o);
    });
    var help = $('level-help');
    clear(help);
    Object.keys(state.levels).forEach(function (k) {
      var row = el('div', 'level-row');
      row.appendChild(el('span', 'level-num', 'Level ' + k));
      row.appendChild(el('span', null, state.levels[k]));
      help.appendChild(row);
    });
    var p = await api('/api/profile', { params: { mode: state.mode } });
    sel.value = String(p.permission_level);
  }

  async function saveLevel() {
    var lvl = parseInt($('level').value, 10);
    try {
      await api('/api/profile', {
        method: 'POST',
        body: { mode: state.mode, permission_level: lvl },
      });
      banner('Permission level set to ' + lvl + '.', 'info');
      loadProfile();
    } catch (err) {
      banner('The permission level was not saved: ' + err.message, 'bad');
    }
  }

  /* ---------------------------------------------------------------- *
   * Agents
   * ---------------------------------------------------------------- */
  async function loadAgents() {
    var box = $('agents-list');
    try {
      var d = await api('/api/agents', { params: { mode: state.mode } });
      clear(box);
      (d.agents || []).forEach(function (a) {
        var item = el('div', 'agent');
        var line = el('div');
        line.appendChild(el('strong', null, a.name));
        line.appendChild(el('span', 'tag', a.source));
        line.appendChild(el('span', 'muted', ' · ' + a.id));
        item.appendChild(line);
        item.appendChild(el('p', 'muted', a.description));
        item.appendChild(el('p', 'muted',
          'Capabilities: ' + capabilityList(a.capabilities).join(', ')
          + ' · trust ' + (a.trust_score !== undefined ? a.trust_score : '-')
          + ' · ' + (a.lead_time || '')));
        box.appendChild(item);
      });
    } catch (err) {
      clear(box);
      box.appendChild(el('p', 'hint bad', err.message));
    }
  }

  /* ---------------------------------------------------------------- *
   * Node factories
   *
   * The user's own node registry lives in Mosaic, not in this product.
   * So the renderer asks Mosaic for it, strips anything that looks like
   * a credential, and hands the Concierge only the ADDRESSES. What the
   * API then reports about each node (reachable, AIM slots, costs) is
   * the API's own view of the node - never the local registry's.
   *
   * Node-backed work is a paid capability: it is quoted on its own line
   * and gated behind an approval. During the launch nothing is charged,
   * so every account can use it - this section says what is actually
   * true rather than implying otherwise.
   * ---------------------------------------------------------------- */

  /* Any key that looks like a credential is dropped. `id` is the one
     exception: it is an identifier, not a secret. */
  function isCredentialKey(key) {
    if (key === 'id') return false;
    return /licen|secret|token|key/i.test(String(key));
  }

  /* The capability tags of a thing, whatever shape they arrive in.
     The API publishes a LIST; a node may publish a comma-separated
     string. A client that calls .split() on a list throws, and a client
     that calls .join() on a string throws the other way - so both
     shapes are accepted here, in one place. */
  function capabilityList(value) {
    var out = [];
    function push(text) {
      if (typeof text !== 'string') return;
      text = text.trim().toLowerCase();
      if (!text || text.length > 60) return;
      if (out.indexOf(text) === -1) out.push(text);
    }
    if (Array.isArray(value)) {
      value.forEach(function (c) {
        if (typeof c === 'string') push(c);
        else if (c && typeof c === 'object') push(c.name || c.id || c.label || '');
      });
      return out;
    }
    if (typeof value === 'string') {
      value.split(',').forEach(push);
    }
    return out;
  }

  /* A credential that is ASSIGNED in free text is never kept. The WORD
     alone is not enough - a node whose manifest talks about licences or
     tokens is legitimate - so only an assignment is stripped. */
  var CREDENTIAL_ASSIGNMENT = /(api[_-]?key|secret|token|password|credential|private[_-]?key)\s*[:=]\s*\S+/i;

  function sanitiseNode(node) {
    var out = {};
    Object.keys(node || {}).forEach(function (k) {
      if (isCredentialKey(k)) return;
      out[k] = node[k];
    });
    // The registration payload carries the address and the shape of the
    // node - nothing else.
    return {
      id: String(out.id || ''),
      name: String(out.name || out.id || ''),
      apiHost: String(out.apiHost || out.host || ''),
      apiPort: String(out.apiPort || out.port || ''),
      isActive: out.isActive !== false,
      hasAdminPanel: !!out.hasAdminPanel
    };
  }

  /* The AIM metadata a node publishes, reduced to what the Concierge is
     allowed to hold: the slot number, the capability tags, the action
     paths, the label and the cost. Anything credential-shaped is
     dropped - including values that look like a credential whatever
     key they arrived under. */
  function sanitiseAim(aim, index) {
    if (!aim || typeof aim !== 'object') return null;

    /* The MANIFEST. Mosaic 0.1.14 files an AIM's identity, its actions
       and its documentation under `aim.manifest.*`, and the AIM's own
       top level is nearly empty - so the container is kept, normalised
       from INSIDE it rather than by keeping the whole node. The server
       normalises from it too; a sanitiser that drops the container
       leaves a slot with no capabilities, no actions and no label, and
       the node then appears in the list while contributing nothing. */
    var manifest = null;
    var rawManifest = aim.manifest;
    if (rawManifest && typeof rawManifest === 'object' && !Array.isArray(rawManifest)) {
      var man = {};
      if (typeof rawManifest.name === 'string' && rawManifest.name.trim()) {
        man.name = rawManifest.name.trim().slice(0, 160);
      }
      if (typeof rawManifest.short_name === 'string' && rawManifest.short_name.trim()) {
        man.short_name = rawManifest.short_name.trim().slice(0, 160);
      }
      var manCaps = capabilityList(rawManifest.capabilities || rawManifest.tags
                                   || rawManifest.features);
      if (manCaps.length) man.capabilities = manCaps;
      var manEndpoints = [];
      if (Array.isArray(rawManifest.endpoints)) {
        rawManifest.endpoints.forEach(function (ep) {
          if (!ep || typeof ep !== 'object') return;
          var uri = '';
          if (typeof ep.uri === 'string') uri = ep.uri.trim();
          else if (typeof ep.path === 'string') uri = ep.path.trim();
          else if (typeof ep.action === 'string') uri = ep.action.trim();
          if (!uri) return;
          if (CREDENTIAL_ASSIGNMENT.test(uri)) return;
          /* A PATH that is itself named after a secret (a
             `/secret/...` route) is dropped whole, so the manifest the
             Concierge is given never carries it either - not as an
             action and not as a documented endpoint. */
          if (/licen|secret|password|credential|api[_-]?key|bearer/i.test(uri)) return;
          var item = { uri: uri.slice(0, 200) };
          if (Array.isArray(ep.methods)) {
            item.methods = ep.methods.slice(0, 8).map(function (m) {
              return String(m).slice(0, 40);
            });
          } else if (typeof ep.methods === 'string') {
            item.methods = [ep.methods.slice(0, 40)];
          }
          if (typeof ep.documentation === 'string' && ep.documentation.trim()
              && !CREDENTIAL_ASSIGNMENT.test(ep.documentation)) {
            item.documentation = ep.documentation.trim().slice(0, 400);
          }
          manEndpoints.push(item);
        });
      }
      if (manEndpoints.length) man.endpoints = manEndpoints;
      var manCost = sanitiseCost(rawManifest.uri_cost || rawManifest.cost);
      if (manCost) man.uri_cost = manCost;
      if (man.name || man.short_name || man.capabilities || man.endpoints) {
        manifest = man;
      }
    }

    var slot = aim.slot;
    if (typeof slot !== 'number') {
      slot = (typeof aim.index === 'number') ? aim.index : index;
    }
    var label = '';
    if (manifest && manifest.name) {
      label = manifest.name;
    } else if (manifest && manifest.short_name) {
      label = manifest.short_name;
    } else {
      ['name', 'label', 'title', 'description'].some(function (k) {
        if (typeof aim[k] === 'string' && aim[k].trim()) {
          label = aim[k].trim().slice(0, 160);
          return true;
        }
        return false;
      });
    }

    var caps = capabilityList(aim.capabilities);
    if (manifest && manifest.capabilities) {
      manifest.capabilities.forEach(function (c) {
        if (caps.indexOf(c) === -1) caps.push(c);
      });
    }

    // The ACTION paths a slot answers on. They are what a request is
    // matched against, so they are kept - but never a path that looks
    // like a credential.
    var actions = [];
    function addAction(text) {
      if (typeof text !== 'string') return;
      text = text.trim();
      if (!text || text.length > 200) return;
      if (/licen|secret|password|credential|api[_-]?key|bearer/i.test(text)) return;
      if (actions.indexOf(text) === -1) actions.push(text);
    }
    var rawActions = aim.actions || aim.action_paths || aim.endpoints || aim.uri;
    if (Array.isArray(rawActions)) {
      rawActions.forEach(function (a) {
        if (typeof a === 'string') addAction(a);
        else if (a && typeof a === 'object') addAction(a.uri || a.path || a.action);
      });
    } else if (rawActions && typeof rawActions === 'object') {
      Object.keys(rawActions).forEach(function (k) {
        if (/licen|secret|password|credential|api[_-]?key|bearer/i.test(k)) return;
        if (actions.indexOf(k) === -1) actions.push(k.slice(0, 200));
      });
    }
    if (manifest && manifest.endpoints) {
      manifest.endpoints.forEach(function (ep) { addAction(ep.uri); });
    }

    // The COST the node itself advertises. The shape varies, so it is
    // passed through as the node published it and the API reads it.
    var cost = sanitiseCost(aim.uri_cost || aim.cost);
    if (!cost && manifest) cost = manifest.uri_cost;

    var out = { slot: slot, capabilities: caps, actions: actions };
    if (label) out.label = label;
    if (cost) out.uri_cost = cost;
    if (manifest) out.manifest = manifest;
    /* A record that carries ONLY a price is still a record. The slot's
       cost arrives in the node's /info answer, which has no manifest, no
       name and no action paths - so a check that demanded one of those
       would throw away the one fact the node published about it. */
    if (!caps.length && !actions.length && !label && !cost) return null;
    return out;
  }

  /* The COST a node publishes, reduced to amount and currency. */
  function sanitiseCost(rawCost) {
    if (!rawCost || typeof rawCost !== 'object') return null;
    var cost = {};
    Object.keys(rawCost).forEach(function (uri) {
      var entry = rawCost[uri];
      if (!entry || typeof entry !== 'object') return;
      var clean = {};
      Object.keys(entry).forEach(function (cur) {
        var v = entry[cur];
        if (v && typeof v === 'object') {
          var amount = v.fixed;
          if (amount === undefined || amount === null) amount = v.estimated_cost;
          if (typeof amount === 'number') {
            clean[cur] = {
              fixed: amount,
              estimated_cost: v.estimated_cost,
              currency: v.currency
            };
          }
        }
      });
      if (Object.keys(clean).length) cost[uri] = clean;
    });
    return Object.keys(cost).length ? cost : null;
  }

  /* The AIM manifests Mosaic has saved for a node. They live under the
     node's /info answer, and sometimes beside it. Both are read. */
  function aimsFromSaved(saved) {
    if (!saved || typeof saved !== 'object') return [];
    /* A saved-AIM record is ONE node's data: the manifests Mosaic has
       saved for it, and the node's own /info answer. The map that holds
       those records is keyed by licence, and each licence's slots are
       read on their own - so one node's slots never mix with another's,
       and a slot number means the same thing in both lists. */
    function isGroup(value) {
      if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
      if (Array.isArray(value.aims)) return true;
      return !!(value.info && typeof value.info === 'object'
                && value.info.aim && typeof value.info.aim === 'object');
    }
    var groups = [];
    if (isGroup(saved)) groups.push(saved);
    Object.keys(saved).forEach(function (key) {
      if (isGroup(saved[key])) groups.push(saved[key]);
    });
    var out = [];
    groups.forEach(function (record) {
      out = out.concat(slotsFromRecord(record));
    });
    return out;
  }

  /* The slots of ONE saved record. The two lists describe the SAME slots
     from two places: the SAVED manifest carries a slot's identity and
     its actions, and the node's /info answer carries its PRICE. They
     are reconciled by slot number here, so one slot carries its name,
     its actions and its cost together - and a slot with actions but no
     price is KEPT, because a missing price is a missing fact, not a
     missing slot. */
  function slotsFromRecord(record) {
    if (!record || typeof record !== 'object') return [];
    var lists = [];
    function add(list) {
      if (Array.isArray(list)) lists.push(list);
    }
    if (record.info && typeof record.info === 'object') {
      if (record.info.aim && typeof record.info.aim === 'object') {
        add(record.info.aim.aims);
      }
      add(record.info.aims);
    }
    add(record.aims);
    /* The saved manifest list and the /info list describe the SAME slots
       in the SAME order, but only one of them may name its slots. So the
       slot number is worked out ACROSS the lists first: a position any
       list names takes that number, and a position nobody names keeps
       its own position. Each licence's record is reconciled on its own,
       so one node's slots never mix with another's. */
    var slotAt = {};
    lists.forEach(function (list) {
      list.forEach(function (aim, index) {
        if (aim && typeof aim === 'object' && typeof aim.slot === 'number'
            && slotAt[index] === undefined) {
          slotAt[index] = aim.slot;
        }
      });
    });
    var bySlot = {};
    var order = [];
    lists.forEach(function (list) {
      list.forEach(function (aim, index) {
        var clean = sanitiseAim(aim, index);
        if (!clean) return;
        var key = (slotAt[index] !== undefined) ? slotAt[index] : clean.slot;
        clean.slot = key;
        var current = bySlot[key];
        if (!current) {
          bySlot[key] = clean;
          order.push(key);
          return;
        }
        if (!current.label && clean.label) current.label = clean.label;
        clean.capabilities.forEach(function (c) {
          if (current.capabilities.indexOf(c) === -1) current.capabilities.push(c);
        });
        clean.actions.forEach(function (a) {
          if (current.actions.indexOf(a) === -1) current.actions.push(a);
        });
        if (!current.uri_cost && clean.uri_cost) current.uri_cost = clean.uri_cost;
        if (!current.manifest && clean.manifest) current.manifest = clean.manifest;
      });
    });
    var out = [];
    order.forEach(function (key) { out.push(bySlot[key]); });
    return out;
  }

  function mosaicBridge() {
    var api = (typeof window !== 'undefined') ? window.addonAPI : null;
    if (!api || !api.nodes || typeof api.nodes.list !== 'function') return null;
    return api.nodes;
  }

  /* Read the node registry out of Mosaic, together with the AIM
     metadata Mosaic has already saved for each node.

     The licence key is used ONLY as a lookup key inside this function,
     to find the metadata Mosaic filed under it. It is never sent to the
     Concierge and never shown. */
  async function readMosaicRegistry() {
    var bridge = mosaicBridge();
    if (!bridge) return { error: 'no_bridge', nodes: [] };
    var raw;
    try {
      raw = await bridge.list();
    } catch (err) {
      return { error: err.message || String(err), nodes: [] };
    }
    var list = Array.isArray(raw) ? raw : (raw && raw.nodes) || [];
    var saved = {};
    if (typeof bridge.getSavedAims === 'function') {
      try {
        saved = (await bridge.getSavedAims()) || {};
      } catch (err) {
        saved = {};
      }
    }
    var out = [];
    list.forEach(function (node) {
      var descriptor = sanitiseNode(node);
      if (!descriptor.id) return;
      var aims = [];
      var lookup = node.licenseKey || node.licenceKey || node.license || '';
      if (lookup && saved && typeof saved === 'object') {
        aims = aimsFromSaved(saved[lookup]);
      }
      descriptor.aims = aims;
      out.push(descriptor);
    });
    return { error: null, nodes: out };
  }

  function permissionRefusal(message) {
    var text = String(message || '');
    return /PERMISSION_DENIED|Missing permission/i.test(text);
  }

  /* Register what Mosaic knows with the Concierge. This runs when the
     add-on starts and again whenever the Nodes tab is opened, so an
     available node or AIM is simply added - no manual step, no node
     name written down anywhere. */
  async function autoRegisterNodes() {
    var read = await readMosaicRegistry();
    if (read.error) {
      return { ok: false, error: read.error, permission: permissionRefusal(read.error),
               registered: 0 };
    }
    if (!read.nodes.length) {
      return { ok: true, empty: true, registered: 0, nodes: [] };
    }
    try {
      var result = await api('/api/nodes/register', {
        method: 'POST',
        body: { nodes: read.nodes }
      });
      return {
        ok: true,
        registered: (result && result.registered) || 0,
        rejected: (result && result.rejected) || [],
        nodes: (result && result.nodes) || []
      };
    } catch (err) {
      return { ok: false, error: err.message || String(err), registered: 0 };
    }
  }

  function ensureNodesTab() {
    if (document.querySelector('.tab[data-tab="nodes"]')) return;
    var nav = document.querySelector('nav.tabs');
    var main = document.querySelector('main');
    if (!nav || !main) return;

    var btn = document.createElement('button');
    btn.className = 'tab';
    btn.setAttribute('data-tab', 'nodes');
    btn.setAttribute('role', 'tab');
    btn.setAttribute('aria-selected', 'false');
    btn.textContent = 'Nodes';
    btn.addEventListener('click', function () { setTab('nodes'); });
    nav.appendChild(btn);

    var panel = document.createElement('section');
    panel.className = 'panel';
    panel.setAttribute('data-panel', 'nodes');
    var card = document.createElement('section');
    card.className = 'card';
    panel.appendChild(card);
    main.appendChild(panel);
  }

  /* The nodes section is a Mosaic-only capability, so when the bridge is
     absent the section is not built at all and a single plain line says
     why - no error, no empty panel. */
  function explainNoNodeBridge() {
    var host = document.getElementById('agents-list');
    if (!host) return;
    var note = document.getElementById('nodes-note');
    if (!note) {
      note = el('p', 'hint');
      note.id = 'nodes-note';
      note.textContent = 'Node factories are only available inside the Mosaic '
        + 'app, which is where the node registry lives.';
      host.parentNode.appendChild(note);
    }
  }

  async function loadNodes() {
    var bridge = mosaicBridge();
    if (!bridge) {
      explainNoNodeBridge();
      return;
    }
    ensureNodesTab();
    var panel = document.querySelector('section.panel[data-panel="nodes"]');
    if (!panel) return;
    var card = panel.querySelector('.card');
    if (!card) {
      card = document.createElement('section');
      card.className = 'card';
      panel.appendChild(card);
    }
    clear(card);

    card.appendChild(el('h2', null, 'Node factories'));

    // What the API says about node factories drives the label, so the
    // page never claims a capability the product does not have.
    var meta = {};
    try { meta = await api('/api/meta') || {}; } catch (err) { meta = {}; }
    var nf = meta.node_factories || {};
    var note = 'Your own nodes, as configured in Mosaic.';
    if (nf.supported === false) {
      note += ' The Concierge reports that node factories are not available '
        + 'in this build.';
    } else if (nf.entitlement_note) {
      note += ' ' + nf.entitlement_note;
    } else if (nf.pro_only) {
      note += ' A paid capability: some accounts cannot call a paid node.';
    }
    if (nf.registered !== undefined) {
      note += ' The Concierge has ' + nf.registered + ' node(s) registered, '
        + (nf.reachable || 0) + ' of them reachable.';
    }
    card.appendChild(el('p', 'hint', note));

    var nodes = [];
    var read = await readMosaicRegistry();
    if (read.error) {
      clear(card);
      card.appendChild(el('h2', null, 'Node factories'));
      if (read.error === 'no_bridge') {
        explainNoNodeBridge();
        return;
      }
      card.appendChild(el('p', 'hint bad',
        'The node registry could not be read from Mosaic: ' + read.error));
      if (permissionRefusal(read.error)) {
        card.appendChild(el('p', 'hint',
          'Mosaic refused the read because this add-on has not been granted '
          + 'the "nodes:read" permission. Reinstall the add-on so its '
          + 'manifest permissions are granted, then reload Mosaic.'));
      }
      return;
    }
    nodes = read.nodes;

    if (!nodes.length) {
      card.appendChild(el('p', 'hint',
        'No nodes are configured in Mosaic yet. Add one there and refresh.'));
      return;
    }

    // Register the ADDRESSES and the AIM METADATA with the Concierge.
    // The API probes the addresses itself and reports what it found.
    var registered = null;
    try {
      registered = await api('/api/nodes/register', {
        method: 'POST',
        body: { nodes: nodes }
      });
    } catch (err) {
      card.appendChild(el('p', 'hint bad',
        'The node registry could not be registered with the Concierge: '
        + err.message));
    }

    if (registered && registered.rejected && registered.rejected.length) {
      var rej = el('p', 'hint bad', 'Some nodes were refused: ');
      rej.appendChild(el('span', null, registered.rejected.map(function (r) {
        return (r.id || '?') + ' (' + (r.reason || 'no reason given') + ')';
      }).join(', ')));
      card.appendChild(rej);
    }

    var view = { nodes: [] };
    try {
      view = await api('/api/nodes') || view;
    } catch (err) {
      card.appendChild(el('p', 'hint bad',
        'The Concierge could not report on the nodes: ' + err.message));
      return;
    }

    var list = el('div', 'agents');
    (view.nodes || []).forEach(function (n) {
      var item = el('div', 'agent');
      var line = el('div');
      line.appendChild(el('strong', null, n.name || n.id));
      line.appendChild(el('span', 'muted',
        ' · ' + (n.host || '?') + ':' + (n.port || '?')));
      var status = n.status || 'unknown';
      if (status === 'unreachable' || status === 'offline') {
        line.appendChild(el('span', 'tag tag-warn', 'unreachable'));
      } else if (status === 'online') {
        line.appendChild(el('span', 'tag', 'online'));
      } else if (status === 'saved') {
        line.appendChild(el('span', 'tag tag-warn', 'saved'));
      } else {
        line.appendChild(el('span', 'tag', status));
      }
      item.appendChild(line);

      if (status === 'unreachable' || status === 'offline') {
        item.appendChild(el('p', 'muted',
          'Unreachable - this node did not answer. Nothing below came from it.'));
      } else if (status === 'saved') {
        item.appendChild(el('p', 'muted',
          'Saved - this node did not answer the Concierge probe, but Mosaic '
          + 'has already saved its AIM manifest, so what it offers is known.'));
      }
      if (n.error) {
        item.appendChild(el('p', 'muted', 'Reported problem: ' + n.error));
      }

      var slots = n.aim_slots || [];
      if (slots.length) {
        item.appendChild(el('p', 'muted',
          'AIM slots reported by the node: ' + slots.length));
        slots.forEach(function (s) {
          var slot = el('div', 'task');
          slot.appendChild(el('strong', null,
            'Slot ' + (s.index === undefined ? '?' : s.index)
            + (s.label ? ' · ' + s.label : '')));
          var caps = capabilityList(s.capabilities);
          slot.appendChild(el('div', 'muted',
            'Capabilities: ' + (caps.length ? caps.join(', ') : 'none reported')));
          var actions = s.actions || [];
          slot.appendChild(el('div', 'muted',
            'Actions: ' + (actions.length ? actions.join(', ') : 'none reported')));
          var cost = s.cost || {};
          slot.appendChild(el('div', 'muted',
            'Cost: ' + (cost.amount === null || cost.amount === undefined
              ? 'not reported'
              : currencySymbol(cost.currency) + ' ' + cost.amount)));
          item.appendChild(slot);
        });
      } else {
        item.appendChild(el('p', 'muted', 'No AIM slots reported for this node.'));
      }
      list.appendChild(item);
    });
    if (!(view.nodes || []).length) {
      list.appendChild(el('p', 'hint', 'The Concierge knows about no nodes yet.'));
    }
    card.appendChild(list);
  }

  /* ---------------------------------------------------------------- *
   * Chrome
   * ---------------------------------------------------------------- */
  function setMode(mode) {
    state.mode = mode;
    document.querySelectorAll('.mode').forEach(function (b) {
      b.classList.toggle('is-active', b.getAttribute('data-mode') === mode);
    });
    $('mode-line').textContent =
      (mode === 'personal' ? 'Personal workspace' : 'Business workspace');
    loadControlCentre();
    loadProjects();
    loadProfile();
    loadAgents();
  }

  function setTab(tab) {
    state.tab = tab;
    document.querySelectorAll('.tab').forEach(function (b) {
      b.classList.toggle('is-active', b.getAttribute('data-tab') === tab);
      b.setAttribute('aria-selected',
        b.getAttribute('data-tab') === tab ? 'true' : 'false');
    });
    document.querySelectorAll('.panel').forEach(function (p) {
      p.classList.toggle('is-active', p.getAttribute('data-panel') === tab);
    });
    if (tab === 'projects') loadProjects();
    if (tab === 'approvals') loadControlCentre();
    if (tab === 'profile') { loadProfile(); loadLevels(); }
    if (tab === 'agents') loadAgents();
    if (tab === 'nodes') loadNodes();
  }

  async function health() {
    try {
      var h = await api('/api/health');
      setApiState(true, h.version);
      var modes = h.modes || [];
      $('mode-line').textContent =
        (state.mode === 'personal' ? 'Personal workspace' : 'Business workspace')
        + ' · ' + modes.length + ' workspaces · ' + h.agents + ' agents';
      if (h.demo_notice) $('policy-text').textContent =
        h.notice + ' ' + h.demo_notice;
    } catch (err) {
      setApiState(false, err.message);
      banner('The local API is not answering at ' + BASE + '. '
        + 'Start it, or check the "Mosaic Agent Concierge" scheduled task.', 'bad');
    }
  }

  function wire() {
    document.querySelectorAll('.tab').forEach(function (b) {
      b.addEventListener('click', function () { setTab(b.getAttribute('data-tab')); });
    });
    document.querySelectorAll('.mode').forEach(function (b) {
      b.addEventListener('click', function () { setMode(b.getAttribute('data-mode')); });
    });
    $('refresh').addEventListener('click', function () {
      health();
      loadControlCentre();
      loadProjects();
      loadProfile();
      loadAgents();
    });
    $('ask-form').addEventListener('submit', function (ev) {
      ev.preventDefault();
      var input = $('ask-input');
      var text = input.value.trim();
      if (!text) return;
      input.value = '';
      ask(text);
    });
    $('level-save').addEventListener('click', saveLevel);
    $('api-url').textContent = BASE;
  }

  /*
   * Start the page.
   *
   * This script is loaded DYNAMICALLY by the bootstrap in index.html, after
   * config.js. That means the document has usually ALREADY fired
   * DOMContentLoaded by the time this code runs, and a plain
   * `addEventListener('DOMContentLoaded', ...)` would therefore never fire
   * - the page would render its static shell and never talk to the API.
   *
   * So the readyState decides: if the document is still loading, wait for
   * the event; if it is already interactive or complete, start NOW.
   */
  function start() {
    wire();
    health();
    setMode('personal');
    // The Nodes section exists only where the node registry does. When
    // the bridge is there the tab is built now, so it can be clicked;
    // when it is not, one plain line says why.
    if (mosaicBridge()) {
      ensureNodesTab();
      // Register what Mosaic knows straight away, so an available node
      // or AIM is simply added rather than waiting for the user to
      // open the Nodes tab. A failure here is not fatal: the Nodes tab
      // says why.
      autoRegisterNodes();
    } else {
      explainNoNodeBridge();
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, { once: true });
  } else {
    start();
  }
})();

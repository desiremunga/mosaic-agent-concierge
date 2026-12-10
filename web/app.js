/*
 * Mosaic Agent Concierge - web front-end.
 *
 * One page, four views: landing, sign up, sign in, and the signed-in
 * application (ask, overview, projects, profile builder, approvals, agents).
 *
 * The API is the enforcement point. This file sends requests; it does not
 * decide who may see what. Every account-owned response is already scoped
 * to the signed-in account by the server, so the browser cannot ask for
 * another account's rows even by trying.
 */
(function () {
  "use strict";

  // ------------------------------------------------------------ state --
  var csrf = "";
  // The API metadata, cached. The client never computes a price of its own;
  // it reads the plan catalogue and the money vocabulary from here.
  var metaInfo = null;
  var account = null;
  var workspace = "personal";
  var profile = null;
  var agents = [];

  var $ = function (id) { return document.getElementById(id); };
  var qs = function (sel, root) { return (root || document).querySelector(sel); };
  var qsa = function (sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  };

  function show(id) {
    qsa(".view").forEach(function (v) { v.classList.remove("is-active"); });
    var view = $(id);
    if (view) { view.classList.add("is-active"); }
  }

  function toast(message, kind) {
    var el = $("toast");
    el.textContent = message;
    el.className = "toast" + (kind ? " toast-" + kind : "");
    el.classList.remove("hidden");
    window.clearTimeout(el._t);
    el._t = window.setTimeout(function () { el.classList.add("hidden"); }, 4200);
  }

  function escapeHtml(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  // ------------------------------------------------------------- api ---
  function api(path, options) {
    options = options || {};
    var init = {
      method: options.method || "GET",
      credentials: "same-origin",
      headers: {}
    };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    if (init.method === "POST" && csrf) {
      init.headers["X-CSRF-Token"] = csrf;
    }
    return fetch(path, init).then(function (resp) {
      return resp.text().then(function (text) {
        var data = null;
        try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
        if (!resp.ok) {
          // The server ANSWERED, so this is an application-level refusal
          // and not a connectivity failure. The status travels with the
          // error so the caller can tell the two apart.
          var message = (data && (data.message || data.error)) ? (data.message || data.error)
            : ("Request failed (" + resp.status + ")");
          var err = new Error(message);
          err.status = resp.status;
          err.data = data;
          throw err;
        }
        return data;
      });
    });
  }

  // ---------------------------------------------------------- routing --
  var VIEWS = {
    landing: "view-landing",
    signup: "view-signup",
    login: "view-login",
    app: "view-app"
  };

  function goto(name) {
    show(VIEWS[name] || VIEWS.landing);
    window.location.hash = name === "app" ? "#/app" : ("#/" + name);
  }

  window.addEventListener("hashchange", function () {
    var name = (window.location.hash || "#/").replace(/^#\/?/, "") || "landing";
    if (name === "app") {
      if (account) { show(VIEWS.app); } else { show(VIEWS.login); }
      return;
    }
    show(VIEWS[name] || VIEWS.landing);
  });

  document.addEventListener("click", function (ev) {
    var target = ev.target.closest("[data-go]");
    if (target) {
      ev.preventDefault();
      goto(target.getAttribute("data-go"));
      return;
    }
    var tab = ev.target.closest("[data-tab]");
    if (tab) {
      ev.preventDefault();
      qsa(".tab").forEach(function (t) {
        t.classList.remove("is-active");
        t.setAttribute("aria-selected", "false");
      });
      tab.classList.add("is-active");
      tab.setAttribute("aria-selected", "true");
      qsa(".panel").forEach(function (p) { p.classList.remove("is-active"); });
      var panel = qs('.panel[data-panel="' + tab.getAttribute("data-tab") + '"]');
      if (panel) { panel.classList.add("is-active"); }
      loadTab(tab.getAttribute("data-tab"));
    }
  });

  // ------------------------------------------------------------ auth ---
  function setError(id, message) {
    var el = $(id);
    if (!el) { return; }
    if (!message) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = message;
    el.classList.remove("hidden");
  }

  function applySession(data) {
    account = data.account || null;
    workspace = data.workspace || "personal";
    if (data.csrf_token) { csrf = data.csrf_token; }
    if (!account) { return; }
    $("who-name").textContent = account.display_name || account.email;
    $("who-detail").textContent = account.organisation
      ? (account.organisation + " \u00b7 " + account.email)
      : account.email;
    var pill = $("ws-pill");
    pill.textContent = workspace === "business"
      ? "Business workspace" : "Personal workspace";
    pill.className = "pill pill-ok";
  }

  function register() {
    var kind = qs("#kind-choice .choice.is-active").getAttribute("data-kind");
    var body = {
      email: $("su-email").value.trim(),
      password: $("su-pass").value,
      kind: kind,
      display_name: $("su-name").value.trim(),
      invite_code: $("su-invite").value.trim()
    };
    if (kind === "business") {
      body.organisation = $("su-org").value.trim();
    }
    setError("su-error", "");
    api("/api/auth/register", { method: "POST", body: body })
      .then(function (data) {
        applySession(data);
        $("su-invite").value = "";
        goto("app");
        toast("Account created. Welcome.");
        bootstrap();
      })
      .catch(function (err) { setError("su-error", err.message); });
  }

  function login() {
    setError("li-error", "");
    api("/api/auth/login", {
      method: "POST",
      body: {
        email: $("li-email").value.trim(),
        password: $("li-pass").value
      }
    })
      .then(function (data) {
        applySession(data);
        goto("app");
        toast("Signed in.");
        bootstrap();
      })
      .catch(function (err) { setError("li-error", err.message); });
  }

  function signout() {
    api("/api/auth/logout", { method: "POST" })
      .then(function () {
        account = null;
        csrf = "";
        goto("landing");
        toast("Signed out.");
      })
      .catch(function (err) { toast(err.message, "bad"); });
  }

  // ----------------------------------------------------------- loading --
  function bootstrap() {
    // The Learning tab is built in JS, so it must exist before the user
    // can click it.
    ensureLearningTab();
    loadTab("ask");
    loadOverview();
    loadProjects();
    loadProfile();
    loadApprovals();
    loadAgents();
  }

  function loadTab(tab) {
    if (tab === "overview") { loadOverview(); }
    if (tab === "projects") { loadProjects(); }
    if (tab === "profile") { loadProfile(); }
    if (tab === "approvals") { loadApprovals(); }
    if (tab === "agents") { loadAgents(); }
    if (tab === "learning") { loadLearning(); }
  }

  function loadOverview() {
    renderPlanBadge();
    api("/api/control-centre").then(function (cc) {
      var cards = [
        { label: "Active projects", value: cc.active_projects },
        { label: "Agents working", value: cc.agents_working },
        { label: "Awaiting approval", value: cc.awaiting_approval },
        { label: "Tasks completed", value: cc.tasks_completed }
      ];
      $("ov-cards").innerHTML = cards.map(function (c) {
        return '<div class="kpi"><span class="kpi-value">' +
          escapeHtml(c.value) + '</span><span class="kpi-label">' +
          escapeHtml(c.label) + "</span></div>";
      }).join("");

      var decisions = (cc.recent_decisions || []).slice(0, 8);
      $("ov-activity").innerHTML = decisions.length
        ? decisions.map(function (d) {
            return '<div class="project"><strong>' + escapeHtml(d.subject) +
              '</strong><div class="muted">' + escapeHtml(d.action_class) +
              " &middot; " + escapeHtml(d.status) +
              (d.amount ? " &middot; " + escapeHtml(d.currency || "GBP") + " " +
                escapeHtml(d.amount) : "") + "</div></div>";
          }).join("")
        : '<p class="muted">No decisions yet.</p>';
    }).catch(function (err) {
      $("ov-cards").innerHTML = '<p class="bad">' + escapeHtml(err.message) + "</p>";
    });
  }

  // The plan the signed-in account is on, shown as the workspace's
  // subscription plan price. The amount comes from the API's plan
  // catalogue; the client never computes one, and while the launch is on
  // it shows no amount and no billing period at all.
  function renderPlanBadge() {
    var el = $("plan-badge");
    if (!el) { return; }
    if (!metaInfo) {
      api("/api/meta").then(function (meta) {
        metaInfo = meta;
        renderPlanBadge();
      });
      return;
    }
    // The API publishes the amount for each WORKSPACE, because the plan
    // follows the workspace, not the account row.
    var amount = (metaInfo.workspace_plans || {})[workspace];
    if (amount === undefined) { el.textContent = ""; return; }
    var label = (metaInfo.plan_labels || {})[workspace] || "Subscription plan";
    var symbol = metaInfo.currency_symbol || "\u00a3";
    // While nothing is being charged, the badge says so instead of showing
    // an amount with a period beside it.
    var launch = metaInfo.launch || {};
    var suffix = launch.free_for_all
      ? " \u00b7 free for everyone for now"
      : " \u00b7 " + symbol + amount +
        (metaInfo.billing_interval === "year" ? "/year" : "/month");
    el.textContent = label + suffix;
    el.className = "pill pill-plan";
  }

  function loadProjects() {
    api("/api/projects").then(function (data) {
      var list = data.projects || [];
      $("proj-list").innerHTML = list.length
        ? list.map(function (p) {
            return '<button class="project" data-project="' + escapeHtml(p.id) + '">' +
              escapeHtml(p.title) + '<div class="muted">' + escapeHtml(p.mode) +
              " &middot; " + escapeHtml(p.status) + "</div></button>";
          }).join("")
        : '<p class="muted">No projects yet. Ask the Concierge for something.</p>';
      qsa("#proj-list [data-project]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          openProject(btn.getAttribute("data-project"));
        });
      });
    }).catch(function (err) {
      $("proj-list").innerHTML = '<p class="bad">' + escapeHtml(err.message) + "</p>";
    });
  }

  function openProject(id) {
    api("/api/projects/" + encodeURIComponent(id)).then(function (data) {
      if (!data.project) { return; }
      $("proj-detail").hidden = false;
      $("pd-title").textContent = data.project.title;
      var rows = (data.tasks || []).map(function (t) {
        // Research on a task is OPTIONAL. When the API sends it, it is
        // shown as what it is: a local model's supplementary note.
        var research = "";
        if (t.research && t.research.status === "ready" && t.research.text) {
          // The note was written by a local model, from the demonstration
          // dataset. Both facts go on screen together.
          research = '<div class="finding"><span class="finding-label">' +
            'Local model research</span><span class="finding-value">' +
            (t.research.demo_notice
              ? '<span class="notice notice-demo">' +
                escapeHtml(t.research.demo_notice) + "</span>"
              : "") +
            escapeHtml(t.research.text) + "</span></div>";
        }
        return '<div class="task"><strong>' + escapeHtml(t.title) +
          '</strong><div class="muted">' + escapeHtml(t.agent_id) + " &middot; " +
          escapeHtml(t.status) + "</div>" + research + "</div>";
      }).join("");
      var approvals = (data.approvals || []).map(function (a) {
        return '<div class="approval"><strong>' + escapeHtml(a.subject) +
          '</strong><div class="muted">' + escapeHtml(a.action_class) +
          " &middot; " + escapeHtml(a.status) + "</div></div>";
      }).join("");
      $("pd-body").innerHTML =
        '<p class="muted">' + escapeHtml(data.project.goal) + "</p>" +
        '<h4>Cost</h4>' + renderPricing(data.pricing, null) +
        '<h4>Tasks</h4>' + (rows || '<p class="muted">None.</p>') +
        '<h4>Approvals</h4>' + (approvals || '<p class="muted">None.</p>');
      $("proj-detail").scrollIntoView({ behavior: "smooth" });
    }).catch(function (err) { toast(err.message, "bad"); });
  }

  function loadProfile() {
    api("/api/profile").then(function (p) {
      profile = p;
      $("pf-shared").checked = !!(p.authorised_agents && p.authorised_agents.length);

      var fields = p.fields || {};
      var schema = p.fields_schema || {};
      $("pf-fields").innerHTML = Object.keys(schema).map(function (name) {
        var spec = schema[name];
        var value = fields[name];
        var input;
        if (Array.isArray(value)) {
          input = '<input type="text" data-field="' + escapeHtml(name) +
            '" value="' + escapeHtml(value.join(", ")) + '">';
        } else if (typeof value === "boolean") {
          input = '<input type="checkbox" data-field="' + escapeHtml(name) +
            '"' + (value ? " checked" : "") + ">";
        } else {
          input = '<input type="text" data-field="' + escapeHtml(name) +
            '" value="' + escapeHtml(value === null || value === undefined
              ? "" : value) + '">';
        }
        return '<label class="field-row"><span>' + escapeHtml(spec.label) +
          '</span>' + input + "</label>";
      }).join("");

      var levels = p.permission_levels || {};
      $("pf-levels").innerHTML = Object.keys(levels).map(function (k) {
        return '<div class="level-row"><span class="level-num">Level ' +
          escapeHtml(k) + '</span><span>' + escapeHtml(levels[k]) + "</span></div>";
      }).join("");

      var select = $("pf-level-select");
      select.innerHTML = Object.keys(levels).map(function (k) {
        return '<option value="' + escapeHtml(k) + '"' +
          (String(p.permission_level) === String(k) ? " selected" : "") + ">" +
          "Level " + escapeHtml(k) + " &mdash; " + escapeHtml(levels[k]) +
          "</option>";
      }).join("");

      var memory = p.memory || {};
      var memKeys = Object.keys(memory);
      $("pf-memory").innerHTML = memKeys.length
        ? memKeys.map(function (k) {
            return '<div class="task"><strong>' + escapeHtml(k) + "</strong>" +
              '<div class="muted">' + escapeHtml(JSON.stringify(memory[k])) +
              "</div></div>";
          }).join("")
        : '<p class="muted">Nothing remembered yet.</p>';

      loadAuthorisedAgents(p.authorised_agents || []);
    }).catch(function (err) {
      $("pf-fields").innerHTML = '<p class="bad">' + escapeHtml(err.message) + "</p>";
    });
  }

  function loadAuthorisedAgents(authorised) {
    api("/api/agents").then(function (data) {
      agents = data.agents || [];
      $("pf-agents").innerHTML = agents.map(function (a) {
        var on = authorised.indexOf(a.id) >= 0;
        return '<div class="agent"><div class="row"><strong>' + escapeHtml(a.name) +
          '</strong><span class="tag">' + escapeHtml(a.mode) + "</span>" +
          '<span class="tag tag-warn">' + escapeHtml(a.source) + "</span>" +
          '<label class="switch"><input type="checkbox" data-agent="' +
          escapeHtml(a.id) + '"' + (on ? " checked" : "") + "> authorised</label>" +
          '</div><p class="muted">' + escapeHtml(a.description) + "</p></div>";
      }).join("");
      qsa("#pf-agents [data-agent]").forEach(function (box) {
        box.addEventListener("change", function () {
          api("/api/profile/authorise", {
            method: "POST",
            body: { agent_id: box.getAttribute("data-agent"),
                    authorised: box.checked }
          }).then(function () {
            toast(box.checked ? "Agent authorised." : "Authorisation removed.");
          }).catch(function (err) { toast(err.message, "bad"); });
        });
      });
    }).catch(function (err) {
      $("pf-agents").innerHTML = '<p class="bad">' + escapeHtml(err.message) + "</p>";
    });
  }

  function saveProfile() {
    var fields = {};
    qsa("#pf-fields [data-field]").forEach(function (input) {
      var name = input.getAttribute("data-field");
      if (input.type === "checkbox") {
        fields[name] = input.checked;
      } else if (input.getAttribute("data-list") === "1") {
        fields[name] = input.value.split(",").map(function (s) { return s.trim(); })
          .filter(Boolean);
      } else {
        var raw = input.value;
        var value = raw;
        if (raw !== "" && !isNaN(Number(raw)) && /^-?\d+(\.\d+)?$/.test(raw)) {
          value = Number(raw);
        }
        fields[name] = value;
      }
    });
    $("pf-status").textContent = "Saving\u2026";
    api("/api/profile", { method: "POST", body: { fields: fields } })
      .then(function () {
        $("pf-status").textContent = "Saved.";
        toast("Profile saved.");
        loadProfile();
      })
      .catch(function (err) {
        $("pf-status").textContent = "";
        toast(err.message, "bad");
      });
  }

  function setLevel() {
    var level = parseInt($("pf-level-select").value, 10);
    api("/api/profile", { method: "POST", body: { permission_level: level } })
      .then(function () {
        toast("Permission level set to " + level + ".");
        loadProfile();
      })
      .catch(function (err) { toast(err.message, "bad"); });
  }

  function loadApprovals() {
    api("/api/approvals").then(function (data) {
      var list = data.approvals || [];
      $("appr-list").innerHTML = list.length
        ? list.map(function (a) {
            var pending = a.status === "pending";
            var actions = pending
              ? '<div class="row"><button class="btn btn-primary" data-approve="' +
                escapeHtml(a.id) + '">Approve</button>' +
                '<button class="btn" data-reject="' + escapeHtml(a.id) +
                '">Reject</button></div>'
              : '<div class="muted">Decided: ' + escapeHtml(a.status) +
                (a.decided_by ? " by " + escapeHtml(a.decided_by) : "") + "</div>";
            return '<div class="approval"><strong>' + escapeHtml(a.subject) +
              '</strong><div class="muted">' + escapeHtml(a.action_class) +
              " &middot; level " + escapeHtml(a.level_required) +
              (a.amount ? " &middot; " + escapeHtml(a.currency || "GBP") + " " +
                escapeHtml(a.amount) : "") + "</div>" +
              '<div class="muted">' + escapeHtml(a.detail) + "</div>" + actions +
              "</div>";
          }).join("")
        : '<p class="muted">No approval requests.</p>';
      qsa("#appr-list [data-approve]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          decide(btn.getAttribute("data-approve"), "approve");
        });
      });
      qsa("#appr-list [data-reject]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          decide(btn.getAttribute("data-reject"), "reject");
        });
      });
    }).catch(function (err) {
      $("appr-list").innerHTML = '<p class="bad">' + escapeHtml(err.message) + "</p>";
    });
  }

  function decide(id, decision) {
    api("/api/approvals/decide", {
      method: "POST",
      body: { approval_id: id, decision: decision, decided_by: "owner" }
    }).then(function (data) {
      toast("Decision recorded. " +
        (data.notice ? "The action itself is still yours to carry out." : ""));
      loadApprovals();
      loadOverview();
    }).catch(function (err) { toast(err.message, "bad"); });
  }

  // The API returns an agent's capabilities as a LIST of strings.
  // Older payloads used a comma-separated string, so accept either
  // shape and never call .split() on an array - that killed the whole
  // Agents panel when the shape changed under it.
  function capabilityTags(raw) {
    if (Array.isArray(raw)) {
      return raw.map(function (c) { return String(c).trim(); })
               .filter(function (c) { return c.length > 0; });
    }
    return String(raw || "").split(",").map(function (c) { return c.trim(); })
           .filter(function (c) { return c.length > 0; });
  }

  function loadAgents() {
    api("/api/agents").then(function (data) {
      agents = data.agents || [];
      $("ag-list").innerHTML = agents.map(function (a) {
        var caps = capabilityTags(a.capabilities).map(function (c) {
          return '<span class="tag">' + escapeHtml(c) + "</span>";
        }).join("");
        return '<div class="agent"><div class="row"><strong>' + escapeHtml(a.name) +
          '</strong><span class="tag">' + escapeHtml(a.mode) + "</span>" +
          '<span class="tag tag-warn">' + escapeHtml(a.source) + "</span>" +
          '<span class="muted">trust ' + escapeHtml(a.trust_score) + "</span></div>" +
          '<p class="muted">' + escapeHtml(a.description) + "</p>" +
          '<div class="row">' + caps + "</div></div>";
      }).join("");
    }).catch(function (err) {
      $("ag-list").innerHTML = '<p class="bad">' + escapeHtml(err.message) + "</p>";
    });
  }

  // -------------------------------------------------------------- ask ---
  var EXAMPLES = {
    personal: [
      "I want to spend two weeks in Cameroon in August. Help me organise everything.",
      "What do I need for a visa for Kenya?",
      "compare prices for a laptop",
      "renew my passport"
    ],
    business: [
      "Prepare our marketing campaign for Q4",
      "get supplier quotes for office furniture",
      "how is our cash flow this month",
      "review our recurring operations"
    ]
  };

  function renderExamples() {
    $("ask-examples").innerHTML = "Try: " + (EXAMPLES[workspace] || [])
      .map(function (e) {
        return '<button class="btn example" data-example="' + escapeHtml(e) +
          '">' + escapeHtml(e.length > 56 ? e.slice(0, 56) + "\u2026" : e) +
          "</button>";
      }).join(" ");
    qsa("#ask-examples [data-example]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        $("ask-text").value = btn.getAttribute("data-example");
        ask();
      });
    });
  }

  function ask() {
    var text = $("ask-text").value.trim();
    if (!text) { toast("Say what you would like done.", "bad"); return; }
    var out = $("ask-result");
    out.innerHTML = '<div class="card inline"><span class="muted">Working\u2026</span></div>';
    api("/api/concierge/ask", { method: "POST", body: { text: text } })
      .then(function (result) { renderResult(result); })
      .catch(function (err) {
        if (err.status) {
          // The API answered - it refused the request, it is still there.
          out.innerHTML = '<div class="card inline"><span class="warn">' +
            escapeHtml("The Concierge could not complete that request: " + err.message) +
            "</span></div>";
          return;
        }
        out.innerHTML = '<div class="card inline"><span class="bad">' +
          escapeHtml("The Concierge could not be reached: " + err.message) + "</span></div>";
      });
  }

  function renderResult(result) {
    if (!result || result.error) {
      $("ask-result").innerHTML = '<div class="card inline"><span class="bad">' +
        escapeHtml((result && result.message) || "The request could not be completed.") +
        "</span></div>";
      return;
    }
    var html = "";
    html += '<div class="card inline result-head">' +
      '<strong>' + escapeHtml(result.intent ? result.intent.label : "Result") +
      '</strong> <span class="tag">' + escapeHtml(result.mode || workspace) +
      "</span></div>";

    (result.sections || []).forEach(function (s) {
      var findings = (s.findings || []).map(function (f) {
        return '<div class="finding"><span class="finding-label">' +
          escapeHtml(f.label) + '</span><span class="finding-value">' +
          escapeHtml(f.value) + '</span><span class="finding-note">' +
          escapeHtml(f.note || "") + "</span></div>";
      }).join("");
      var options = "";
      if (s.options && s.options.length) {
        options = '<table class="opts"><thead><tr><th>Option</th><th>Price</th>' +
          "<th>Detail</th></tr></thead><tbody>" + s.options.map(function (o) {
            // "GBP 412" reads like a database field. The symbol is what
            // the user recognises, and it is what the pricing cards use.
            return "<tr><td>" + escapeHtml(o.name) + "</td><td class='num'>" +
              escapeHtml(o.price === null || o.price === undefined ? "\u2014"
                : currencySymbol(o.currency) + " " +
                  Number(o.price).toLocaleString("en-GB",
                    { minimumFractionDigits: 0, maximumFractionDigits: 2 })) +
              "</td><td>" +
              escapeHtml(o.detail || "") + "</td></tr>";
          }).join("") + "</tbody></table>";
      }
      var missing = "";
      if (s.missing && s.missing.length) {
        missing = '<div class="missing"><strong>Still needed:</strong> ' +
          escapeHtml(s.missing.join(", ")) + "</div>";
      }
      html += '<div class="card inline"><h3>' + escapeHtml(s.agent_name || s.agent_id) +
        ' <span class="tag">' + escapeHtml(s.agent_source || "internal") +
        "</span></h3>" +
        (s.summary ? '<p class="summary">' + escapeHtml(s.summary) + "</p>" : "") +
        findings + options + missing + "</div>";
    });

    html += renderPricing(result.pricing, result.totals);

    html += renderLiveEvidence(result);

    if (result.approvals && result.approvals.length) {
      html += '<div class="card inline"><h3>Waiting for your approval</h3>' +
        result.approvals.map(function (a) {
          return '<div class="approval"><strong>' + escapeHtml(a.subject) +
            '</strong><div class="muted">' + escapeHtml(a.action_class) +
            " &middot; " + escapeHtml(a.detail || "") + "</div></div>";
        }).join("") + "</div>";
    }

    html += '<div class="notice"><strong>Nothing was executed.</strong> ' +
      escapeHtml(result.notice || "") + "</div>";
    if (result.demo_notice) {
      // The notice is the SERVER's wording and it already opens with its
      // own label. Prefixing it here repeated the words.
      html += '<div class="notice notice-demo">' +
        escapeHtml(result.demo_notice) + "</div>";
    }

    html += feedbackHtml(result);

    $("ask-result").innerHTML = html;

    wireFeedback(result);
    maybePollResearch(result);
  }

  // ---------------------------------------------------------- feedback ---
  //
  // A compact rating control under the answer. It is deliberately small:
  // the answer is the point, the rating is a two-click courtesy. The
  // buttons are disabled once a rating is accepted, so a second click
  // cannot post a contradictory score by accident.
  function answerAgentId(result) {
    var sections = (result && result.sections) || [];
    for (var i = 0; i < sections.length; i++) {
      if (sections[i] && sections[i].agent_id) { return sections[i].agent_id; }
    }
    if (result && result.agent_id) { return result.agent_id; }
    return "";
  }

  function feedbackHtml(result) {
    return '<div class="card inline" id="feedback-box">' +
      '<span class="muted">Was this useful?</span> ' +
      '<span class="fb-buttons">' +
      '<button class="btn fb-rate" type="button" data-rating="1">1</button> ' +
      '<button class="btn fb-rate" type="button" data-rating="2">2</button> ' +
      '<button class="btn fb-rate" type="button" data-rating="3">3</button> ' +
      '<button class="btn fb-rate" type="button" data-rating="4">4</button> ' +
      '<button class="btn fb-rate" type="button" data-rating="5">5</button> ' +
      "</span>" +
      '<span class="muted fb-state" id="fb-state"></span>' +
      '<div class="fb-comment hidden" id="fb-comment">' +
      '<input type="text" id="fb-comment-text" maxlength="500" ' +
      'placeholder="Optional: what was wrong or missing?" autocomplete="off">' +
      '<button class="btn" type="button" id="fb-comment-send">Send</button>' +
      "</div></div>";
  }

  function wireFeedback(result) {
    var box = $("feedback-box");
    if (!box) { return; }
    var agentId = answerAgentId(result);
    var requestId = (result && result.request_id) || "";
    var chosen = 0;

    function post(body, onDone) {
      var payload = { rating: body.rating };
      if (agentId) { payload.agent_id = agentId; }
      if (requestId) { payload.request_id = requestId; }
      if (body.comment) { payload.comment = body.comment; }
      payload.mode = workspace;
      api("/api/feedback", { method: "POST", body: payload })
        .then(function (data) {
          if (data && data.accepted === false) {
            throw new Error("The feedback was not accepted.");
          }
          onDone(data);
        })
        .catch(function (err) { toast(err.message, "bad"); });
    }

    qsa("#feedback-box .fb-rate").forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (chosen) { return; }
        chosen = parseInt(btn.getAttribute("data-rating"), 10) || 0;
        post({ rating: chosen }, function () {
          qsa("#feedback-box .fb-rate").forEach(function (b) {
            b.disabled = true;
            b.classList.add("is-chosen");
          });
          $("fb-state").textContent = "Thanks - rating recorded.";
          var comment = $("fb-comment");
          if (comment) { comment.classList.remove("hidden"); }
          toast("Thanks - your rating was recorded.");
          // The score may have crossed the threshold with this rating, so
          // the learning panel is refreshed if it is on screen. Otherwise
          // the user would rate twice and see an unchanged panel.
          if (qs('.tab[data-tab="learning"]')) { loadLearning(); }
        });
      });
    });

    var send = $("fb-comment-send");
    if (send) {
      send.addEventListener("click", function () {
        var input = $("fb-comment-text");
        var comment = (input && input.value ? input.value : "").trim();
        if (!comment) { toast("Write a comment first, or leave it out.", "bad"); return; }
        post({ rating: chosen, comment: comment }, function () {
          $("fb-state").textContent = "Thanks - comment recorded.";
          if (input) { input.value = ""; input.disabled = true; }
          send.disabled = true;
          toast("Your comment was recorded.");
        });
      });
    }
  }

  // ---------------------------------------------------------- research ---
  //
  // A local model may still be working on the research for a request.
  // The deterministic answer is already on screen; the research is an
  // extra block that arrives later. If it never becomes ready, the
  // answer stands on its own.
  var researchTimer = null;

  function stopResearch() {
    if (researchTimer) {
      window.clearTimeout(researchTimer);
      researchTimer = null;
    }
  }

  function maybePollResearch(result) {
    stopResearch();
    var research = result && result.research;
    if (!research || research.status !== "pending") { return; }
    var requestId = result.request_id;
    if (!requestId) { return; }
    var attempts = 0;
    var MAX_ATTEMPTS = 40;

    function poll() {
      attempts += 1;
      api("/api/research?request_id=" + encodeURIComponent(requestId))
        .then(function (data) {
          if (!data) { return; }
          if (data.status === "ready") {
            stopResearch();
            renderResearch(data);
            return;
          }
          if (data.status === "unavailable") {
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
          // A failed poll is not a failed answer. Stop quietly and let
          // the answer stand.
          stopResearch();
        });
    }
    researchTimer = window.setTimeout(poll, 2000);
  }

  function renderResearch(data) {
    var out = $("ask-result");
    if (!out) { return; }
    var existing = $("research-box");
    if (existing) { existing.parentNode.removeChild(existing); }
    var block = document.createElement("div");
    block.className = "card inline";
    block.id = "research-box";
    var head = document.createElement("h3");
    head.textContent = "Local model research";
    block.appendChild(head);
    var note = document.createElement("p");
    note.className = "muted";
    note.textContent = "Written by a local model on this machine. It is "
      + "supplementary to the answer above, not a source of quotes.";
    block.appendChild(note);
    var body = document.createElement("div");
    body.className = "summary";
    body.textContent = data.text || "";
    block.appendChild(body);
    if (data.model) {
      var model = document.createElement("p");
      model.className = "muted";
      model.textContent = "Model: " + data.model;
      block.appendChild(model);
    }
    out.appendChild(block);
  }

  // ---------------------------------------------------------- learning ---
  //
  // The Learning tab is built here in JS so the panel exists even if the
  // markup has not been changed: the tab button is inserted next to the
  // existing ones and the panel is appended to the app's main area. If
  // the markup already carries them, this reuses them as they are.
  function ensureLearningTab() {
    if (qs('.tab[data-tab="learning"]') &&
        qs('.panel[data-panel="learning"]')) { return; }
    var nav = qs("#view-app .tabs");
    var main = qs("#view-app main");
    if (!nav || !main) { return; }

    if (!qs('.tab[data-tab="learning"]')) {
      var btn = document.createElement("button");
      btn.className = "tab";
      btn.setAttribute("data-tab", "learning");
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", "false");
      btn.textContent = "Learning";
      nav.appendChild(btn);
    }

    var panel = qs('.panel[data-panel="learning"]');
    if (!panel) {
      panel = document.createElement("div");
      panel.className = "panel";
      panel.setAttribute("data-panel", "learning");
      main.appendChild(panel);
    }
    // The panel may already exist in the markup. If it does not carry
    // the two sections this code renders into, they are added - never
    // replacing whatever is already there.
    if (!qs("#learn-body")) {
      var loopCard = document.createElement("div");
      loopCard.className = "card";
      loopCard.innerHTML = "<h3>Learning loop</h3>" +
        '<div id="learn-body" class="detail"></div>';
      panel.appendChild(loopCard);
    }
    if (!qs("#unmet-body")) {
      var roadCard = document.createElement("div");
      roadCard.className = "card";
      roadCard.innerHTML =
        "<h3>What users asked for that is not built yet</h3>" +
        '<div id="unmet-body" class="detail"></div>';
      panel.appendChild(roadCard);
    }
  }

  function loadLearning() {
    ensureLearningTab();
    var body = $("learn-body");
    if (!body) { return; }
    body.innerHTML = '<p class="muted">Loading the learning loop&hellip;</p>';
    api("/api/learning").then(function (data) {
      body.innerHTML = renderLearning(data);
    }).catch(function (err) {
      body.innerHTML = '<p class="bad">' + escapeHtml(err.message) + "</p>";
    });
    loadUnmet();
  }

  function renderLearning(data) {
    var loop = (data && data.loop) || {};
    var agents = (data && data.agents) || [];
    var revisions = (data && data.revisions) || [];
    var pending = (data && data.pending) || [];

    var html = '<div class="finding"><span class="finding-label">Status</span>' +
      '<span class="finding-value">' +
      escapeHtml(loop.running ? "running" : "stopped") +
      "</span></div>";
    html += '<div class="finding"><span class="finding-label">Last run</span>' +
      '<span class="finding-value">' +
      escapeHtml(loop.last_run_at || "never") + "</span></div>";
    html += '<div class="finding"><span class="finding-label">Runs</span>' +
      '<span class="finding-value">' +
      escapeHtml(loop.runs === undefined ? "-" : loop.runs) + "</span></div>";
    html += '<div class="finding"><span class="finding-label">Revisions</span>' +
      '<span class="finding-value">' +
      escapeHtml(loop.revisions === undefined ? "-" : loop.revisions) + "</span></div>";
    if (loop.interval_s !== undefined) {
      html += '<div class="finding"><span class="finding-label">Interval</span>' +
        '<span class="finding-value">' + escapeHtml(loop.interval_s) +
        "s</span></div>";
    }

    html += "<h4>Per-agent score</h4>";
    if (!agents.length) {
      // Say WHY it is empty. "No feedback yet" is false once the user has
      // rated an answer that has not yet reached the scoring threshold.
      html += '<p class="muted">' +
        (pending.length
          ? "No score has been published yet."
          : "No feedback yet - there is nothing to learn from until an " +
            "answer is rated.") +
        "</p>";
    } else {
      html += '<table class="opts"><thead><tr><th>Agent</th><th>Mode</th>' +
        "<th>Score</th><th>Samples</th><th>Revision</th><th>Updated</th>" +
        "</tr></thead><tbody>" + agents.map(function (a) {
          return "<tr><td>" + escapeHtml(a.agent_id) + "</td><td>" +
            escapeHtml(a.mode || "-") + "</td><td class='num'>" +
            escapeHtml(a.score) + "</td><td class='num'>" +
            escapeHtml(a.samples) + "</td><td>" +
            escapeHtml(a.revision || "-") + "</td><td>" +
            escapeHtml(a.updated_at || "-") + "</td></tr>";
        }).join("") + "</tbody></table>";
    }

    // Ratings that were given but do not count yet. They are shown, and
    // marked as not counting, so the panel never claims there is no
    // feedback when the user has just given some.
    if (pending.length) {
      html += "<h4>Recorded, not counted yet</h4>";
      html += '<table class="opts"><thead><tr><th>Agent</th><th>Mode</th>' +
        "<th>Ratings</th><th>Average</th><th>Needed</th>" +
        "</tr></thead><tbody>" + pending.map(function (a) {
          return "<tr><td>" + escapeHtml(a.agent_id) + "</td><td>" +
            escapeHtml(a.mode || "-") + "</td><td class='num'>" +
            escapeHtml(a.samples) + "</td><td class='num'>" +
            escapeHtml(a.average_rating) + "</td><td class='num'>" +
            escapeHtml(a.needed) + "</td></tr>";
        }).join("") + "</tbody></table>";
      html += '<p class="muted">' +
        escapeHtml(data.pending_notice ||
          "A score needs more than one rating before it can change any ranking.") +
        "</p>";
    }

    html += "<h4>Revisions</h4>";
    if (!revisions.length) {
      html += '<p class="muted">No revisions yet.</p>';
    } else {
      html += revisions.map(function (r) {
        return '<div class="task"><strong>' +
          escapeHtml(r.agent_id) + " &middot; revision " +
          escapeHtml(r.revision) + "</strong>" +
          '<div class="muted">' + escapeHtml(r.note || "") + "</div>" +
          '<div class="muted">' + escapeHtml(r.created_at || "") + "</div></div>";
      }).join("");
    }
    return html;
  }

  // The roadmap signal: capabilities people asked for that the product
  // does not have yet. Ranked by how often they were asked for.
  function loadUnmet() {
    var body = $("unmet-body");
    if (!body) { return; }
    api("/api/unmet").then(function (data) {
      var items = (data && data.items) || [];
      if (!items.length) {
        body.innerHTML = '<p class="muted">Nothing is on the list - every ' +
          "capability people have asked for so far is built.</p>";
        return;
      }
      items.sort(function (a, b) {
        return (Number(b.requests) || 0) - (Number(a.requests) || 0);
      });
      body.innerHTML = '<ol class="detail">' + items.map(function (i) {
        return "<li><strong>" + escapeHtml(i.capability) + "</strong> - " +
          "asked for " + escapeHtml(i.requests) +
          (i.last_seen ? " time(s), last " + escapeHtml(i.last_seen) : "") +
          "</li>";
      }).join("") + "</ol>";
    }).catch(function (err) {
      body.innerHTML = '<p class="bad">' + escapeHtml(err.message) + "</p>";
    });
  }

  // ------------------------------------------------------------ wiring --
  function bind() {
    qsa("#kind-choice .choice").forEach(function (btn) {
      btn.addEventListener("click", function () {
        qsa("#kind-choice .choice").forEach(function (b) {
          b.classList.remove("is-active");
          // The pressed state is what a screen reader announces for a
          // toggle group, so it has to follow the visual state.
          b.setAttribute("aria-pressed", "false");
        });
        btn.classList.add("is-active");
        btn.setAttribute("aria-pressed", "true");
        $("su-org-field").hidden =
          btn.getAttribute("data-kind") !== "business";
      });
    });

    $("su-submit").addEventListener("click", register);
    $("li-submit").addEventListener("click", login);
    $("signout").addEventListener("click", signout);
    $("ask-go").addEventListener("click", ask);
    $("ask-text").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") { ask(); }
    });
    $("pf-save").addEventListener("click", saveProfile);
    $("pf-level-save").addEventListener("click", setLevel);

    ["su-email", "su-pass", "li-email", "li-pass"].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener("keydown", function (ev) {
        if (ev.key !== "Enter") { return; }
        if (id === "su-pass" || id === "su-pass") { register(); } else { login(); }
      });
    });
  }

  // ---------------------------------------------------------- landing --
  //
  // The landing page reads its prices from the API. It never computes a
  // price of its own, so the page and the product can never disagree
  // about what something costs.
  // The three kinds of money, rendered as three separate lines.
  //
  // The client NEVER computes a price: every number below comes from the
  // API's canonical pricing block. The flat `totals` view is only used
  // when the API did not send a pricing block at all.
  function renderPricing(pricing, totals) {
    if (!pricing) {
      totals = totals || {};
      return '<div class="totals"><span>Estimated plan cost</span><strong>' +
        escapeHtml((totals.currency || "GBP") + " " +
          (totals.quoted_total === undefined ? "\u2014" : totals.quoted_total)) +
        '</strong></div><div class="totals"><span>Agent fees</span><strong>' +
        escapeHtml((totals.currency || "GBP") + " " +
          (totals.agent_fees === undefined ? "\u2014" : totals.agent_fees)) +
        "</strong></div>";
    }

    var sub = pricing.subscription || {};
    var est = pricing.plan_estimate || {};
    var fees = pricing.agent_fees || {};
    var m = metaInfo || {};
    var symbol = m.currency_symbol ? m.currency_symbol : "\u00a3";
    // Is this subscription being charged? During the launch it is not, so
    // the amount is not a bill and a "/month" beside it would be a lie.
    var subCharged = sub.charged !== false;
    var subCycle = subCharged
      ? (sub.billing_interval === "year" ? "/year" : "/month")
      : "";

    var out = '<div class="pricing-block">';
    out += '<div class="pricing-row subscription"><span>Subscription plan' +
      (sub.label ? " \u00b7 " + escapeHtml(sub.label) : "") +
      '</span><strong>' +
      escapeHtml(symbol + (sub.amount === undefined ? "\u2014" : sub.amount) +
        subCycle) +
      '</strong></div>';
    out += '<div class="pricing-row note">Routine use of the core specialist ' +
      'panel is included in the subscription plan.</div>';
    if (!subCharged) {
      out += '<div class="pricing-row note launch">' +
        escapeHtml(sub.note || "No payment is taken during the launch.") +
        "</div>";
    }

    out += '<div class="pricing-row"><span>One-off plan estimate</span><strong>' +
      escapeHtml(symbol + (est.total === undefined ? "\u2014" : est.total)) +
      '</strong></div>';
    if (est.note) {
      out += '<div class="pricing-row note">' + escapeHtml(est.note) + "</div>";
    }

    var items = fees.items || [];
    if (items.length) {
      out += '<div class="pricing-row premium"><span>Premium specialist fees' +
        '</span><strong>' +
        escapeHtml(symbol + (fees.total === undefined ? "\u2014" : fees.total)) +
        "</strong></div>";
      items.forEach(function (item) {
        out += '<div class="pricing-row item"><span>' +
          escapeHtml(item.item || item.agent_id || "") + "</span><span>" +
          escapeHtml(symbol + (item.amount === undefined ? "\u2014" : item.amount)) +
          "</span></div>";
      });
    } else {
      out += '<div class="pricing-row"><span>Premium specialist fees</span>' +
        "<strong>" + escapeHtml(symbol + "0.00") + "</strong></div>";
    }
    out += "</div>";
    return out;
  }

  // The currency symbol for a code. GBP is the only currency in use, but
  // the table is built from data and must not assume it.
  function currencySymbol(code) {
    var known = { GBP: "\u00a3", USD: "$", EUR: "\u20ac" };
    var key = String(code || "GBP").toUpperCase();
    return known[key] || (code || "GBP");
  }

  // ------------------------------------------------------------------
  // LIVE EVIDENCE
  // ------------------------------------------------------------------
  //
  // The live findings are shown in their OWN block, never mixed into the
  // specialist's options. A demonstration price and a published notice
  // value are different kinds of thing and must not sit in one list.
  //
  // Every item carries a badge: LIVE for a live fact about this request,
  // CONTEXT for something retrieved live that is only context (a
  // directory listing, an entity summary). A CONTEXT item says plainly
  // that it is not a quote.
  // What a searched source HELD, said in words the reader can judge.
  //
  // A source that was asked and held nothing relevant is NOT the same
  // as a source that was never asked, and a source that was answered
  // from the cache was not asked again either. The status decides the
  // wording, so "no relevant notice in 0 examined" never appears for a
  // source that was never looked at.
  function searchedHolding(s) {
    var held = s.matched || 0;
    var examined = s.examined || 0;
    var status = s.status || "searched";
    var seen = examined
      ? " (out of " + examined + " examined)"
      : "";
    if (status === "cached") {
      return (held
        ? held + " relevant notice" + (held === 1 ? "" : "s")
        : "no relevant notice") + seen +
        " (from an earlier search, not looked up again)";
    }
    if (status === "not_attempted") {
      return "not asked this time";
    }
    if (status === "rate_limited") {
      return "the source asked us to slow down";
    }
    if (status === "failed") {
      return "the source could not be read";
    }
    if (status === "partial") {
      return (held
        ? held + " relevant notice" + (held === 1 ? "" : "s")
        : "no relevant notice") + seen +
        " before the search was cut short";
    }
    if (held) {
      return held + " relevant notice" + (held === 1 ? "" : "s");
    }
    if (examined) {
      return "no relevant notice in " + examined + " examined";
    }
    return "no relevant notice";
  }

  function renderLiveEvidence(result) {
    var findings = result.live_findings || [];
    var degraded = result.live_degraded
      || (result.provenance && result.provenance.degraded) || [];
    var searched = result.live_searched
      || (result.provenance && result.provenance.searched) || [];
    if (!findings.length && !degraded.length && !searched.length) {
      return "";
    }

    var out = '<div class="card inline live-evidence">';
    out += "<h3>Live evidence</h3>";

    if (findings.length) {
      out += '<div class="muted live-note">' +
        "Retrieved from live public sources just now. Each item names its " +
        "source and its evidence class. Any price or lead time in the " +
        "specialist sections above is still a demonstration value.</div>";
      out += '<div class="live-items">';
      findings.forEach(function (f) {
        var cls = f.evidence === "live" ? "live" : "context";
        // A MARKET quote is a live fact about a LISTED INSTRUMENT. It
        // gets its own badge, because a share price shown as a plain
        // LIVE price beside a buying request could be read as a
        // supplier quote for the thing being bought.
        var badge = f.kind === "market_quote"
          ? "MARKET \u2014 a listed instrument, not a supplier quote"
          : (cls === "live"
            ? "LIVE"
            : "CONTEXT \u2014 not a quote");
        var value = f.value === undefined || f.value === null ? "" : f.value;
        // The plan cards show a symbol, not a currency code, so a live
        // figure that is money is shown the same way.
        if (f.amount !== undefined && f.amount !== null && f.currency) {
          value = currencySymbol(f.currency) + " " +
            Number(f.amount).toLocaleString("en-GB",
              { minimumFractionDigits: 0, maximumFractionDigits: 2 });
        }
        out += '<div class="live-item ' + cls + '">' +
          '<div class="live-head"><span class="tag live-badge ' + cls + '">' +
          escapeHtml(badge) + "</span>" +
          '<strong>' + escapeHtml(f.source || f.provider || "") + "</strong>" +
          (f.title ? " \u00b7 " + escapeHtml(f.title) : "") +
          "</div>";
        if (value) {
          out += '<div class="finding-value">' + escapeHtml(value) + "</div>";
        }
        if (f.detail) {
          out += '<div class="muted">' + escapeHtml(f.detail) + "</div>";
        }
        if (f.url) {
          out += '<div class="muted"><a href="' + escapeHtml(f.url) +
            '" target="_blank" rel="noopener noreferrer">' +
            escapeHtml(f.url) + "</a></div>";
        }
        if (f.matched_terms && f.matched_terms.length) {
          // WHY this item was matched. A reader can see the terms the
          // source was found by instead of taking the match on trust.
          out += '<div class="muted">Matched: ' +
            escapeHtml(f.matched_terms.join(", ")) + "</div>";
        }
        if (f.matches_product === false) {
          // A notice that named only the PLACE is a real published
          // notice, but it is not about the product the reader asked
          // for. Saying so is the difference between evidence and a
          // coincidence.
          out += '<div class="muted match-place-only">Matches the place ' +
            "you named, not the product \u2014 published activity there, " +
            "not a source for what you asked for.</div>";
        }
        if (f.retrieved_at) {
          out += '<div class="muted">Retrieved ' +
            escapeHtml(f.retrieved_at) + "</div>";
        }
        out += "</div>";
      });
      out += "</div>";
    }

    if (searched.length) {
      // What was SEARCHED, and what it held. A source that was asked
      // and held nothing relevant says so, so a reader can tell "nothing
      // was published about that" from "we never looked".
      out += '<div class="notice notice-live-searched"><strong>' +
        "Searched for you: </strong>" +
        searched.map(function (s) {
          return escapeHtml((s.source || s.provider || "unknown") +
            " \u2014 " + searchedHolding(s));
        }).join("; ") + "</div>";
    }

    if (degraded.length) {
      // Honesty about what did NOT answer. A source that failed is named
      // with its reason, and the answer is marked partial rather than
      // quietly padded with demonstration data.
      out += '<div class="notice notice-live-degraded"><strong>' +
        (result.live_partial ? "Partial result. " : "") +
        "These sources did not answer: " +
        degraded.map(function (d) {
          return escapeHtml((d.provider || "unknown") +
            (d.reason ? " (" + d.reason + ")" : ""));
        }).join(", ") + "</div>";
    }

    out += "</div>";
    return out;
  }

  function loadLanding() {
    api("/api/meta").then(function (meta) {
      if (meta) { metaInfo = meta; }

      // The server owns the gate. If it says an invitation is required,
      // the sign-up form asks for one; if not, the field is hidden rather
      // than left on screen collecting a code the server ignores. The
      // field is visible by default, so a failure to load the metadata
      // leaves the user with somewhere to type their code.
      var inviteField = $("su-invite").closest(".field");
      if (inviteField && meta) {
        inviteField.hidden = !meta.invitation_required;
      }
      // The server names the field; the page uses its wording rather
      // than inventing one.
      var inviteLabel = meta.registration && meta.registration.invitation_field_label;
      if (inviteLabel) {
        var label = $("su-invite").closest(".field").querySelector("span");
        if (label) { label.textContent = inviteLabel; }
      }

      var grid = $("plan-grid");
      if (!grid || !meta) { return; }

      var symbol = meta.currency_symbol || "\u00a3";
      var plans = meta.plans || [];

      $("stat-agents").textContent = meta.agent_count || 16;

      if (!plans.length) {
        grid.innerHTML = "";
        return;
      }

      var featured = plans.length > 1 ? plans[1] : plans[0];

      grid.innerHTML = plans.map(function (plan) {
        var isFeatured = plan.id === featured.id;
        // Whether the plan is being charged right now. The API owns that
        // answer: during the launch nothing is charged, and the card must
        // not show a period beside a price that is not being taken.
        var charged = plan.charged !== false;
        var cycle = charged
          ? (plan.billing_interval === "month" ? "per month" : "per year")
          : "free for everyone for now";
        var badge = charged
          ? ""
          : '<span class="tag">Free for now</span>';
        var inviteNote = plan.invitation_required
          ? '<li>Invitation code required</li>'
          : "";
        return '<div class="plan-card' + (isFeatured ? " featured" : "") + '">' +
          '<div class="plan-name">' + escapeHtml(plan.label) + " " + badge +
          "</div>" +
          '<div class="plan-price">' + escapeHtml(symbol) +
            escapeHtml(Number(plan.amount).toFixed(0)) + "</div>" +
          // The cycle line carries NO trailing currency code. The amount
          // above is already symbolised, so "GBP" beside it says the
          // same thing twice and reads like a database field. The API
          // still publishes the currency; only this rendering drops it.
          '<div class="plan-cycle">' + escapeHtml(cycle) +
          "</div>" +
          '<p class="plan-desc">' + escapeHtml(plan.description) + "</p>" +
          "<ul>" +
            "<li>The whole core specialist panel, included</li>" +
            "<li>Personal or business workspace</li>" +
            "<li>Approval-gated actions, never auto-executed</li>" +
            "<li>One-off plan estimates quoted separately</li>" +
            inviteNote +
          "</ul>" +
          '<button class="btn ' + (isFeatured ? "btn-primary" : "") +
            '" data-go="signup">Start with ' + escapeHtml(plan.label) +
          "</button>" +
        "</div>";
      }).join("");

      // The launch banner. The API owns the wording, so the page cannot
      // claim something is free when the server is charging for it.
      var launch = meta.launch;
      var banner = $("launch-note");
      if (banner) {
        if (launch && launch.free_for_all) {
          banner.hidden = false;
          banner.textContent = launch.notice || "";
        } else {
          banner.hidden = true;
        }
      }

      var foot = $("plan-foot");
      if (foot) {
        foot.innerHTML = (launch && launch.free_for_all
          ? "Nothing is charged during the launch: every plan is free for " +
            "everyone for now, and the subscription plans start charging " +
            "when pricing is set. "
          : "Amounts are the recurring subscription plan for routine usage " +
            "of the core panel. ") +
          "A one-off estimate of what a plan itself will cost is quoted " +
          "separately and is never added to the subscription; premium or " +
          "commissioned specialist fees are shown on their own line.";
      }
    }).catch(function () {
      var grid = $("plan-grid");
      if (grid) {
        grid.innerHTML = '<p class="muted">Plan details are unavailable ' +
          "right now.</p>";
      }
    });
  }

  //
  // The image reel scrolls with a -50% translation, so the track needs its
  // contents twice for the loop to be seamless. The second copy is marked
  // aria-hidden so a screen reader is not told the same thing twice.
  function duplicateReel() {
    var track = qs(".reel-track");
    if (!track || track.dataset.doubled === "1") { return; }
    var cards = Array.prototype.slice.call(track.children);
    cards.forEach(function (card) {
      var copy = card.cloneNode(true);
      copy.setAttribute("aria-hidden", "true");
      track.appendChild(copy);
    });
    track.dataset.doubled = "1";
  }

  function start() {
    bind();
    renderExamples();
    duplicateReel();
    loadLanding();
    api("/api/auth/session").then(function (data) {
      if (data && data.authenticated) {
        applySession(data);
        goto("app");
        bootstrap();
        return;
      }
      var name = (window.location.hash || "").replace(/^#\/?/, "");
      goto(name || "landing");
    }).catch(function () { goto("landing"); });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();

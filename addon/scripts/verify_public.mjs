/**
 * End-to-end verification of the PUBLIC web surface.
 *
 * Everything here goes through the public hostname, with browser-like
 * headers. That is the point: a Quick Tunnel forwards to the local port
 * but the browser's Origin is the public host, and the session cookie
 * has to arrive with Secure over https.
 *
 * Checks:
 *   1. the landing page and its assets are served
 *   2. a foreign Origin is refused (the origin guard survives the proxy)
 *   3. the same-origin browser Origin is allowed
 *   4. registration works, sets an HttpOnly + Secure session cookie
 *   5. a signed-in read works
 *   6. a signed-in write works (profile update)
 *   7. a CSRF-less write is refused
 *   8. the account cannot reach another account's data
 *   9. the local privileged surface (8810) is NOT reachable through this
 *      tunnel - it must not be published
 *  10. registration is INVITATION-ONLY: no code is refused, a wrong code
 *      is refused, a valid code works
 *  11. the invitation administration routes are not published
 */
const PUBLIC = process.argv[2];
if (!PUBLIC) {
  console.error("usage: node verify_public.mjs <public-base-url>");
  process.exit(2);
}

// The machine surface, used ONLY to mint a code for the test registration.
// It is loopback-only and is never published through the tunnel - which is
// exactly why minting there is safe and minting over the public URL is
// not possible.
const LOCAL = process.env.AC_LOCAL_BASE || "http://127.0.0.1:8810";

let passed = 0;
const failed = [];

function check(label, condition, detail) {
  if (condition) {
    passed++;
    console.log(`[PASS] ${label}`);
  } else {
    failed.push(label);
    console.log(`[FAIL] ${label}` + (detail ? ` :: ${detail}` : ""));
  }
}

/** A cookie jar + CSRF holder, so we behave like a browser session. */
class Session {
  constructor(base) {
    this.base = base;
    this.cookies = new Map();
    this.csrf = "";
  }

  cookieHeader() {
    return Array.from(this.cookies.entries())
      .map(([k, v]) => `${k}=${v}`)
      .join("; ");
  }

  async request(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (options.origin !== undefined) {
      headers["Origin"] = options.origin;
    }
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (this.cookies.size) {
      headers["Cookie"] = this.cookieHeader();
    }
    if (options.csrf !== false && this.csrf &&
        (options.method || "GET") === "POST") {
      headers["X-CSRF-Token"] = this.csrf;
    }
    const resp = await fetch(this.base + path, {
      method: options.method || "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      redirect: "manual",
    });
    const setCookies = resp.headers.getSetCookie
      ? resp.headers.getSetCookie()
      : [];
    let secureSeen = false;
    let httpOnlySeen = false;
    for (const raw of setCookies) {
      const [pair, ...attrs] = raw.split(";");
      const eq = pair.indexOf("=");
      const name = pair.slice(0, eq).trim();
      const value = pair.slice(eq + 1).trim();
      this.cookies.set(name, value);
      const attrText = attrs.join(";").toLowerCase();
      if (name === "ac_session") {
        if (attrText.includes("httponly")) { httpOnlySeen = true; }
        if (attrText.includes("secure")) { secureSeen = true; }
      }
      if (name === "ac_csrf") { this.csrf = value; }
    }
    const text = await resp.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
    return { status: resp.status, data, secureSeen, httpOnlySeen };
  }
}

async function mintInvite(label) {
  const resp = await fetch(LOCAL + "/api/invites", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ label, max_uses: 0 }),
  });
  if (!resp.ok) {
    throw new Error(
      "Could not mint an invitation from " + LOCAL + ": " + resp.status
    );
  }
  const data = await resp.json();
  if (!data || !data.code) {
    throw new Error("The local surface returned no invitation code.");
  }
  return data.code;
}

(async function run() {
  console.log(`Verifying ${PUBLIC}\n`);

  // Registration is invitation-only, so the ordinary sign-up checks below
  // need a code as well. It is minted from the LOOPBACK machine surface,
  // never over the tunnel.
  const inviteCode = await mintInvite("public verifier");

  // -- 1. the static surface -----------------------------------------
  const anon = new Session(PUBLIC);
  const landing = await anon.request("/", { origin: PUBLIC });
  check("the landing page is served over the public URL",
    landing.status === 200, `got ${landing.status}`);
  check("the landing page is HTML",
    typeof landing.data === "string" && landing.data.includes("Mosaic Agent Concierge"),
    "body did not look like the landing page");

  for (const asset of ["/app.js", "/style.css"]) {
    const r = await anon.request(asset, { origin: PUBLIC });
    check(`the asset ${asset} is served`, r.status === 200, `got ${r.status}`);
  }

  // -- 2. the origin guard survives the proxy ------------------------
  const foreign = await anon.request("/api/health", { origin: "https://evil.example" });
  check("a foreign browser origin is refused with 403",
    foreign.status === 403, `got ${foreign.status}`);

  // -- 3. the same-origin browser request is allowed -----------------
  const same = await anon.request("/api/health", { origin: PUBLIC });
  check("a same-origin browser request is allowed",
    same.status === 200, `got ${same.status}`);

  // -- 4. registration ------------------------------------------------
  const email = `probe-${Date.now()}-${Math.floor(Math.random() * 1e6)}@example.com`;
  const reg = await anon.request("/api/auth/register", {
    method: "POST",
    origin: PUBLIC,
    body: { email, password: "correct horse battery", kind: "individual",
            display_name: "Public Probe", invite_code: inviteCode },
  });
  check("registration works over the public URL",
    reg.status === 201, `got ${reg.status} ${JSON.stringify(reg.data)}`);
  check("the session cookie is HttpOnly", reg.httpOnlySeen,
    "no HttpOnly on ac_session");
  check("the session cookie is Secure over https", reg.secureSeen,
    "no Secure on ac_session");
  check("registration returns a CSRF token in the body",
    !!(reg.data && reg.data.csrf_token), "no csrf_token in the body");
  check("registration sets the CSRF cookie", !!anon.csrf, "no ac_csrf cookie");

  // -- 5. a signed-in read --------------------------------------------
  const session = await anon.request("/api/auth/session", { origin: PUBLIC });
  check("the session endpoint reports the signed-in account",
    session.status === 200 && session.data && session.data.authenticated === true,
    `got ${session.status}`);

  const profile = await anon.request("/api/profile", { origin: PUBLIC });
  check("a signed-in account can read its profile",
    profile.status === 200 && profile.data && profile.data.fields,
    `got ${profile.status}`);

  // -- 6. a signed-in write -------------------------------------------
  const write = await anon.request("/api/profile", {
    method: "POST",
    origin: PUBLIC,
    body: { fields: { departure_city: "Public City" } },
  });
  check("a signed-in account can write its profile",
    write.status === 200, `got ${write.status} ${JSON.stringify(write.data)}`);

  const reread = await anon.request("/api/profile", { origin: PUBLIC });
  check("the write is readable back",
    reread.status === 200 &&
      reread.data.fields.departure_city === "Public City",
    `got ${reread.data && reread.data.fields && reread.data.fields.departure_city}`);

  // -- 7. CSRF is enforced --------------------------------------------
  const noCsrf = await anon.request("/api/profile", {
    method: "POST",
    origin: PUBLIC,
    csrf: false,
    body: { fields: { departure_city: "Hacked" } },
  });
  check("a write without the CSRF token is refused with 403",
    noCsrf.status === 403, `got ${noCsrf.status}`);

  // -- 8. the account cannot see another account's data ---------------
  const other = new Session(PUBLIC);
  const otherInvite = await mintInvite("public verifier - second account");
  const reg2 = await other.request("/api/auth/register", {
    method: "POST",
    origin: PUBLIC,
    body: { email: `probe2-${Date.now()}@example.com`,
            password: "correct horse battery", kind: "business",
            display_name: "Other Probe", organisation: "Other Ltd",
            invite_code: otherInvite },
  });
  check("a second account can register", reg2.status === 201, `got ${reg2.status}`);

  const otherProjects = await other.request("/api/projects", { origin: PUBLIC });
  check("the second account sees only its own projects",
    otherProjects.status === 200 &&
      (otherProjects.data.projects || []).every(
        (p) => p.account_id !== "local" && p.account_id !== undefined),
    JSON.stringify((otherProjects.data && otherProjects.data.projects) || [])
      .slice(0, 200));

  const firstProjects = await anon.request("/api/projects", { origin: PUBLIC });
  check("the first account sees only its own projects",
    firstProjects.status === 200 &&
      (firstProjects.data.projects || []).every(
        (p) => p.account_id !== "local" && p.account_id !== undefined),
    JSON.stringify((firstProjects.data && firstProjects.data.projects) || [])
      .slice(0, 200));

  // -- 9. the privileged local surface is not published ----------------
  // The local surface (8810) is the machine's owner: no session needed,
  // both workspaces, and it reports its own counts in /api/health. The
  // web surface (8811) is session-authenticated and one workspace per
  // account. The tunnel must point at the SECOND one, and these checks
  // are what prove which surface is actually published.
  const stranger = new Session(PUBLIC);
  const strangerHealth = await stranger.request("/api/health", { origin: PUBLIC });
  check("a signed-out visitor gets no account counts in /api/health",
    strangerHealth.status === 200 &&
      strangerHealth.data.projects === undefined &&
      strangerHealth.data.workspace === undefined,
    `got ${JSON.stringify(strangerHealth.data).slice(0, 160)}`);

  const strangerControl = await stranger.request("/api/control-centre", {
    origin: PUBLIC,
  });
  check("the privileged control-centre route is refused without a session",
    strangerControl.status === 401,
    `got ${strangerControl.status} - the tunnel must point at the web surface`);

  // An individual account lives in the personal workspace and cannot
  // reach the business one. That refusal only happens on the WEB
  // surface; the local surface owns both workspaces.
  const crossWorkspace = await anon.request("/api/profile?mode=business", {
    origin: PUBLIC,
  });
  check("an individual account cannot reach the business workspace",
    crossWorkspace.status === 403,
    `got ${crossWorkspace.status} - the tunnel must point at the web surface`);

  // -- 10. registration is invitation-only ----------------------------
  // The tunnel publishes the WEB surface, and the web surface refuses a
  // registration that does not carry an invitation code. Without this,
  // "anyone with the link can sign up" is not a gate at all.
  const noCode = await new Session(PUBLIC).request("/api/auth/register", {
    method: "POST",
    origin: PUBLIC,
    body: { email: `nocode-${Date.now()}@example.com`,
            password: "correct horse battery", kind: "individual" },
  });
  check("registration without an invitation code is refused",
    noCode.status === 400 || noCode.status === 403,
    `got ${noCode.status}`);

  const wrongCode = await new Session(PUBLIC).request("/api/auth/register", {
    method: "POST",
    origin: PUBLIC,
    body: { email: `badcode-${Date.now()}@example.com`,
            password: "correct horse battery", kind: "individual",
            invite_code: "MOSAIC-XXXX-XXXX-XXXX" },
  });
  check("registration with an unknown invitation code is refused",
    wrongCode.status === 403, `got ${wrongCode.status}`);

  const goodCode = await new Session(PUBLIC).request("/api/auth/register", {
    method: "POST",
    origin: PUBLIC,
    body: { email: `invited-${Date.now()}@example.com`,
            password: "correct horse battery", kind: "individual",
            invite_code: inviteCode },
  });
  check("registration with a valid invitation code succeeds",
    goodCode.status === 201, `got ${goodCode.status}`);

  // -- 11. the invitation administration is not published --------------
  const pubList = await new Session(PUBLIC).request("/api/invites", {
    origin: PUBLIC,
  });
  check("the invitation list is not reachable over the public URL",
    pubList.status === 404, `got ${pubList.status}`);
  const pubMint = await new Session(PUBLIC).request("/api/invites", {
    method: "POST",
    origin: PUBLIC,
    body: { max_uses: 0 },
  });
  check("invitation minting is not reachable over the public URL",
    pubMint.status === 404, `got ${pubMint.status}`);

  const publicMeta = await new Session(PUBLIC).request("/api/meta", {
    origin: PUBLIC,
  });
  check("the public metadata says registration needs an invitation",
    publicMeta.data && publicMeta.data.invitation_required === true,
    `got ${JSON.stringify(publicMeta.data).slice(0, 200)}`);
  check("the public metadata never carries an invitation code",
    !JSON.stringify(publicMeta.data || {}).includes("MOSAIC-"),
    "the metadata leaked a code");

  // -- 12. the concierge still works end to end -----------------------
  const ask = await anon.request("/api/concierge/ask", {
    method: "POST",
    origin: PUBLIC,
    body: { text: "I want to spend two weeks in Cameroon in August." },
  });
  check("the concierge answers over the public URL",
    ask.status === 200 && ask.data && (ask.data.sections || []).length >= 4,
    `got ${ask.status}`);
  check("the answer states that nothing was executed",
    ask.status === 200 && String(ask.data.notice || "").includes("never executes"),
    "no no-execution notice");
  check("the answer carries the synthetic-data notice",
    ask.status === 200 && String(ask.data.demo_notice || "").includes("Demonstration"),
    "no demo notice");

  // -- 11. the subscription model over the public URL -----------------
  // The three kinds of money must be distinct, and the plan catalogue
  // must be published so the browser maps it rather than computing one.
  const meta = await anon.request("/api/meta", { origin: PUBLIC });
  const plans = (meta.data && meta.data.plans) || [];
  const individual = plans.find((p) => p.id === "individual");
  const business = plans.find((p) => p.id === "business");
  check("the API publishes the plan catalogue",
    meta.status === 200 && individual && business,
    `got ${meta.status} ${JSON.stringify(plans).slice(0, 200)}`);
  check("the API publishes the launch state",
    meta.data?.launch?.free_for_all === true &&
      meta.data?.launch?.monthly_payment === false,
    `got ${JSON.stringify(meta.data?.launch)}`);
  check("no plan is being charged during the launch",
    plans.every((p) => p.charged === false && Number(p.amount) === 0),
    `got ${JSON.stringify(plans).slice(0, 300)}`);
  check("the individual plan covers the personal workspace",
    individual && (individual.workspace_modes || []).includes("personal") &&
      individual.billing_interval === "month",
    `got ${JSON.stringify(individual)}`);
  check("the business plan covers the business workspace",
    business && (business.workspace_modes || []).includes("business") &&
      business.billing_interval === "month",
    `got ${JSON.stringify(business)}`);
  check("the API publishes no free/pro split",
    meta.data?.free_plan === undefined && meta.data?.pro_plans === undefined,
    `got ${Object.keys(meta.data || {}).join(",")}`);
  const pricing = (ask.data && ask.data.pricing) || {};
  check("the public answer carries the canonical pricing block",
    Boolean(pricing.subscription) && Boolean(pricing.plan_estimate) &&
      Boolean(pricing.agent_fees),
    `got ${JSON.stringify(pricing).slice(0, 200)}`);
  check("the public answer names the subscription plan and charges nothing for it",
    pricing.subscription?.plan === individual?.id &&
      Number(pricing.subscription?.amount) === 0 &&
      pricing.subscription?.charged === false,
    `got ${JSON.stringify(pricing.subscription)}`);
  check("the public answer presents no recurring charge during the launch",
    pricing.subscription?.charged === false &&
      pricing.subscription?.charge_status === "not_charged_during_launch",
    `got ${JSON.stringify(pricing.subscription)}`);
  check("routine work over the public URL adds no premium fee",
    Math.abs(Number(pricing.agent_fees?.total ?? -1)) < 0.01,
    `got ${JSON.stringify(pricing.agent_fees)}`);
  check("the one-off estimate is separate from the subscription plan",
    Number(pricing.plan_estimate?.total) !== Number(individual?.amount) &&
      Number(pricing.plan_estimate?.total) > 0,
    `got ${JSON.stringify(pricing.plan_estimate)}`);

  console.log(`\npassed: ${passed}   failed: ${failed.length}`);
  if (failed.length) {
    failed.forEach((f) => console.log(`  FAILED: ${f}`));
    process.exit(1);
  }
  console.log("all public checks passed");
})().catch((err) => {
  console.error("verification error:", err && err.stack ? err.stack : err);
  process.exit(1);
});

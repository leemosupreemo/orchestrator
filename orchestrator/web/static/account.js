// The hosted app's account screens: your computers, adding one with a code from `orchestrator connect`, and which
// one to open. Rendering and choices live here (no DOM, so they can be tested); app.js wires them to the page.
(function (root) {
  "use strict";

  const HOSTED_ORIGINS = ["https://swift-orch-web-20260923.web.app", "https://swift-orch-web-20260923.firebaseapp.com"];
  const INSTALL_COMMAND = 'pipx install "git+https://github.com/leemosupreemo/orchestrator.git@web-ui"';
  // One step on a Mac: installs what's missing, shows the code to confirm, and starts Orchestrator at login.
  const QUICK_INSTALL_COMMAND = `curl -fsSL ${HOSTED_ORIGINS[0]}/install.sh | sh`;
  // Add a Mac (over SSH) stays hidden until signed app releases are published: install-mac.sh and releases/macos.json
  // must be in this folder first (a test holds the two together). See docs/macos-desktop.md.
  const MAC_APP_RELEASED = false;
  const ENROLL_SCRIPT = "install-mac.sh";
  const PAIR_KEY = "orchestrator_pair_code";
  const MACHINE_KEY = "orchestrator_machine";
  const CODE_LENGTH = 8;
  // The oldest computer this page works well with: orchestrator/account.py's API_VERSION, which a computer reports in
  // its state and its heartbeat. Raise it in the same change that makes the page rely on something newer.
  const REQUIRED_RUNNER_API = 4;
  const UPDATE_HINT = 'When its jobs finish, run `pipx install --force "git+https://github.com/leemosupreemo/orchestrator.git@web-ui"`, then restart Orchestrator.';
  const APP_UPDATE_HINT = "Choose Update Orchestrator in its menu.";
  // What a Mac running the Orchestrator app reports about an update this page asked for.
  const UPDATE_PROGRESS = {
    requested: "Update requested. It starts within a minute.",
    checking: "Looking for an update…",
    downloading: "Downloading the update…",
    waiting_for_work: "An update is ready. It installs when the current work finishes.",
    updating: "Updating…",
    current: "Up to date.",
    failed: "The last update didn't finish. Try again, or open Diagnostics on it.",
    unavailable: "This Mac can't update itself yet: its app has no update feed.",
    cancelling: "Cancelling the update; waiting for this computer to confirm…",
    cancelled: "Update cancelled.",
    expired: "The update request expired.",
  };
  const UPDATE_BUSY = ["requested", "checking", "downloading", "waiting_for_work", "updating", "cancelling"];
  // A Mac that should run unattended (a Mac mini in a closet) reports these; orchestrator/mac_readiness.py has the same.
  const READINESS_FIXES = {
    "auto_login:off": "Turn on automatic login for this user (System Settings › Users & Groups). FileVault must be off.",
    "sleep:on": "Stop it sleeping: `sudo pmset -a sleep 0 disksleep 0`",
    "power_restart:off": "Restart after a power cut: `sudo pmset -a autorestart 1`",
    "xcode_license:not_accepted": "Accept Xcode's license: `sudo xcodebuild -license accept`",
    "login_item:needs_approval": "Allow Orchestrator in System Settings › General › Login Items (once, over Screen Sharing).",
  };
  function readinessFixes(readiness) {
    return Object.entries(readiness || {}).map(([check, state]) => READINESS_FIXES[`${check}:${state}`]).filter(Boolean);
  }

  const escapeHtml = root.Html.escape;

  // What a computer can offer (its inventory summary, sent with the heartbeat): one plain line, and what would slow it
  // down or stop it taking work. Nothing is shown from a summary older than 15 minutes.
  const TOOL_LABELS = {claude: "Claude", codex: "Codex", agy: "Antigravity", gemini: "Gemini CLI", opencode: "OpenCode", pool: "Poolside", ollama: "Ollama"};
  const STALE_OFFER = 15 * 60;
  const MIN_DISK_GB = 15;
  function offerLines(inv, now = Date.now() / 1000) {
    if (!inv || !inv.at || now - inv.at > STALE_OFFER) return {offer: "", problems: []};
    const gb = (v) => `${Math.round(v)} GB`;
    const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
    const tools = inv.tools || [];
    const ready = tools.filter((t) => t.signed_in);
    const ollama = ready.find((t) => t.id === "ollama");
    const names = ready.filter((t) => t.id !== "ollama").map((t) => TOOL_LABELS[t.id] || t.id);
    const models = inv.local_models?.installed || 0;
    const offer = [inv.chip, inv.cores && `${inv.cores} cores`, inv.memory_gb && `${gb(inv.memory_gb)} memory`,
      names.length ? names.join(", ") : "No AI tool signed in",
      ollama && `Ollama (${plural(models, "local model")})`,
      inv.disk_free_gb != null && `${gb(inv.disk_free_gb)} free`].filter(Boolean).join(" · ");
    const busy = inv.busy || {};
    const problems = [
      inv.memory_pressure === "critical" ? "Memory is nearly full" : inv.memory_pressure === "warning" ? "Memory is under pressure" : "",
      inv.swapping ? "Swapping to disk" : "",
      inv.thermal === "throttled" ? "Slowed down by heat" : "",
      inv.power === "battery" ? `On battery${inv.battery != null ? ` (${Math.round(inv.battery)}%)` : ""}` : "",
      inv.low_power ? "Low Power Mode is on" : "",
      inv.disk_free_gb != null && inv.disk_free_gb < MIN_DISK_GB ? `Only ${gb(inv.disk_free_gb)} of disk free` : "",
      busy.builds ? `${plural(busy.builds, "build")} running` : "",
      busy.unity_editors ? "Unity is open" : "",
      ...tools.filter((t) => !t.signed_in).map((t) => `${TOOL_LABELS[t.id] || t.id} isn't signed in`),
    ].filter(Boolean);
    return {offer, problems};
  }

  // When a computer takes jobs from your other computers (its own jobs are never limited). The ids are what the
  // account and orchestrator/admission.py know; only the words are plain. admission.role_refusal is the rule:
  // dedicated has no role limit, personal refuses on battery, background waits for 10 idle minutes, disabled refuses.
  // Whatever the role, a job is only taken when the computer has the memory and disk for it (admission.refusal).
  const ROLES = [
    {id: "dedicated", label: "Whenever available", desc: "Takes jobs whenever it has room."},
    {id: "personal", label: "When plugged in", desc: "Takes jobs only while it is plugged in."},
    {id: "background", label: "When idle", desc: "Takes jobs only after 10 minutes without keyboard or mouse use."},
    {id: "disabled", label: "Never", desc: "Never takes jobs from your other computers."},
  ];
  const roleOf = (m) => ROLES.find((r) => r.id === m.role) || ROLES[1];
  // The choice itself, shown in Computer settings (not on the card).
  function roleControl(m) {
    const current = roleOf(m).id;
    return `<label class="field account-role"><span>Take jobs from my other computers</span>
      <select name="role" data-account-role data-id="${escapeHtml(m.id)}" data-name="${escapeHtml(m.name)}" data-current="${current}">
        ${ROLES.map((r) => `<option value="${r.id}"${r.id === current ? " selected" : ""}>${escapeHtml(r.label)}</option>`).join("")}
      </select></label>
      <ul class="account-role-help muted">${ROLES.map((r) => `<li><strong>${escapeHtml(r.label)}</strong>: ${escapeHtml(r.desc)}</li>`).join("")}</ul>`;
  }

  // Tools whose subscription the computers couldn't recognise (Antigravity, OpenCode, Poolside, an API key), signed in on two
  // or more computers: the person says whether they share one, so usage limits are shared like detected ones.
  function subscriptionRows(machines, now = Date.now() / 1000) {
    const byTool = {};
    for (const m of machines || []) {
      const inv = m.inventory;
      if (!m.online || !inv?.at || now - inv.at > STALE_OFFER) continue;
      for (const t of inv.tools || []) {
        if (t.signed_in && t.kind !== "local" && (t.pool === "unknown" || t.pool === "manual")) (byTool[t.id] ||= []).push(m);
      }
    }
    return Object.entries(byTool).filter(([, list]) => list.length >= 2).map(([tool, list]) => {
      const groups = list.map((m) => m.pool_groups?.[tool] || "");
      return {tool, label: TOOL_LABELS[tool] || tool, machines: list.map((m) => ({id: m.id, name: m.name})),
              shared: !!groups[0] && groups.every((g) => g === groups[0])};
    });
  }

  function renderSubscriptions(machines, now) {
    const rows = subscriptionRows(machines, now);
    if (!rows.length) return "";
    const names = (list) => list.length === 2 ? `${list[0].name} and ${list[1].name}` : `${list.slice(0, -1).map((m) => m.name).join(", ")} and ${list.at(-1).name}`;
    return `<details class="fold account-subscriptions" data-account-expansion="subscriptions"${rows.some((r) => !r.shared) ? " open" : ""}>
      <summary>AI subscriptions</summary>
      <p class="muted">Orchestrator can't tell whether these computers use the same subscription. If they do, say so: when one runs out of usage, the others wait for the reset too.</p>
      <ul class="account-subscription-list">${rows.map((r) => {
        const ids = escapeHtml(r.machines.map((m) => m.id).join(","));
        return `<li><span>${escapeHtml(r.label)} on ${escapeHtml(names(r.machines))}: <strong>${r.shared ? "same subscription" : "not shared"}</strong></span>
          <button type="button" class="btn small ghost" data-account-action="${r.shared ? "pool-unlink" : "pool-link"}" data-tool="${escapeHtml(r.tool)}" data-ids="${ids}">${r.shared ? "Separate subscriptions" : "Same subscription"}</button></li>`;
      }).join("")}</ul>
    </details>`;
  }

  function isHosted(origin = root.location?.origin) {
    if (HOSTED_ORIGINS.includes(origin)) return true;
    try {
      const host = new URL(origin).hostname;
      return host.endsWith(".web.app") || host.endsWith(".firebaseapp.com");
    } catch {
      return false;
    }
  }

  // Google, Apple and GitHub sign-in (Firebase) only work on domains the Firebase project authorizes: the hosted app and
  // "localhost". Not 127.0.0.1, and never a tunnel address, which changes every time the tunnel restarts.
  function providerSignInWorks(loc = root.location) {
    return isHosted(loc?.origin) || loc?.hostname === "localhost";
  }

  // On the hosted app your computers are found through your account, and only through it: a link can't name a backend
  // (?backend=…), because the app sends sign-in tokens to whichever backend it is using.
  function active(loc = root.location) {
    return isHosted(loc?.origin);
  }

  function normalizeCode(value) {
    return String(value || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
  }

  function formatCode(code) {
    return code.length === CODE_LENGTH ? `${code.slice(0, 4)}-${code.slice(4)}` : code;
  }

  // The Orchestrator on this computer, when this page is open on a Mac that runs it (orchestrator/local_connect.py).
  const LOCAL_SERVICE = "http://127.0.0.1:8765";
  const LOCAL_DISCOVERY_STATES = ["detected", "unreachable", "blocked", "timeout", "auth_required"];
  let detectedLocalOrigin = LOCAL_SERVICE;

  function localOrigins() {
    const origins = [LOCAL_SERVICE];
    try {
      const port = root.localStorage?.getItem?.("orchestrator_local_port");
      if (port && /^\d{2,5}$/.test(String(port).trim())) {
        origins.unshift(`http://127.0.0.1:${String(port).trim()}`);
      }
      const extra = root.ORCHESTRATOR_LOCAL_PORTS;
      if (Array.isArray(extra)) {
        for (const p of extra) {
          if (/^\d{2,5}$/.test(String(p).trim())) origins.push(`http://127.0.0.1:${String(p).trim()}`);
        }
      }
    } catch { /* ignore storage errors */ }
    origins.push("http://localhost:8765");
    return [...new Set(origins)];
  }

  // An iPad says it is a Mac; its touch screen says otherwise.
  function mightBeThisMac(nav = root.navigator) {
    return /Mac/.test(nav?.platform || "") && !(nav?.maxTouchPoints > 1);
  }

  function classifyProbeError(err) {
    const name = String(err?.name || "");
    const msg = String(err?.message || "").toLowerCase();
    if (name === "TimeoutError" || name === "AbortError" || msg.includes("timed out") || msg.includes("timeout")) {
      return "timeout";
    }
    if (err instanceof TypeError || msg.includes("blocked") || msg.includes("mixed content") || msg.includes("load failed") || msg.includes("failed to fetch") || msg.includes("networkerror")) {
      return "blocked";
    }
    return "unreachable";
  }

  // Probes local Orchestrator origins and returns structured diagnostics without silently swallowing failure causes.
  async function probeLocal(request = (...args) => root.fetch(...args)) {
    let bestFailure = { ok: false, status: "unreachable", detail: "Couldn't reach Orchestrator on this Mac." };
    const origins = localOrigins();
    for (let i = 0; i < origins.length; i++) {
      const origin = origins[i];
      try {
        const timeoutMs = i === 0 ? 12000 : 4000;
        const signal = typeof AbortSignal !== "undefined" && AbortSignal.timeout ? AbortSignal.timeout(timeoutMs) : undefined;
        const reply = await request(`${origin}/api/local/status`, { cache: "no-store", ...(signal ? { signal } : {}) });
        if (reply.status === 401 || reply.status === 403) {
          bestFailure = { ok: false, status: "auth_required", origin, detail: "Orchestrator on this Mac requires authentication." };
          continue;
        }
        const found = reply.ok ? await reply.json().catch(() => null) : null;
        if (found?.orchestrator === true && typeof found.name === "string") {
          detectedLocalOrigin = origin;
          return {
            ok: true,
            status: "detected",
            origin,
            local: found,
            otherAccount: Boolean(found.machine_id),
          };
        }
      } catch (err) {
        const kind = classifyProbeError(err);
        if (kind === "timeout" || (kind === "blocked" && bestFailure.status === "unreachable")) {
          bestFailure = { ok: false, status: kind, origin, detail: String(err?.message || kind) };
        }
      }
    }
    return bestFailure;
  }

  // null whenever we can't tell (not running, another port, a browser that blocks the check), which never means
  // "not installed".
  async function findLocal(request = (...args) => root.fetch(...args)) {
    const res = await probeLocal(request);
    return res.ok ? res.local : null;
  }

  // Asks this Mac for a connection code; the page confirms it, then the Mac asks its owner.
  async function startLocalConnect(request = (...args) => root.fetch(...args)) {
    const origin = detectedLocalOrigin || LOCAL_SERVICE;
    const signal = typeof AbortSignal !== "undefined" && AbortSignal.timeout ? AbortSignal.timeout(45000) : undefined;
    const reply = await request(`${origin}/api/local/connect`,
      { method: "POST", headers: { "X-Orchestrator-UI": "1" }, ...(signal ? { signal } : {}) });
    const data = await reply.json().catch(() => ({}));
    if (!reply.ok || !data.code) throw new Error(data.error || "Couldn't start connecting. Try again.");
    return data.code;
  }

  // This Mac, if it runs Orchestrator and isn't one of the signed-in account's computers.
  function otherLocal(local, machines) {
    return local && !(machines || []).some((m) => m.id === local.machine_id) ? local : null;
  }

  function renderLocalMac(local, { showOtherDisclosure = false } = {}) {
    const approving = local.pairing === "approving";
    const otherAccount = Boolean(local.machine_id);
    return `<section class="account-local">
        <h2>${escapeHtml(local.name)}</h2>
        <p class="muted">Orchestrator installed · ${otherAccount ? "Connected to another account" : "Not connected"}</p>
        ${["declined", "failed"].includes(local.pairing) && local.error ? `<p class="account-message" role="alert">${escapeHtml(local.error)}</p>` : ""}
        <div class="row gap-8 wrap">
          <button type="button" class="btn primary" data-account-action="connect-local" data-why="Waiting for an answer on your Mac"${approving ? " disabled" : ""}>${approving
            ? "Answer the question on your Mac" : otherAccount ? "Request access" : "Connect this Mac"}</button>
          ${otherAccount && !showOtherDisclosure ? `<button type="button" class="btn ghost" data-account-action="use-different-computer">Connect another computer</button>` : ""}
        </div>
      </section>`;
  }

  // A code from #/connect?code=…, kept for the visit so it survives a full-page sign-in.
  function pendingCode(storage = root.sessionStorage, hash = root.location?.hash || "") {
    const [path, qs] = hash.replace(/^#/, "").split("?");
    const fromLink = path.replace(/^\/+/, "") === "connect" ? normalizeCode(new URLSearchParams(qs || "").get("code")) : "";
    try {
      if (fromLink.length === CODE_LENGTH) storage.setItem(PAIR_KEY, fromLink);
      return normalizeCode(storage.getItem(PAIR_KEY)) || "";
    } catch {
      return fromLink.length === CODE_LENGTH ? fromLink : "";
    }
  }

  function clearPendingCode(storage = root.sessionStorage) {
    try { storage.removeItem(PAIR_KEY); } catch { /* nothing kept */ }
  }

  // Migrate any legacy pre-setup idea into the unified Create draft once, so nothing is lost.
  const IDEA_KEY = "orchestrator_idea";
  const CREATE_DRAFT_KEY = "orchestrator_create_draft";

  function migratePendingIdea(storage = root.localStorage) {
    try {
      const raw = storage.getItem(IDEA_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return null;
      const pitch = String(parsed.pitch || "").trim().slice(0, 600);
      const name = String(parsed.name || "").trim().slice(0, 80);
      const existing = parsed.existing === true;
      if (!pitch && !existing) {
        storage.removeItem(IDEA_KEY);
        return null;
      }
      // Non-destructive: only migrate and remove legacy key when no unified draft exists yet.
      if (storage.getItem(CREATE_DRAFT_KEY)) return null;
      const migrated = {
        draftId: `migrated_${Date.now()}`,
        idempotencyKey: `migrated_${Date.now()}`,
        intent: existing ? { mode: "import" } : { mode: "create", targetProjectName: name, originalRequest: pitch, durableContext: pitch },
        v: { summary: pitch },
        type: "freestyle",
        added: [],
        at: Date.now(),
      };
      storage.setItem(CREATE_DRAFT_KEY, JSON.stringify(migrated));
      storage.removeItem(IDEA_KEY);
      return migrated;
    } catch { /* storage blocked or invalid */ }
    return null;
  }

  // Which computer to open without asking: the one used last, or the only one that can be opened.
  // The computer to open without asking: the one used last when it's reachable, else the first reachable one (the account
  // lists the most recently seen first). The sidebar's Computer menu changes it. Null only when none can be reached.
  function pickMachine(machines, rememberedId) {
    const reachable = (machines || []).filter((m) => m.reachable);
    return reachable.find((m) => m.id === rememberedId) || reachable[0] || null;
  }

  function orderedMachines(machines, rememberedId) {
    const reachable = (machines || []).filter((m) => m.reachable);
    const first = pickMachine(machines, rememberedId);
    if (!first) return [];
    return [first, ...reachable.filter((m) => m.id !== first.id)];
  }

  function ago(seconds, now = Date.now() / 1000) {
    const s = Math.max(0, Math.round(now - seconds));
    if (s < 90) return "just now";
    if (s < 5400) return `${Math.round(s / 60)} min ago`;
    if (s < 129600) return `${Math.round(s / 3600)} h ago`;
    return `${Math.round(s / 86400)} days ago`;
  }

  const outdated = (apiVersion) => (apiVersion || 0) < REQUIRED_RUNNER_API;

  // A check or repair that has run this long without finishing is reported as unavailable, not left "checking" for ever.
  // `connection.checked_at` is when the computer last reported the check (connection_manager `_publish`).
  const CHECK_TIMEOUT = 180;
  const FRESH_SNAPSHOT = 30 * 60;

  // Whether there is saved work to look at, and how old it is. A snapshot is a copy: it says when it was taken and never
  // that it is complete.
  function savedWork(m, now) {
    if (!m.has_snapshot) return {has: false, text: ""};
    const when = m.snapshot_synced_at ? ago(m.snapshot_synced_at, now) : "";
    return {has: true, at: m.snapshot_synced_at || 0,
      text: `Saved work${when ? ` from ${when}` : ""} is read-only and may be out of date.`};
  }

  // The one place that decides what a computer's card says and offers. Three things stay apart: whether it can be
  // reached (state/label), whether saved work can be read when it can't (access), and whether it is fit to take work
  // (issue, only when that stops it being useful). `primary` is the single main action, or null while nothing helps.
  function machineState(m, {now = Date.now() / 1000, browserFailed = false} = {}) {
    const managed = (m.api_version || 0) >= 4;
    const conn = m.connection || {};
    const saved = savedWork(m, now);
    const detail = typeof conn.detail === "string" && conn.detail.trim() ? conn.detail.trim().slice(0, 400) : "";
    const openAction = {action: "open", label: "Open"};
    // An update in progress explains itself, including the stretch where the computer restarts and can't be reached.
    const updateState = m.update_operation?.state || m.update_state;
    const progress = UPDATE_PROGRESS[updateState] && updateState !== "current" ? UPDATE_PROGRESS[updateState] : "";
    if (!m.online) {
      const start = m.updatable ? "Wake it and open Orchestrator to use it from here." : "Start `orchestrator ui --tunnel` on it.";
      const seen = m.last_seen ? `Last seen ${ago(m.last_seen, now)}. ` : "";
      return {id: "offline", label: "Offline", tone: "muted", access: saved.has ? "saved" : "none",
        note: saved.has ? `${seen}${saved.text}` : m.last_seen ? `${seen}${start}` : `Waiting for it to start. ${start}`,
        primary: saved.has ? {action: "open", label: "View saved work"} : null};
    }
    // Only a check that claims to be running can time out; a finished one is simply old.
    const stale = Boolean(conn.checked_at) && now - conn.checked_at > CHECK_TIMEOUT && (conn.state === "checking" || conn.state === "repairing");
    const inProgress = managed && !stale && (m.connection_command_pending || conn.state === "checking" || conn.state === "repairing");
    if (inProgress) {
      const repairing = m.connection_command_pending || conn.state === "repairing";
      return {id: repairing ? "repairing" : "connecting", label: repairing ? "Repairing connection" : "Checking connection",
        tone: "info", access: saved.has ? "saved" : "none", primary: null,
        note: progress || (m.connection_command_pending ? "Repair requested. This usually takes a minute." : detail)};
    }
    if (managed && conn.state === "needs_setup") {
      const url = safeFunnelSetupURL(conn.setup_url);
      return {id: "setup", label: "Setup required", tone: "warn", access: saved.has ? "saved" : "none",
        note: url ? "The Tailscale account owner needs to turn on Funnel once. This finishes by itself when it's on."
          : "Install Tailscale on this computer and sign in, then set up the connection.",
        primary: url ? {href: url, label: "Enable Funnel"} : {action: "setup-funnel", label: "Set up connection"}};
    }
    // An older computer (no connection reports) that is up but not reachable is still connecting; only this browser's own
    // failure to reach it makes that a problem.
    if (browserFailed || stale || (managed && (conn.state === "failed" || !m.reachable))) {
      return {id: "unavailable", label: "Connection unavailable", tone: "warn", access: saved.has ? "saved" : "none",
        note: progress || (browserFailed ? "This browser couldn't reach it. Other connections, such as SSH, may still work."
          : stale ? "The connection check didn't finish."
          : detail || "It is online but can't be reached from the web."),
        primary: managed ? {action: "repair-connection", label: "Fix connection"} : {action: "reset-tunnel", label: "Reconnect"}};
    }
    if (!m.reachable) {
      return {id: "connecting", label: "Connecting", tone: "info", access: saved.has ? "saved" : "none", primary: null,
        note: progress || detail || "It is online and starting its web connection."};
    }
    const issue = executionIssue(m, now);
    // Reachable but running an older Orchestrator: still connected; the card says what to do about it.
    const hint = outdated(m.api_version)
      ? `Running an older Orchestrator${m.version ? ` (${m.version})` : ""}. ${m.updatable ? APP_UPDATE_HINT : UPDATE_HINT}` : "";
    return {id: "connected", label: "Connected", tone: "good", access: "live", issue, note: progress || hint, primary: openAction};
  }

  // Something about the computer itself that makes it little use right now, and so belongs on the card: no AI tool signed
  // in, or too little disk. Battery, busy builds and the like stay in Computer details: they come and go.
  function executionIssue(m, now) {
    const inv = m.inventory;
    if (!m.online || !inv || !inv.at || now - inv.at > STALE_OFFER) return "";
    const tools = inv.tools || [];
    if (!tools.some((t) => t.signed_in)) return "No AI tool is signed in on this computer.";
    if (inv.disk_free_gb != null && inv.disk_free_gb < MIN_DISK_GB) return `Only ${Math.round(inv.disk_free_gb)} GB of disk is free.`;
    return "";
  }

  function code(text) {
    return escapeHtml(text).replace(/`([^`]+)`/g, "<code>$1</code>");
  }

  function cmdCopy(cmd) {
    const safe = escapeHtml(cmd);
    return `<button type="button" class="cmd-copy mono" data-copy-cmd="${safe}" title="Copy command"><span>${safe}</span><svg class="icon icon-xs" aria-hidden="true"><use href="#i-copy"/></svg></button>`;
  }

  function addSteps(pendingCodeValue = "", installCommand = INSTALL_COMMAND) {
    return `<ol class="account-steps">
        <li>Install Orchestrator on the computer with your projects:<pre class="mono" data-cli-install>${escapeHtml(installCommand)}</pre></li>
        <li>On that computer, run ${cmdCopy("orchestrator connect")}. It shows a code.</li>
        <li>Enter the code here:
          <form class="row gap-12 account-code-form" data-account-form="code">
            <input type="text" name="code" required autocomplete="off" autocapitalize="characters" spellcheck="false" maxlength="9"
                   placeholder="ABCD-2345" aria-label="Code from orchestrator connect" value="${escapeHtml(pendingCodeValue ? formatCode(pendingCodeValue) : "")}" class="mono">
            <button type="submit" class="btn primary">Add computer</button>
          </form></li>
        <li>Then start it with ${cmdCopy("orchestrator ui --tunnel")}. It appears here as online.</li>
      </ol>`;
  }

  // A download is offered only for a complete, versioned release, never a guessed URL.
  function macRelease(value) {
    if (!value || !/^\d+\.\d+\.\d+$/.test(value.version || "") || !Number.isSafeInteger(value.build) || value.build < 1
        || !/^[a-f0-9]{40}$/.test(value.commit || "") || !/^\d+\.\d+$/.test(value.minimum_macos || "")) return null;
    for (const arch of ["arm64", "x86_64"]) {
      const artifact = value[arch];
      if (!artifact || !/^[a-f0-9]{64}$/.test(artifact.sha256 || "") || artifact.sha256 === "0".repeat(64)) return null;
      try {
        const url = new URL(artifact.url);
        if (url.protocol !== "https:" || url.username || url.password || !url.pathname.endsWith(".dmg")) return null;
      } catch { return null; }
    }
    return value;
  }

  // Ways in by the person's situation: a new Mac, one that already runs Orchestrator, or one reached over SSH (once
  // released). The same block serves first-time setup and "Add computer". Only one button is primary: installing.
  function renderMacSetup(value, {remote = MAC_APP_RELEASED, local = null, localProbe = null} = {}) {
    const release = macRelease(value);
    const install = escapeHtml(QUICK_INSTALL_COMMAND);
    const failedProbe = !local && localProbe && !localProbe.ok;
    const [a, lead] = (local || failedProbe) ? ["another", ""] : ["a", " primary"];
    const command = `<div class="account-install-command">
          <code class="mono" data-cli-quick>${install}</code>
          <button type="button" class="btn ${release || local || failedProbe ? "ghost" : "primary"} icon-only" data-account-action="copy-cmd" data-cmd="${install}" aria-label="Copy install command" title="Copy install command"><svg class="icon" aria-hidden="true"><use href="#i-copy"/></svg></button>
        </div>`;
    const commandRow = (label, cmd) => {
      const safe = escapeHtml(cmd);
      return `<div class="stack gap-4">
            <span class="t-secondary muted">${escapeHtml(label)}</span>
            <div class="account-install-command">
              <code class="mono">${safe}</code>
              <button type="button" class="btn ghost icon-only" data-account-action="copy-cmd" data-cmd="${safe}" aria-label="Copy ${safe}" title="Copy command"><svg class="icon" aria-hidden="true"><use href="#i-copy"/></svg></button>
            </div>
          </div>`;
    };
    const codeForm = `<p class="muted">Open Terminal on your Mac and run one of these commands.</p>
          <div class="stack gap-12">
            ${commandRow("Connect to this account", "orchestrator connect")}
            ${commandRow("Move from another account", "orchestrator connect --switch")}
          </div>
          <div class="stack gap-4 mt-8">
            <label class="t-secondary muted" for="account-connect-code">Enter your 8-character code</label>
            <form class="row gap-12 account-code-form" data-account-form="code">
              <input id="account-connect-code" type="text" name="code" required autocomplete="off" autocapitalize="characters" spellcheck="false" maxlength="9" placeholder="XXXX-XXXX" aria-label="8-character connection code" class="mono">
              <button type="submit" class="btn">Connect Mac</button>
            </form>
          </div>
          <p class="muted t-secondary">Want to share a Mac without transferring ownership? Invite this account from <strong>Manage computers</strong> on the owner’s account.</p>`;
    const installBody = `<div class="stack" data-mac-downloads>${release ? `
          <div class="row gap-12"><a class="btn${lead}" href="${escapeHtml(release.arm64.url)}">Download (Apple Silicon)</a><a class="btn" href="${escapeHtml(release.x86_64.url)}">Download (Intel)</a></div>
          <p class="muted">Move Orchestrator to Applications, open it and choose Connect this Mac, then confirm in your browser. It shows here once it's ready.</p>
          <details class="fold account-add" data-account-expansion="terminal"><summary>Install using Terminal instead</summary>${command}</details>` : `
          ${command}`}</div>`;
    const manualBody = `<p class="muted">On that Mac, run ${cmdCopy("orchestrator connect")} (or ${cmdCopy("orchestrator connect --switch")} to transfer ownership).</p>`;

    if (local) {
      return `<div class="stack mac-setup">
        ${renderLocalMac(local, { showOtherDisclosure: true })}
        <details class="fold account-add" data-account-expansion="other">
          <summary>Connect a different computer</summary>
          <div class="stack mt-12">
            <details class="fold account-add" data-account-expansion="code"><summary>Enter a connection code</summary>${codeForm}</details>
            <details class="fold account-add" data-account-expansion="install"><summary>Install Orchestrator</summary>${installBody}</details>
            <details class="fold account-add" data-account-expansion="manual-connect"><summary>Manual setup</summary>${manualBody}</details>
            ${remote ? `<details class="fold account-add" data-account-expansion="remote"><summary>Connect a remote Mac</summary>${addMacSteps()}</details>` : ""}
          </div>
        </details>
      </div>`;
    }

    if (failedProbe) {
      const failureMsg = localProbe.status === "blocked"
        ? "Your browser blocked access to Orchestrator on this Mac. Allow local network access or use a connection code below."
        : localProbe.status === "timeout"
          ? "Connection timed out while looking for Orchestrator on this Mac."
          : localProbe.status === "auth_required"
            ? "Orchestrator on this Mac requires authentication."
            : "Couldn’t reach Orchestrator on this Mac. Make sure it’s running.";
      return `<div class="stack mac-setup">
        <section class="account-method">
          <p class="muted" role="status">${escapeHtml(failureMsg)}</p>
          <div class="row gap-8 mt-8">
            <button type="button" class="btn primary" data-account-action="retry-local">Try again</button>
          </div>
        </section>
        <details class="fold account-add" data-account-expansion="code"><summary>Enter a connection code</summary>${codeForm}</details>
        <details class="fold account-add" data-account-expansion="install"><summary>Install Orchestrator</summary>${installBody}</details>
        <details class="fold account-add" data-account-expansion="manual-connect"><summary>Manual setup</summary>${manualBody}</details>
        ${remote ? `<details class="fold account-add" data-account-expansion="remote"><summary>Connect a remote Mac</summary>${addMacSteps()}</details>` : ""}
      </div>`;
    }

    const choices = `<section class="account-method">
          <h2>Connect ${a} Mac that has Orchestrator</h2>
          ${codeForm}
          <details class="fold account-add" data-account-expansion="manual-connect"><summary>Manual setup (Terminal)</summary>${manualBody}</details>
      </section>
      <section class="account-method">
        <h2>Install Orchestrator on ${a} Mac</h2>
        ${installBody}
      </section>
      ${remote ? `<details class="fold account-add" data-account-expansion="remote"><summary>Connect a remote Mac</summary>${addMacSteps()}</details>` : ""}
      <div data-nearby-computers hidden>
        <button type="button" class="btn" data-account-action="find-nearby">Find nearby computers</button>
        <div data-nearby-results aria-live="polite"></div>
      </div>`;
    return `<div class="stack mac-setup">
      ${choices}
    </div>`;
  }

  function shellQuote(value) {
    return /^[A-Za-z0-9_@%+=:,./~-]+$/.test(value) ? value : `'${String(value).replace(/'/g, `'"'"'`)}'`;
  }

  // The one-line command Add a Mac shows; `origin` is the hosted app serving the install script.
  function enrollCommand(token, project, origin) {
    return `curl -fsSL ${origin}/${ENROLL_SCRIPT} | sh -s -- --token ${shellQuote(token)} --project ${shellQuote(project || "PROJECT")}`;
  }

  function addMacSteps() {
    return `<div class="account-steps">
        <p class="muted">For a Mac you reach over SSH, like a Mac mini in a closet. It needs automatic login for the user Orchestrator runs as.</p>
        <form class="row gap-12" data-account-form="enroll">
          <input type="text" name="project" autocomplete="off" spellcheck="false" class="mono" aria-label="Project: a git URL or a folder on that Mac"
                 placeholder="git@github.com:you/app.git or ~/Projects/app">
          <button type="submit" class="btn">Make a command</button>
        </form>
        <div data-enroll-result></div>
      </div>`;
  }

  function renderEnroll(command, secondsLeft) {
    if (secondsLeft <= 0) return `<p class="muted">That command expired. Make a new one.</p>`;
    const minutes = Math.ceil(secondsLeft / 60);
    return `<p>Run this on the Mac, over SSH, as the user Orchestrator should work as. It works once, for ${minutes} more minute${minutes === 1 ? "" : "s"}:</p>
      <pre class="mono" data-enroll-command>${escapeHtml(command)}</pre>
      <button type="button" class="btn small ghost" data-account-action="copy-enroll">Copy</button>`;
  }

  // The host is what identifies a tunnel; the full URL (with any path) stays in the tooltip.
  function hostOf(url) {
    try { return new URL(url).host; } catch { return url || ""; }
  }

  function safeFunnelSetupURL(value) {
    return typeof value === "string" && value.length <= 500 &&
      /^https:\/\/login\.tailscale\.com\/f\/funnel\?node=[A-Za-z0-9_-]{1,200}$/.test(value) ? value : "";
  }

  const PROVIDERS = {funnel: "Tailscale Funnel", cloudflare: "Cloudflare", external: "External connection"};

  function renderTroubleshoot(t) {
    if (!t) return "";
    const endpoint = t.endpoint || t.machine?.endpoint || "";
    const desktopApp = t.machine?.updatable === true;
    if ((t.machine?.api_version || 0) >= 4) return `<div class="account-connection-help"><p>Choose Fix connection to check and repair remote access while Orchestrator keeps running. Set up stable connection uses Tailscale Funnel.</p><p class="muted">Keep the computer awake and connected to the internet.</p></div>`;
    return `<div class="account-connection-help">
      <p>${t.error && t.machine?.online ? "SSH uses a separate connection and may still work. Try Reconnect to renew the web connection." : desktopApp ? "Open Orchestrator on your Mac and turn on Remote access." : "Run <code>orchestrator ui --tunnel</code> on this computer."}</p>
      <ul>
        <li>Keep the computer awake and connected to the internet.</li>
        <li>If it still won’t connect, check your browser’s content blockers.</li>
      </ul>
      ${endpoint ? `<p><code class="account-address" title="${escapeHtml(endpoint)}">${escapeHtml(hostOf(endpoint))}</code></p>
        <a class="btn small ghost" href="${escapeHtml(endpoint)}" target="_blank" rel="noopener">Open connection ↗</a>` : ""}
      ${desktopApp ? "" : `<button type="button" class="btn small ghost" data-account-action="copy-cmd" data-cmd="orchestrator ui --tunnel">Copy start command</button>`}
    </div>`;
  }

  function primaryButton(m, primary) {
    if (!primary) return "";
    if (primary.href) return `<a class="btn small primary" href="${escapeHtml(primary.href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(primary.label)} ↗</a>`;
    return `<button type="button" class="btn small primary" data-account-action="${primary.action}" data-id="${escapeHtml(m.id)}" data-name="${escapeHtml(m.name)}">${escapeHtml(primary.label)}</button>`;
  }

  // One flat menu per computer: its settings, its details, the ways to repair or update it, and removing it last. What
  // the card already offers as its main action is not offered twice.
  function machineMenu(m, state) {
    const managed = (m.api_version || 0) >= 4;
    const id = `data-id="${escapeHtml(m.id)}" data-name="${escapeHtml(m.name)}"`;
    const item = (action, label, {why = "", danger = false} = {}) =>
      `<button type="button" class="btn small ${danger ? "danger" : "ghost"}" data-account-action="${action}" ${id}${why ? ` disabled data-why="${escapeHtml(why)}"` : ""}>${escapeHtml(label)}</button>`;
    const main = state.primary?.action || "";
    const updateState = m.update_operation?.state || m.update_state;
    const canUpdate = m.updatable && m.online && !UPDATE_BUSY.includes(updateState);
    const fixes = readinessFixes(m.readiness);
    const pending = Boolean(m.connection_command_pending);
    const entries = [
      item("show-settings", "Computer settings"),
      item("show-details", "Computer details"),
      m.online && main !== "open" ? item("open", m.reachable ? "Open" : m.has_snapshot ? "View saved work" : "Open anyway") : "",
      m.online && managed && main !== "repair-connection" ? item("repair-connection", "Fix connection", {why: pending ? "A repair is already requested" : ""}) : "",
      m.online && managed && main !== "setup-funnel" && !state.primary?.href ? item("setup-funnel", "Set up stable connection", {why: pending ? "A repair is already requested" : ""}) : "",
      m.online && !managed && main !== "reset-tunnel" ? item("reset-tunnel", "Reconnect") : "",
      m.online ? item("show-help", "Connection help") : "",
      canUpdate && main !== "update" ? item("update", "Update Orchestrator") : "",
      fixes.length ? item("show-readiness", "Unattended setup") : "",
    ].filter(Boolean);
    return `<details class="more account-machine-more" data-account-expansion="${escapeHtml(m.id)}:more">
      <summary class="btn small ghost icon-only more-icon-btn" aria-label="Options for ${escapeHtml(m.name)}" title="Options"><svg class="icon icon-sm" aria-hidden="true"><use href="#i-more"/></svg></summary>
      <div class="more-menu account-machine-menu">${entries.join("")}<hr>${item("remove", "Remove computer", {danger: true})}</div>
    </details>`;
  }

  function machineCard(m, {troubleshoot = null, now} = {}) {
    const browserFailed = troubleshoot?.machine?.id === m.id;
    const state = machineState(m, {now, browserFailed});
    const policy = roleOf(m).label;
    const shared = Boolean(m.shared || m.access_role === "member");
    return `<article class="account-machine ${m.online ? "is-online" : "is-offline"}${state.tone === "warn" || state.issue ? " needs-you" : ""}" data-machine-state="${state.id}"${shared ? ' data-shared="true"' : ""}>
      <div class="account-machine-heading">
        <div class="account-machine-title"><svg class="icon account-machine-icon" aria-hidden="true"><use href="#i-terminal"/></svg><strong>${escapeHtml(m.name)}</strong></div>
        ${shared ? "" : machineMenu(m, state)}
      </div>
      <p class="account-status ${state.tone}" role="status">${escapeHtml(state.label)}${shared ? " · Shared with you" : ""}</p>
      ${state.note ? `<p class="muted account-machine-meta account-machine-note">${code(state.note)}</p>` : ""}
      ${state.issue ? `<p class="account-machine-problems">${escapeHtml(state.issue)}</p>` : ""}
      ${shared ? (m.shared_by ? `<p class="muted account-machine-meta">Shared by ${escapeHtml(m.shared_by)}</p>` : "") : `<p class="muted account-machine-meta account-machine-policy">Takes jobs from your other computers: <strong>${escapeHtml(policy)}</strong></p>`}
      ${state.primary ? `<div class="account-machine-actions">${primaryButton(m, state.primary)}</div>` : ""}
    </article>`;
  }

  function renderInvitations(invitations) {
    if (!Array.isArray(invitations) || !invitations.length) return "";
    const cards = invitations.map((inv) => `<article class="account-machine" data-invite-id="${escapeHtml(inv.machine_id)}">
      <div class="account-machine-heading">
        <div class="account-machine-title"><svg class="icon account-machine-icon" aria-hidden="true"><use href="#i-terminal"/></svg><strong>${escapeHtml(inv.name || "Computer")}</strong></div>
      </div>
      <p class="muted">You've been invited to use this computer${inv.owner_email ? ` by ${escapeHtml(inv.owner_email)}` : ""}.</p>
      <div class="account-machine-actions"><button type="button" class="btn primary" data-account-action="accept-invite" data-id="${escapeHtml(inv.machine_id)}">Accept access</button></div>
    </article>`).join("");
    return `<section class="stack" aria-label="Computers available to you"><h2 class="t-section">Computers available to you</h2><div class="account-machines">${cards}</div></section>`;
  }

  // Computer settings (a dialog): the one setting there is, and what it does and doesn't govern.
  function renderComputerSettings(m) {
    return `<p class="muted">Choose when <strong>${escapeHtml(m.name)}</strong> may take jobs sent from your other computers.
      Its own jobs are never limited by this.</p>
      ${roleControl(m)}
      <p class="muted">Whichever you choose, it only takes a job when it has enough free memory and disk space.</p>`;
  }

  // Computer details (a dialog): everything technical, read-only, with how old each part is.
  function renderComputerDetails(m, now) {
    const conn = m.connection || {};
    const {offer, problems} = m.online ? offerLines(m.inventory, now) : {offer: "", problems: []};
    const saved = savedWork(m, now);
    const provider = PROVIDERS[conn.provider] || "";
    const row = (label, value) => value ? `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>` : "";
    return `<dl class="account-details">
      ${row("Status", machineState(m, {now}).label)}
      ${row("Last seen", m.last_seen ? ago(m.last_seen, now) : "")}
      ${row("Operating system", m.os)}
      ${row("Orchestrator", m.version ? `Version ${m.version}` : "")}
      ${row("This computer", offer || (m.online ? "Not reported recently" : "Not available while it is offline"))}
      ${row("Connection", [provider, conn.detail, conn.checked_at ? `checked ${ago(conn.checked_at, now)}` : ""].filter(Boolean).join(" · "))}
      ${row("Address", m.endpoint ? hostOf(m.endpoint) : "")}
      ${row("Saved work", saved.has ? saved.text : "No saved work from this computer yet.")}
      ${row("Right now", problems.join(" · "))}
      ${row("Added", m.added_with_command ? "With a command" : "")}
    </dl>`;
  }

  function renderReadiness(m) {
    const fixes = readinessFixes(m.readiness);
    return `<p class="muted">To run unattended, ${fixes.length === 1 ? "one setting needs" : `${fixes.length} settings need`} changing on this computer:</p>
      <ul>${fixes.map((fix) => `<li>${code(fix)}</li>`).join("")}</ul>`;
  }

  function renderConnectionHelp(m, troubleshoot) {
    const help = troubleshoot?.machine?.id === m.id ? troubleshoot : {machine: m, endpoint: m.endpoint};
    return `${m.reachable && outdated(m.api_version) ? `<p class="muted">${code(`This computer runs an older Orchestrator${m.version ? ` (${m.version})` : ""}. ${m.updatable ? APP_UPDATE_HINT : UPDATE_HINT}`)}</p>` : ""}${renderTroubleshoot(help)}`;
  }

  // The computer screens come before any computer is open, so the app's own header isn't there to say where you are.
  const ACCOUNT_BAR = `<header class="account-bar"><span class="brand-mark" aria-hidden="true"></span><span>Orchestrator</span></header>`;

  function initials(displayName, email) {
    const words = String(displayName || "").trim().split(/\s+/).filter(Boolean);
    const letters = words.length > 1 ? words[0][0] + words[words.length - 1][0] : (words[0] || email || "?")[0];
    return letters.toUpperCase();
  }

  function profileIdentity(email, displayName) {
    return `<span class="account-profile-who">${displayName ? `<strong>${escapeHtml(displayName)}</strong>` : ""}<span class="muted">${escapeHtml(email)}</span></span>`;
  }

  // Navigation only: every row goes somewhere or does one thing. Settings live on their own views (renderSettings).
  function renderProfileMenu({email = "", displayName = ""}) {
    const avatar = escapeHtml(initials(displayName, email));
    return `<details class="more account-profile" data-account-expansion="profile">
            <summary class="btn ghost icon-only account-profile-trigger" aria-label="Profile" title="Profile" data-profile-avatar>${avatar}</summary>
            <div class="more-menu account-profile-menu">
              <div class="account-profile-identity"><span class="account-avatar" aria-hidden="true" data-profile-avatar>${avatar}</span>${profileIdentity(email, displayName)}</div>
              <hr>
              <button type="button" class="btn" data-account-action="open-settings">Account settings</button>
              <button type="button" class="btn" data-account-action="open-preferences">Preferences</button>
              <hr>
              <a class="btn" href="/guide.html" target="_blank" rel="noopener noreferrer" data-account-action="documentation">Documentation</a>
              <button type="button" class="btn" data-account-action="support">Contact support</button>
              <hr>
              <button type="button" class="btn account-sign-out" data-account-action="sign-out">Sign out</button>
            </div>
          </details>`;
  }

  // The "settings" (who you are) and "preferences" (how this device behaves) views of the computers screen.
  function renderSettings(panel, {email = "", displayName = ""} = {}) {
    const title = panel === "preferences" ? "Preferences" : "Account settings";
    const body = panel === "preferences" ? `<label class="field">Appearance
          <select data-account-theme>
            <option value="system">System</option>
            <option value="light">Light</option>
            <option value="dark">Dark</option>
          </select></label>
        <div class="field">On this device<button type="button" class="btn" data-account-action="notifications" data-profile-notifications>Notifications</button></div>`
      : `<div class="account-profile-identity"><span class="account-avatar" aria-hidden="true" data-profile-avatar>${escapeHtml(initials(displayName, email))}</span>${profileIdentity(email, displayName)}</div>
        <div class="field">Avatar on this device
          <div class="profile-avatars" role="group" aria-label="Choose an avatar">
            <button type="button" data-account-action="avatar" data-avatar="🌟" aria-label="Star">🌟</button>
            <button type="button" data-account-action="avatar" data-avatar="🌱" aria-label="Sprout">🌱</button>
            <button type="button" data-account-action="avatar" data-avatar="🐱" aria-label="Cat">🐱</button>
            <button type="button" data-account-action="avatar" data-avatar="🚀" aria-label="Rocket">🚀</button>
            <button type="button" data-account-action="avatar" data-avatar="" aria-label="Use initials">Initials</button>
          </div>
          <label class="btn">Upload image<input type="file" accept="image/png,image/jpeg,image/webp" data-avatar-upload hidden></label>
        </div>`;
    return `${ACCOUNT_BAR}<div class="signin-wrap"><div class="signin-card account-card">
      <div class="topbar-title-row account-title-row">
        <button type="button" class="back-link account-back" data-account-action="close-panel" aria-label="Back to your computers" title="Back to your computers"><svg class="icon" aria-hidden="true"><use href="#i-chevron"/></svg></button>
        <h1 class="account-title">${title}</h1>
      </div>
      <div class="stack gap-16">${body}</div>
    </div></div>`;
  }

  // `back`: the computer this page was opened from (Manage computers...), shown as a way back to it.
  function renderMachines(machines, {invitations = [], email = "", displayName = "", message = "", troubleshoot = null, now = Date.now() / 1000, macAppReleased = MAC_APP_RELEASED, release = null, local = null, localProbe = null, localSearching = false, back = "", loadError = false} = {}) {
    const failedLoad = loadError || !Array.isArray(machines);
    const list = Array.isArray(machines) ? machines : [];
    const invites = Array.isArray(invitations) ? invitations : [];
    const rows = list.map((m) => machineCard(m, {troubleshoot, now})).join("");
    const inviteSection = renderInvitations(invites);
    const here = failedLoad ? null : otherLocal(local, list); // without the list, we can't say whose it is
    const searchingNotice = !failedLoad && localSearching && !here ? `<p class="muted account-searching" role="status">Looking for Orchestrator…</p>` : "";
    const unmatchedTrouble = troubleshoot && !list.some((m) => troubleshoot.machine?.id === m.id);
    const heading = failedLoad ? "Couldn't load your computers" : list.length ? "Your computers" : invites.length ? "Computers available to you" : here ? "Connect this Mac" : "Connect a computer";
    const emptyBody = localSearching && !here
      ? searchingNotice
      : renderMacSetup(release, {remote: macAppReleased, local: here, localProbe});
    return `${ACCOUNT_BAR}<div class="signin-wrap"><div class="signin-card account-card">
      <div>
        <div class="topbar-title-row account-title-row">
          ${back ? `<button type="button" class="back-link account-back" data-account-action="back-to-app" aria-label="Back to ${escapeHtml(back)}" title="Back to ${escapeHtml(back)}"><svg class="icon" aria-hidden="true"><use href="#i-chevron"/></svg></button>` : ""}
          <h1 class="account-title">${heading}</h1>
          ${renderProfileMenu({email, displayName})}
        </div>
        ${failedLoad || list.length ? `<p class="muted account-sub">${failedLoad
          ? "Your computers couldn't be retrieved right now."
          : "Orchestrator is installed on these connected computers."}</p>` : ""}
        ${unmatchedTrouble ? renderTroubleshoot(troubleshoot) : (message && !troubleshoot ? `<p class="account-message" role="alert">${code(message)}</p>` : "")}
      </div>
      ${failedLoad ? `<div class="row gap-12"><button type="button" class="btn primary" data-account-action="refresh">Try again</button></div>`
        : (list.length || invites.length) ? `${searchingNotice}${here ? renderLocalMac(here) : ""}${inviteSection}${list.length ? `<div class="account-machines">${rows}</div>${renderSubscriptions(list, now)}` : ""}
        <details class="fold account-add" data-account-expansion="add"><summary>Add computer</summary>${renderMacSetup(release, {remote: macAppReleased, localProbe: !here ? localProbe : null})}</details>` : emptyBody}
    </div></div>`;
  }

  // A snapshot has only a job's stored status: shown in the app's words and its status colours.
  const SNAPSHOT_STATUS = {completed: ["done", "Completed"], done: ["done", "Completed"], failed: ["failed", "Failed"],
    "human-needed": ["attention", "Needs you"], "review-needed": ["attention", "Ready for review"]};
  function snapshotPill(status) {
    const plain = String(status || "planned").replace(/[-_]/g, " ");
    const [tone, label] = SNAPSHOT_STATUS[status] || ["", plain[0].toUpperCase() + plain.slice(1)];
    return `<span class="pill ${tone}">${escapeHtml(label)}</span>`;
  }

  function renderSnapshot(snapshot, { now } = {}) {
    if (!snapshot) return "";
    const name = snapshot.machine_name || "Computer";
    const synced = snapshot.synced_at ? ago(snapshot.synced_at, now) : "unknown";
    const meta = snapshot.metadata || {};
    const metaStr = [meta.os, meta.version && `Orchestrator ${meta.version}`].filter(Boolean).join(" · ");
    const projects = Array.isArray(snapshot.projects) ? snapshot.projects : [];
    const jobs = Array.isArray(snapshot.recent_jobs) ? snapshot.recent_jobs : [];
    const renderList = (cards, label, empty) => cards.length
      ? `${cards.slice(0, 5).join("")}${cards.length > 5 ? `<details class="fold account-list-more"><summary>Show all ${cards.length} ${label}</summary><div class="account-machines">${cards.slice(5).join("")}</div></details>` : ""}`
      : `<p class="muted">${empty}</p>`;

    const projectCards = projects.map((p) => {
      const latest = p.latest_job;
      return `<article class="account-machine">
        <div class="account-machine-heading">
          <strong>${escapeHtml(p.name)}</strong>
          <span class="muted t-secondary">${escapeHtml(String(p.jobs_count || 0))} job${p.jobs_count === 1 ? "" : "s"}</span>
        </div>
        <p class="muted mono t-secondary wrap-anywhere">${escapeHtml(p.root || "")}</p>
        ${latest ? `<p class="account-machine-meta">Latest: <strong>${escapeHtml(latest.title || latest.job_id)}</strong> ${snapshotPill(latest.status)}</p>` : ""}
      </article>`;
    });

    const jobCards = jobs.map((j) => {
      const tasks = Array.isArray(j.tasks) ? j.tasks : [];
      return `<article class="account-machine">
        <div class="account-machine-heading">
          <strong>${escapeHtml(j.title || j.job_id)}</strong>
          ${snapshotPill(j.status)}
        </div>
        <p class="muted account-machine-meta">${escapeHtml([j.project, j.type, j.updated_at || j.created_at].filter(Boolean).join(" · "))}</p>
        ${j.summary ? `<p class="t-secondary m-0">${escapeHtml(j.summary)}</p>` : ""}
        ${tasks.length ? `<details class="fold account-list-more">
          <summary>${tasks.length} task${tasks.length === 1 ? "" : "s"}</summary>
          <ul class="indented-list mt-8 t-secondary">
            ${tasks.map((t) => `<li>${t.status === "done" || t.status === "completed" ? "✓" : "○"} ${escapeHtml(t.title || "Task")}</li>`).join("")}
          </ul>
        </details>` : ""}
      </article>`;
    });

    return `${ACCOUNT_BAR}<div class="signin-wrap"><div class="signin-card account-card">
      <div>
        <div class="topbar-title-row account-title-row">
          <button type="button" class="back-link" data-account-action="back-machines" aria-label="Back to all computers" title="Back to all computers"><svg class="icon" aria-hidden="true"><use href="#i-chevron"/></svg></button>
          <h1 class="account-title">${escapeHtml(name)}</h1>
        </div>
        <p class="muted account-sub">Snapshot synced ${escapeHtml(synced)}${metaStr ? ` · ${escapeHtml(metaStr)}` : ""}</p>
      </div>
      <div class="notice stack">
        <strong>Saved snapshot</strong>
        <p>This is a read-only copy of what this computer last shared. It may be out of date or incomplete. To run new tasks or edit code, reconnect to Orchestrator on the computer.</p>
        <div class="account-snapshot-actions">
          <button type="button" class="btn primary" data-account-action="open" data-id="${escapeHtml(snapshot.machine_id)}">Try live connection</button>
        </div>
      </div>
      <section class="stack" aria-labelledby="snapshot-projects-title">
        <h2 id="snapshot-projects-title" class="t-section">Projects (${projects.length})</h2>
        <div class="account-machines">${renderList(projectCards, "projects", "No recent projects found in this snapshot.")}</div>
      </section>
      <section class="stack" aria-labelledby="snapshot-jobs-title">
        <h2 id="snapshot-jobs-title" class="t-section">Recent jobs (${jobs.length})</h2>
        <div class="account-machines">${renderList(jobCards, "jobs", "No recent jobs found in this snapshot.")}</div>
      </section>
    </div></div>`;
  }

  function renderPair(preview, codeValue, {email = ""} = {}) {
    return `${ACCOUNT_BAR}<div class="signin-wrap"><div class="signin-card account-card">
      <div>
        <h2 class="account-title">Connect this Mac?</h2>
        <p class="muted account-sub">Code <span class="mono">${escapeHtml(formatCode(codeValue))}</span></p>
      </div>
      <div class="account-machine"><div class="account-machine-main">
        <strong>${escapeHtml(preview.name)}</strong>
        <span class="muted">${escapeHtml([preview.os, preview.version && `Orchestrator ${preview.version}`].filter(Boolean).join(" · "))}</span>
      </div></div>
      <p class="muted">Connect this Mac to <strong>${escapeHtml(email)}</strong>.
        Only connect a computer where you just chose <strong>Connect this Mac</strong> in Orchestrator or started command-line pairing yourself.</p>
      <div class="row gap-12">
        <button type="button" class="btn primary" data-account-action="claim">Connect Mac</button>
        <button type="button" class="btn ghost" data-account-action="cancel-pair">Cancel</button>
      </div>
    </div></div>`;
  }

  root.Account = {
    HOSTED_ORIGINS, INSTALL_COMMAND, QUICK_INSTALL_COMMAND, MACHINE_KEY, CODE_LENGTH, REQUIRED_RUNNER_API, UPDATE_HINT, UPDATE_PROGRESS, READINESS_FIXES, readinessFixes, MAC_APP_RELEASED,
    enrollCommand, renderEnroll, outdated, macRelease, renderMacSetup, renderProfileMenu, renderSettings, initials, mightBeThisMac, probeLocal, findLocal, startLocalConnect, LOCAL_DISCOVERY_STATES,
    isHosted, active, normalizeCode, formatCode, pendingCode, clearPendingCode, pickMachine, orderedMachines, machineState, ROLES, CHECK_TIMEOUT,
    safeFunnelSetupURL, renderComputerSettings, renderComputerDetails, renderReadiness, renderConnectionHelp,
    renderMachines, offerLines, subscriptionRows, roleControl, renderPair, renderSnapshot, providerSignInWorks, migratePendingIdea,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);

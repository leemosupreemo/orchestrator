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
  const APP_UPDATE_HINT = "Choose Update to update it.";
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

  // How much each computer helps your other computers. Its own jobs are never limited.
  const ROLES = [
    {id: "dedicated", label: "Dedicated helper", desc: "Helps whenever it has room."},
    {id: "personal", label: "Personal computer", desc: "Helps only when plugged in."},
    {id: "background", label: "Background only", desc: "Helps only after 10 minutes without use."},
    {id: "disabled", label: "Disabled", desc: "Never takes work from your other computers."},
  ];
  function roleControl(m) {
    const current = ROLES.some((r) => r.id === m.role) ? m.role : "personal";
    return `<label class="account-role muted"><span>Helps your other computers:</span>
      <select data-account-role data-id="${escapeHtml(m.id)}" data-name="${escapeHtml(m.name)}" data-current="${current}" aria-label="How ${escapeHtml(m.name)} helps your other computers">
        ${ROLES.map((r) => `<option value="${r.id}"${r.id === current ? " selected" : ""} title="${escapeHtml(r.desc)}">${escapeHtml(r.label)}</option>`).join("")}
      </select>
      <small>${escapeHtml(ROLES.find((r) => r.id === current).desc)}</small></label>`;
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

  // What someone wants to build, asked before any setup so they start from their idea, not from chores. Kept in this
  // browser until a computer turns it into a project: {pitch, name, existing} (existing: they already have code).
  const IDEA_KEY = "orchestrator_idea";

  function cleanIdea(value) {
    if (!value || typeof value !== "object") return null;
    const idea = {pitch: String(value.pitch || "").trim().slice(0, 600), name: String(value.name || "").trim().slice(0, 80),
                  existing: value.existing === true};
    return idea.pitch || idea.existing ? idea : null;
  }

  function pendingIdea(storage = root.localStorage) {
    try { return cleanIdea(JSON.parse(storage.getItem(IDEA_KEY) || "null")); } catch { return null; }
  }

  function saveIdea(value, storage = root.localStorage) {
    const idea = cleanIdea(value);
    try { if (idea) storage.setItem(IDEA_KEY, JSON.stringify(idea)); } catch { /* storage blocked: it's asked again */ }
    return idea;
  }

  function clearIdea(storage = root.localStorage) {
    try { storage.removeItem(IDEA_KEY); } catch { /* nothing kept */ }
  }

  // Where opening a computer goes with an idea waiting: the new-project form, filled in, or adding existing code.
  function ideaRoute(idea) {
    if (!idea) return "";
    if (idea.existing) return "#/projects";
    const query = new URLSearchParams();
    if (idea.pitch) query.set("pitch", idea.pitch);
    if (idea.name) query.set("name", idea.name);
    return `#/new-project?${query}`;
  }

  function ideaStep() {
    return `<form class="stack account-idea-form" data-account-form="idea">
        <label class="field"><span>What do you want to build?</span>
          <textarea name="pitch" rows="4" required maxlength="600" placeholder="e.g. A turn-based word game to play with friends"></textarea></label>
        <label class="field"><span>Name it <span class="muted">(optional, a working name is fine)</span></span>
          <input name="name" maxlength="80" autocomplete="off"></label>
        <div class="row gap-12"><button type="submit" class="btn primary">Next: where it runs</button>
          <button type="button" class="btn ghost" data-account-action="idea-existing">I already have code</button></div>
      </form>`;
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

  function machineStatus(m, now) {
    if (m.reachable && outdated(m.api_version)) return {tone: "warn", text: `Online, but running an older Orchestrator${m.version ? ` (${m.version})` : ""}. ${m.updatable ? APP_UPDATE_HINT : UPDATE_HINT}`};
    if (m.reachable) return {tone: "good", text: "Online"};
    const conn = m.connection || {};
    const connDetail = typeof conn.detail === "string" && conn.detail.trim() ? conn.detail.trim() : "";
    if (m.online && (conn.state === "checking" || conn.state === "repairing")) {
      return {tone: "warn", text: connDetail || (conn.state === "repairing" ? "Repairing web connection…" : "Checking web connection…")};
    }
    if (m.updatable) {
      if (m.online) return {tone: "warn", text: connDetail || "Connecting for remote access. Check that Remote access is on in the Orchestrator menu on this Mac."};
      return {tone: "muted", text: "Offline. Wake this Mac and open Orchestrator from Applications. Keep it running to use it from here."};
    }
    if (m.online) return {tone: "warn", text: connDetail ? `Online, but not reachable from the web yet (${connDetail}).` : "Online, but not reachable from the web yet. Restart it with `orchestrator ui --tunnel`."};
    if (m.last_seen) return {tone: "muted", text: `Offline · last seen ${ago(m.last_seen, now)}. Start \`orchestrator ui --tunnel\` on it.`};
    return {tone: "muted", text: "Waiting for it to start. Run `orchestrator ui --tunnel` on it."};
  }

  function code(text) {
    return escapeHtml(text).replace(/`([^`]+)`/g, "<code>$1</code>");
  }

  function addSteps(pendingCodeValue = "", installCommand = INSTALL_COMMAND) {
    return `<ol class="account-steps">
        <li>Install Orchestrator on the computer with your projects:<pre class="mono" data-cli-install>${escapeHtml(installCommand)}</pre></li>
        <li>On that computer, run <code>orchestrator connect</code>. It shows a code.</li>
        <li>Enter the code here:
          <form class="row gap-12 account-code-form" data-account-form="code">
            <input name="code" required autocomplete="off" autocapitalize="characters" spellcheck="false" maxlength="9"
                   placeholder="ABCD-2345" aria-label="Code from orchestrator connect" value="${escapeHtml(pendingCodeValue ? formatCode(pendingCodeValue) : "")}" class="mono">
            <button type="submit" class="btn primary">Add computer</button>
          </form></li>
        <li>Then start it with <code>orchestrator ui --tunnel</code>. It appears here as online.</li>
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

  function renderMacSetup(value) {
    const release = macRelease(value);
    return `<div class="stack mac-setup">
      <h3>Set up your Mac</h3>
      <p>Install the Orchestrator app on your Mac, then use this website from your computer or phone.</p>
      <p class="muted">On a phone or tablet? Complete installation on your Mac first. Windows and Linux app setup is not available yet.</p>
      <div class="stack" data-quick-install>
        <strong>Quickest: one command</strong>
        <p>Open Terminal on that computer and paste this. It installs what's missing, shows a code to confirm here, and keeps Orchestrator running.</p>
        <pre class="mono" data-cli-quick>${escapeHtml(QUICK_INSTALL_COMMAND)}</pre>
        <div class="row gap-12"><button type="button" class="btn small ghost" data-account-action="copy-cmd" data-cmd="${escapeHtml(QUICK_INSTALL_COMMAND)}">Copy command</button></div>
      </div>
      <ol class="account-steps">
        <li><strong>Download Orchestrator</strong>
          <div data-mac-downloads>${release ? `<p>Requires macOS ${escapeHtml(release.minimum_macos)} or later. Version ${escapeHtml(release.version)}.</p>
            <div class="row gap-12"><a class="btn primary" href="${escapeHtml(release.arm64.url)}">Download for Apple Silicon</a>
            <a class="btn" href="${escapeHtml(release.x86_64.url)}">Download for Intel</a></div>
            <p class="muted">Not sure which? Open Apple menu → About This Mac. “Chip” means Apple Silicon; “Processor: Intel” means Intel.</p>`
            : `<p class="notice">The Mac app download is not available yet. You can connect an app you already have, or use the advanced setup below.</p>`}</div>
        </li>
        <li><strong>Open the download</strong><p>Drag Orchestrator to Applications, then open it from Applications. The app includes its own Python and connection software.</p></li>
        <li><strong>Connect this Mac</strong><p>Choose <strong>Connect this Mac</strong> in the app. Your browser opens so you can confirm the connection. Keep the app running while you use Orchestrator.</p></li>
      </ol>
      <details class="account-add"><summary>Already have the app? Enter a connection code</summary>
        <p>Choose Connect this Mac in the app, then enter the code it shows.</p>
        <form class="row gap-12 account-code-form" data-account-form="code">
          <input name="code" required autocomplete="off" autocapitalize="characters" spellcheck="false" maxlength="9"
            placeholder="ABCD-2345" aria-label="Connection code" class="mono">
          <button type="submit" class="btn primary">Connect Mac</button>
        </form>
      </details>
      <details class="account-add"><summary>Advanced: command-line installation</summary>
        <p>This path requires Python 3.11 or later, Git, pipx, and cloudflared for remote access. Install and configure those tools first.</p>
        ${addSteps("", release ? `pipx install "git+https://github.com/leemosupreemo/orchestrator.git@v${release.version}"` : INSTALL_COMMAND)}
      </details>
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
          <input name="project" autocomplete="off" spellcheck="false" class="mono" aria-label="Project: a git URL or a folder on that Mac"
                 placeholder="git@github.com:you/app.git or ~/Projects/app">
          <button type="submit" class="btn primary">Make a command</button>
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

  function connectionStatus(machine) {
    if (machine.connection_command_pending) return "Repair requested";
    const labels = {checking: "Checking", repairing: "Repairing", needs_setup: "Needs setup",
      connected: "Connected", failed: "Connection unavailable"};
    return labels[machine.connection?.state] || "";
  }

  function renderConnectionProgress(machine, now) {
    if ((machine.api_version || 0) < 4) return "";
    // Connection progress is the last heartbeat's report, not a live check. Once that heartbeat
    // expires, old setup links and checking/repairing details must not imply work is still happening.
    if (!machine.online) return `<div class="account-connection-progress">
      <p class="muted account-machine-meta">${machine.last_seen ? `Last seen ${ago(machine.last_seen, now)}.` : "This computer hasn't reported yet."}</p>
      <p class="muted account-machine-meta">${machine.updatable
        ? "Wake this Mac and open Orchestrator from Applications. Keep it running to use it from here."
        : "Start <code>orchestrator ui --tunnel</code> on this computer and keep it running."}</p>
    </div>`;
    const connection = machine.connection || {};
    const setupURL = safeFunnelSetupURL(connection.setup_url);
    const detail = typeof connection.detail === "string" ? connection.detail.slice(0, 400) : "";
    return `<div class="account-connection-progress">
      <p class="muted account-machine-meta">${machine.online ? "Computer online" : "Offline"}${connection.provider && ["cloudflare", "funnel", "external"].includes(connection.provider) ? ` · ${escapeHtml(connection.provider === "funnel" ? "Tailscale Funnel" : connection.provider === "cloudflare" ? "Cloudflare" : "External connection")}` : ""}</p>
      ${detail ? `<p class="muted">${escapeHtml(detail)}</p>` : ""}
      ${connection.state === "needs_setup" ? setupURL
        ? `<p class="muted">The Tailscale account owner needs to enable Funnel once. Keep this page open; Orchestrator finishes automatically when it is enabled.</p>
           <a class="btn small primary" href="${escapeHtml(setupURL)}" target="_blank" rel="noopener noreferrer">Enable Funnel ↗</a>`
        : `<p class="muted">Install <a href="https://tailscale.com/download" target="_blank" rel="noopener noreferrer">Tailscale</a> on this computer and sign in, then choose Set up stable connection to retry. Orchestrator will show the account owner’s enable link here if needed.</p>` : ""}
    </div>`;
  }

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

  // `back`: the computer this page was opened from (Manage computers...), shown as a way back to it.
  function renderMachines(machines, {email = "", message = "", troubleshoot = null, now, macAppReleased = MAC_APP_RELEASED, idea, release = null, back = ""} = {}) {
    const list = machines || [];
    if (idea === undefined) idea = list.length ? null : pendingIdea();
    const askIdea = !list.length && !idea;
    const ideaRecap = !list.length && idea ? `<p class="account-idea">${idea.existing ? "You're bringing code you already have." : `Your idea: <strong>${escapeHtml(idea.pitch)}</strong>`}
        <button type="button" class="linklike" data-account-action="idea-change">Change</button></p>
        <p class="muted">Next, set up the computer it runs on. Orchestrator runs on your own computer: your code, model subscriptions and connected apps stay there.</p>` : "";
    const rows = list.map((m) => {
      const managed = (m.api_version || 0) >= 4;
      const failed = troubleshoot?.machine?.id === m.id;
      const status = managed ? (!m.online ? "Offline" : m.connection_command_pending ? "Repair requested"
        : failed && !["checking", "repairing", "needs_setup"].includes(m.connection?.state) ? "Connection unavailable"
        : connectionStatus(m) || (m.reachable ? "Connected" : "Checking"))
        : failed ? "Web connection unavailable" : m.reachable ? "Running" : m.online ? "Connecting" : "Offline";
      const needsRepair = managed && m.online && (failed || !m.reachable || ["failed", "needs_setup"].includes(m.connection?.state));
      const commandDisabled = m.connection_command_pending ? " disabled" : "";
      const repairButton = `<button type="button" class="btn small ghost" data-account-action="repair-connection" data-id="${escapeHtml(m.id)}" data-name="${escapeHtml(m.name)}"${commandDisabled}>Fix connection</button>`;
      const tone = failed ? "warn" : "muted";
      const updateState = m.update_operation?.state || m.update_state;
      const progress = UPDATE_PROGRESS[updateState] || "";
      const canUpdate = m.updatable && m.online && !UPDATE_BUSY.includes(updateState);
      const fixes = readinessFixes(m.readiness);
      const help = failed ? troubleshoot : {machine: m, endpoint: m.endpoint};
      return `<article class="account-machine ${m.online ? "is-online" : "is-offline"}">
        <div class="account-machine-heading">
          <strong>${escapeHtml(m.name)}</strong>
          <span class="account-status ${tone}" title="${failed ? "This browser could not reach Orchestrator’s web connection. Other connections, such as SSH, may still work." : "Reported by this computer. Open checks the connection from your browser."}">${status}</span>
        </div>
        <p class="muted account-machine-meta">${escapeHtml([m.os, m.version && `Orchestrator ${m.version}`, m.added_with_command && "Added with a command", m.has_snapshot && m.snapshot_synced_at && `Snapshot cached ${ago(m.snapshot_synced_at, now)}`].filter(Boolean).join(" · "))}</p>
        ${(() => { const {offer, problems} = m.online ? offerLines(m.inventory, now) : {offer: "", problems: []};
          return (offer ? `<p class="muted account-machine-offer">${escapeHtml(offer)}</p>` : "")
            + (problems.length ? `<p class="account-machine-problems">${escapeHtml(problems.join(" · "))}</p>` : ""); })()}
        ${roleControl(m)}
        ${renderConnectionProgress(m, now)}
        ${failed ? `<p class="account-connection-error" role="alert">${m.online ? "Orchestrator is running, but this browser couldn’t reach its web connection." : "This browser couldn’t reach Orchestrator’s web connection."}</p>` : ""}
        ${progress && m.update_state !== "current" ? `<p class="muted account-update">${escapeHtml(progress)}</p>` : ""}
        <div class="account-machine-actions">
          <button type="button" class="btn small primary" data-account-action="open" data-id="${escapeHtml(m.id)}">Open</button>
          ${needsRepair ? repairButton : ""}
          ${needsRepair ? `<button type="button" class="btn small ghost" data-account-action="setup-funnel" data-id="${escapeHtml(m.id)}" data-name="${escapeHtml(m.name)}"${commandDisabled}>Set up stable connection</button>` : ""}
          <details class="more account-machine-more" data-account-expansion="${escapeHtml(m.id)}:more">
            <summary class="btn small ghost" aria-label="More options for ${escapeHtml(m.name)}">More</summary>
            <div class="more-menu account-machine-menu">
              ${managed ? (m.online && !needsRepair ? repairButton : "") : m.online ? `<button type="button" class="btn small ghost" data-account-action="reset-tunnel" data-id="${escapeHtml(m.id)}" data-name="${escapeHtml(m.name)}">Reconnect</button>` : ""}
              ${canUpdate ? `<button type="button" class="btn small go" data-account-action="update" data-id="${escapeHtml(m.id)}" data-name="${escapeHtml(m.name)}">Update Orchestrator</button>` : ""}
              <details class="fold account-help" data-account-expansion="${escapeHtml(m.id)}:help"><summary>Connection help</summary>
                ${m.reachable && outdated(m.api_version) ? `<p class="muted">${code(`This computer runs an older Orchestrator${m.version ? ` (${m.version})` : ""}. ${m.updatable ? APP_UPDATE_HINT : UPDATE_HINT}`)}</p>` : ""}
                ${renderTroubleshoot(help)}
              </details>
              ${fixes.length ? `<details class="fold account-readiness" data-account-expansion="${escapeHtml(m.id)}:readiness"><summary>To run unattended, ${fixes.length === 1 ? "one setting needs" : `${fixes.length} settings need`} changing</summary>
                <ul>${fixes.map((fix) => `<li>${code(fix)}</li>`).join("")}</ul></details>` : ""}
              <hr>
              <button type="button" class="btn small danger" data-account-action="remove" data-id="${escapeHtml(m.id)}" data-name="${escapeHtml(m.name)}">Remove computer</button>
            </div>
          </details>
        </div>
      </article>`;
    }).join("");
    const unmatchedTrouble = troubleshoot && !list.some((m) => troubleshoot.machine?.id === m.id);
    return `<div class="signin-wrap"><div class="signin-card account-card">
      <div>
        <div class="topbar-title-row account-title-row">
          ${back ? `<button type="button" class="back-link account-back" data-account-action="back-to-app" aria-label="Back to ${escapeHtml(back)}" title="Back to ${escapeHtml(back)}"><svg class="icon" aria-hidden="true"><use href="#i-chevron"/></svg></button>` : ""}
          <h1 class="account-title">${list.length ? "Your computers" : askIdea ? "What do you want to build?" : "Set up where it runs"}</h1>
        </div>
        <p class="muted account-sub">${list.length
          ? "Your code stays on your computer."
          : askIdea ? "Keep it short, like an elevator pitch. It becomes the start of your product's plan, and you can change it any time."
          : "Private and secure by design. Orchestrator runs on your own computer: your code, model subscriptions and connected apps stay there. Add it once and use it from anywhere."}</p>
        ${unmatchedTrouble ? renderTroubleshoot(troubleshoot) : (message && !troubleshoot ? `<p class="account-message" role="alert">${code(message)}</p>` : "")}
      </div>
      ${list.length ? `<div class="account-machines">${rows}</div>${renderSubscriptions(list, now)}
        <details class="fold account-add" data-account-expansion="add"><summary>Add computer</summary>${renderMacSetup(release)}</details>` : askIdea ? ideaStep() : ideaRecap + renderMacSetup(release)}
      ${macAppReleased ? `<details class="fold account-add"><summary>Add a Mac nobody sits at</summary>${addMacSteps()}</details>` : ""}
      <p class="muted account-foot">Signed in as ${escapeHtml(email)} · <button type="button" class="linklike" data-account-action="sign-out">Sign out</button></p>
    </div></div>`;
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
      ? `${cards.slice(0, 5).join("")}${cards.length > 5 ? `<details class="fold account-list-more"><summary class="btn small ghost">Show all ${cards.length} ${label}</summary><div class="account-machines">${cards.slice(5).join("")}</div></details>` : ""}`
      : `<p class="muted">${empty}</p>`;

    const projectCards = projects.map((p) => {
      const latest = p.latest_job;
      return `<article class="account-machine">
        <div class="account-machine-heading">
          <strong>${escapeHtml(p.name)}</strong>
          <span class="muted t-secondary">${escapeHtml(String(p.jobs_count || 0))} job${p.jobs_count === 1 ? "" : "s"}</span>
        </div>
        <p class="muted mono t-secondary wrap-anywhere">${escapeHtml(p.root || "")}</p>
        ${latest ? `<p class="account-machine-meta">Latest: <strong>${escapeHtml(latest.title || latest.job_id)}</strong> <span class="badge ${latest.status === "completed" || latest.status === "done" ? "ok" : latest.status === "failed" ? "bad" : "muted"}">${escapeHtml(latest.status || "planned")}</span></p>` : ""}
      </article>`;
    });

    const jobCards = jobs.map((j) => {
      const statusTone = j.status === "completed" || j.status === "done" ? "ok" : j.status === "failed" ? "bad" : "muted";
      const tasks = Array.isArray(j.tasks) ? j.tasks : [];
      return `<article class="account-machine">
        <div class="account-machine-heading">
          <strong>${escapeHtml(j.title || j.job_id)}</strong>
          <span class="badge ${statusTone}">${escapeHtml(j.status || "planned")}</span>
        </div>
        <p class="muted account-machine-meta">${escapeHtml([j.project, j.type, j.updated_at || j.created_at].filter(Boolean).join(" · "))}</p>
        ${j.summary ? `<p class="t-secondary m-0">${escapeHtml(j.summary)}</p>` : ""}
        ${tasks.length ? `<details class="fold account-list-more">
          <summary class="btn small ghost">${tasks.length} task${tasks.length === 1 ? "" : "s"}</summary>
          <ul class="indented-list mt-8 t-secondary">
            ${tasks.map((t) => `<li>${t.status === "done" || t.status === "completed" ? "✓" : "○"} ${escapeHtml(t.title || "Task")}</li>`).join("")}
          </ul>
        </details>` : ""}
      </article>`;
    });

    return `<div class="signin-wrap"><div class="signin-card account-card">
      <div>
        <div class="topbar-title-row account-title-row">
          <button type="button" class="back-link" data-account-action="back-machines" aria-label="Back to all computers" title="Back to all computers"><svg class="icon" aria-hidden="true"><use href="#i-chevron"/></svg></button>
          <h1 class="account-title">${escapeHtml(name)}</h1>
        </div>
        <p class="muted account-sub">Snapshot synced ${escapeHtml(synced)}${metaStr ? ` · ${escapeHtml(metaStr)}` : ""}</p>
      </div>
      <div class="notice stack">
        <strong>Saved snapshot</strong>
        <p>This is a read-only snapshot synced from your Mac. To run new tasks or edit code, reconnect to Orchestrator on your computer.</p>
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
    return `<div class="signin-wrap"><div class="signin-card account-card">
      <div>
        <h2 class="account-title">Add this computer?</h2>
        <p class="muted account-sub">Code <span class="mono">${escapeHtml(formatCode(codeValue))}</span></p>
      </div>
      <div class="account-machine"><div class="account-machine-main">
        <strong>${escapeHtml(preview.name)}</strong>
        <span class="muted">${escapeHtml([preview.os, preview.version && `Orchestrator ${preview.version}`].filter(Boolean).join(" · "))}</span>
      </div></div>
      <p class="muted">It will be added to <strong>${escapeHtml(email)}</strong>, and you'll be able to open it from anywhere you sign in.
        Only connect a computer where you just chose <strong>Connect this Mac</strong> in Orchestrator or started command-line pairing yourself.</p>
      <div class="row gap-12">
        <button type="button" class="btn primary" data-account-action="claim">Add computer</button>
        <button type="button" class="btn ghost" data-account-action="cancel-pair">Cancel</button>
      </div>
    </div></div>`;
  }

  root.Account = {
    HOSTED_ORIGINS, INSTALL_COMMAND, QUICK_INSTALL_COMMAND, MACHINE_KEY, CODE_LENGTH, REQUIRED_RUNNER_API, UPDATE_HINT, UPDATE_PROGRESS, READINESS_FIXES, readinessFixes, MAC_APP_RELEASED,
    enrollCommand, renderEnroll, outdated, macRelease, renderMacSetup,
    isHosted, active, normalizeCode, formatCode, pendingCode, clearPendingCode, pickMachine, orderedMachines, machineStatus,
    safeFunnelSetupURL, connectionStatus, renderConnectionProgress,
    renderMachines, offerLines, subscriptionRows, roleControl, renderPair, renderSnapshot, providerSignInWorks, pendingIdea, saveIdea, clearIdea, ideaRoute,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);

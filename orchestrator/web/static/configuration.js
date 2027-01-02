(function (root) {
  "use strict";

  // Grouped by what a setting affects, the way GitHub splits a repository's settings from your own: this project,
  // the AI, the computers and who reaches them, and alerts. Each setting has one home: setup checks are on
  // the Onboarding checklist, Slack alerts on Connections, guides in Docs, archived jobs on Home, screen setup in UX review.
  // Entries with `listed: false` are left out of menus; their routes still work.
  const registry = [
    {
      id: "project",
      label: "Project",
      entries: [
        {id: "checkup", label: "Project health", description: "Operational readiness and computer diagnostics.", route: "#/checkup", enabled: true, status: null},
        {id: "git", label: "Repository", description: "Repository remote, branch settings, and GitHub connection.", route: "#/git", enabled: true, status: null},
        {id: "connections", label: "Integrations", description: "External services: Jira, Trello, Figma, Sentry, Datadog, and MCP servers.", route: "#/connections", enabled: true, status: null},
        {id: "projects", label: "Projects", description: "Add, remove, or switch the active project.", route: "#/projects", enabled: true, listed: false, status: null},
        {id: "firebase", label: "Tester build setup", description: "Configure Firebase App Distribution, signing, and tester groups.", route: "#/config/firebase", enabled: true, ownerOnly: true, listed: false, status: null},
        {id: "verification", label: "Verification", description: "Automated checks, build commands, and cloud verification.", route: "#/config/verification", enabled: true, ownerOnly: true, status: null},
      ],
    },
    {
      id: "ai",
      label: "AI & automation",
      entries: [
        {id: "ai", label: "AI providers & models", description: "Connected AI tools and model assignments.", route: "#/config/ai", enabled: true, status: null},
        {id: "models", label: "Models", description: "Which AI model each role uses.", route: "#/config/models", enabled: true, listed: false, status: null},
        {id: "ai-instructions", label: "Project instructions", description: "Instructions shared with AI agents working on this project.", route: "#/config/ai-instructions", enabled: true, ownerOnly: true, status: null},
      ],
    },
    {
      id: "system",
      label: "System",
      entries: [
        {id: "fleet", label: "Computers", description: "Manage connected computers and execution eligibility.", route: "#/config/fleet", enabled: true, status: null},
        {id: "computers", label: "Your computers", description: "Switch to another of your computers, or add one.", route: "#/computers", enabled: true, listed: false, hostedOnly: true},
        {id: "access", label: "Access & permissions", description: "Who can sign in to this computer.", route: "#/config/access", enabled: true, ownerOnly: true, status: null},
        {id: "alerts", label: "Notifications", description: "Slack, email, and device notifications.", route: "#/config/alerts", enabled: true, ownerOnly: true, status: null},
        {id: "email", label: "Email alerts", description: "Who gets emails, and the account that sends them.", route: "#/config/email", enabled: true, listed: false, ownerOnly: true, status: null},
        {id: "updates", label: "Software updates", description: "Update Orchestrator on this and your other computers.", route: "#/config/updates", enabled: true, ownerOnly: true, status: null},
        {id: "console", label: "Developer console", description: "Interactive terminal session on this computer.", route: "#/console", enabled: true, ownerOnly: true, status: null},
      ],
    },
  ];

  const escapeHtml = root.Html.escape;

  function copyEntry(entry) {
    return {...entry};
  }

  // "Your computers" only means something on the hosted app, where you sign in to an account.
  function shown(entry) {
    return !entry.hostedOnly || Boolean(root.Account && root.Account.active());
  }

  // What menus list. `resolve` and `find` also know the unlisted entries.
  function groups(role = "owner") {
    return registry.map((group) => ({
      id: group.id,
      label: group.label,
      entries: group.entries.filter((entry) => entry.listed !== false && shown(entry)
        && (role !== "member" || !entry.ownerOnly)
        && (entry.id !== "fleet" || role !== "member" || Boolean(root.Account && root.Account.active()))).map((entry) => {
        const item = copyEntry(entry);
        // Members use this shared destination to switch their hosted computers; owners manage the build fleet.
        if (item.id === "fleet" && role === "member" && root.Account && root.Account.active()) item.route = "#/computers";
        return item;
      }),
    })).filter((group) => group.entries.length);
  }

  function find(id) {
    for (const group of registry) {
      const entry = group.entries.find((candidate) => candidate.id === id);
      if (entry) return copyEntry(entry);
    }
    return null;
  }

  function renderMenu(role = "owner") {
    return groups(role).map((group) => `
      <div class="configuration-menu-group" role="group" aria-labelledby="configuration-menu-${escapeHtml(group.id)}">
        <div class="configuration-menu-heading" id="configuration-menu-${escapeHtml(group.id)}">${escapeHtml(group.label)}</div>
        ${group.entries.map((entry) => entry.enabled
          ? `<button type="button" role="menuitem" data-config-route="${escapeHtml(entry.route)}"><span>${escapeHtml(entry.label)}</span><small>${escapeHtml(entry.description)}</small></button>`
          : `<button type="button" role="menuitem" data-why="${escapeHtml(entry.status)}" disabled aria-disabled="true"><span>${escapeHtml(entry.label)}</span><small>${escapeHtml(entry.status)}</small></button>`
        ).join("")}
      </div>
    `).join("");
  }

  function resolve(section, role = "owner") {
    const entry = find(section);
    if (entry?.id === "fleet" && role === "member") return null;
    return entry && entry.enabled && !(role === "member" && entry.ownerOnly) && entry.route && entry.route.startsWith("#/config/") ? entry : null;
  }

  function createMenuController({trigger, menu, document, navigate}) {
    function open() {
      menu.hidden = false;
      trigger.setAttribute("aria-expanded", "true");
      const first = menu.querySelector?.("[data-config-route]:not([disabled])");
      first?.focus();
    }

    function close({restoreFocus = false} = {}) {
      menu.hidden = true;
      trigger.setAttribute("aria-expanded", "false");
      if (restoreFocus) trigger.focus();
    }

    function onTriggerClick(event) {
      event.preventDefault();
      if (menu.hidden) open();
      else close({restoreFocus: true});
    }

    function onKeyDown(event) {
      if (event.key === "Escape" && !menu.hidden) {
        event.preventDefault();
        close({restoreFocus: true});
      }
    }

    function onPointerDown(event) {
      if (!menu.hidden && !menu.contains(event.target) && !trigger.contains(event.target)) close();
    }

    function onMenuClick(event) {
      const item = event.target.closest?.("[data-config-route]");
      if (!item || item.disabled) return;
      const route = item.getAttribute("data-config-route");
      if (!route) return;
      event.preventDefault();
      close();
      navigate(route);
    }

    trigger.addEventListener("click", onTriggerClick);
    menu.addEventListener("click", onMenuClick);
    document.addEventListener("keydown", onKeyDown);
    document.addEventListener("pointerdown", onPointerDown);

    return {
      open,
      close,
      destroy() {
        trigger.removeEventListener("click", onTriggerClick);
        menu.removeEventListener("click", onMenuClick);
        document.removeEventListener("keydown", onKeyDown);
        document.removeEventListener("pointerdown", onPointerDown);
      },
    };
  }

  function statusLabel(key) {
    if (key.saved) return "Saved";
    if (key.env) return "From environment";
    return "Not set";
  }

  function chooserStatus(entry, state) {
    if (!state || typeof state !== "object") return "";
    if (entry.id === "git" && state.base_branch) return state.base_branch;
    if (entry.id === "ai" && Array.isArray(state.ai?.providers)) {
      const ready = state.ai.providers.filter((p) => p.ready).length;
      const unauth = state.ai.providers.filter((p) => p.installed && !p.ready).length;
      if (ready) return unauth ? `${ready} ready · ${unauth} needs auth` : `${ready} ready`;
      return unauth ? `${unauth} installed (unauthenticated)` : "";
    }
    if (entry.id === "fleet" && Array.isArray(state.machines)) {
      const enabled = state.machines.filter((m) => m.enabled !== false).length;
      return state.machines.length ? `${enabled} of ${state.machines.length} enabled` : "";
    }
    if (entry.id === "alerts") {
      const channels = [];
      if (state.webhook?.set) channels.push("Slack");
      if (state.email?.recipients?.length) channels.push("Email");
      return channels.join(", ");
    }
    return "";
  }

  function renderChooser(state = {}) {
    const projectName = root.state?.project?.name || "";
    const html = groups(state.viewer?.role || "owner").map((group) => `
      <section class="configuration-chooser-group" aria-labelledby="configuration-chooser-${escapeHtml(group.id)}">
        <h2 id="configuration-chooser-${escapeHtml(group.id)}">${escapeHtml(group.id === "project" && projectName ? `${group.label} · ${projectName}` : group.label)}</h2>
        <div class="configuration-chooser-list">
          ${group.entries.map((entry) => {
            const note = chooserStatus(entry, state);
            return entry.enabled
              ? `<a class="configuration-choice" href="${escapeHtml(entry.route)}"><strong>${escapeHtml(entry.label)}</strong>${note ? `<span>${escapeHtml(note)}</span>` : ""}</a>`
              : `<button type="button" class="configuration-choice" data-why="${escapeHtml(entry.status)}" disabled><strong>${escapeHtml(entry.label)}</strong>${note ? `<span>${escapeHtml(note)}</span>` : ""}<small>${escapeHtml(entry.status)}</small></button>`;
          }).join("")}
        </div>
      </section>
    `).join("");
    return {
      title: "Settings",
      sub: "",
      html: `<div class="configuration-chooser">${html}</div>`,
    };
  }

  // An API key row: its status, and Set / Replace / Clear. Shown inside its AI service (owners only; members' config has no keys).
  function apiKeyRow(key, state) {
    return `<div class="configuration-setting-row ai-key-row">
        <div class="main-col">
          <strong>API key</strong>
          <span class="configuration-status">${escapeHtml(statusLabel(key))}</span>
          ${key.id === "ollama_api_key" ? `<small>Host URL: ${escapeHtml(state.ollama_host || "Default local Ollama host")}</small>` : ""}
          ${key.id === "gemini_api_key" ? `<small class="muted">Shared with OpenCode (Google Gemini)</small>` : ""}
        </div>
        <div class="row">
          <button type="button" class="btn small" data-config-action="key-set" data-id="${escapeHtml(key.id)}" data-label="${escapeHtml(key.label)}">${key.saved ? "Replace" : "Set"}</button>
          ${key.saved ? `<button type="button" class="btn small danger" data-config-action="key-clear" data-id="${escapeHtml(key.id)}" data-label="${escapeHtml(key.label)}">Clear</button>` : ""}
        </div>
      </div>`;
  }

  // The same key in an opened AI tool: its state is one of the tool's facts, so only its buttons are here.
  function keyButtons(key, main) {
    const attrs = `data-id="${escapeHtml(key.id)}" data-label="${escapeHtml(key.label)}"`;
    return `${key.saved ? `<button type="button" class="btn small danger" data-config-action="key-clear" ${attrs}>Clear key</button>` : ""}
      <button type="button" class="btn small${main ? " primary" : ""}" data-config-action="key-set" ${attrs}>${key.saved ? "Replace key" : main ? "Add API key" : "API key"}</button>`;
  }

  // Keys whose AI service isn't in the list (for example when the tool list couldn't be checked) keep a card of their own.
  function otherKeysCard(keys, state) {
    if (!keys.length) return "";
    const rows = keys.map((key) => apiKeyRow(key, state).replace("<strong>API key</strong>", `<strong>${escapeHtml(key.label)}</strong>`)).join("");
    return `<section class="card configuration-card" id="api-keys">
          <div class="card-h"><h2>API keys</h2><span class="count">${keys.length}</span></div>
          <p class="card-b muted card-note">Use a provider through its API instead of its app. Saved key values are never shown.</p>
          <div class="configuration-setting-list">${rows}</div>
        </section>`;
  }

  const PROVIDER_MODELS = {
    claude: [
      { id: "claude-sonnet-4-6", name: "Claude Sonnet 4.6", tier: "Recommended", caps: ["Coding", "Speed", "Context"] },
      { id: "claude-opus-4-8", name: "Claude Opus 4.8", tier: "Extreme", caps: ["Reasoning", "Coding", "Deep refactor"] },
      { id: "claude-opus-4-7", name: "Claude Opus 4.7", tier: "Extreme", caps: ["Reasoning", "Coding", "Context"] },
      { id: "claude-haiku-4-5", name: "Claude Haiku 4.5", tier: "Fast", caps: ["Speed", "Quick edits"] },
    ],
    agy: [
      { id: "gemini-3.1-pro-preview", name: "Gemini 3.1 Pro", tier: "High", caps: ["Reasoning", "Coding", "Vision"] },
      { id: "gemini-3-flash-preview", name: "Gemini 3 Flash", tier: "Speed", caps: ["Speed", "Multimodal", "Context"] },
      { id: "gemini-3.1-flash-lite-preview", name: "Gemini 3.1 Flash Lite", tier: "Fast", caps: ["Low latency", "Speed"] },
      { id: "gemini-3.6-flash-high", name: "Gemini 3.6 Flash (High)", tier: "High", caps: ["Speed", "Coding", "Vision"] },
      { id: "gemini-3.6-flash-medium", name: "Gemini 3.6 Flash (Med)", tier: "Medium", caps: ["Context", "Speed"] },
      { id: "gemini-3.5-flash-high", name: "Gemini 3.5 Flash (High)", tier: "High", caps: ["Fast response", "Context"] },
    ],
    gemini: [
      { id: "gemini-3.1-pro-preview", name: "Gemini 3.1 Pro", tier: "High", caps: ["Reasoning", "Coding", "Vision"] },
      { id: "gemini-3-flash-preview", name: "Gemini 3 Flash", tier: "Speed", caps: ["Speed", "Multimodal", "Context"] },
      { id: "gemini-3.1-flash-lite-preview", name: "Gemini 3.1 Flash Lite", tier: "Fast", caps: ["Low latency", "Speed"] },
      { id: "gemini-3.6-flash-high", name: "Gemini 3.6 Flash (High)", tier: "High", caps: ["Speed", "Coding", "Vision"] },
      { id: "gemini-3.6-flash-medium", name: "Gemini 3.6 Flash (Med)", tier: "Medium", caps: ["Context", "Speed"] },
    ],
    codex: [
      { id: "gpt-4o", name: "GPT-4o", tier: "High", caps: ["Multimodal", "Coding", "Broad knowledge"] },
      { id: "o3-mini", name: "o3-mini", tier: "High", caps: ["Reasoning", "STEM & Code logic"] },
      { id: "o1", name: "o1", tier: "Extreme", caps: ["Deep deliberate reasoning"] },
      { id: "o1-mini", name: "o1-mini", tier: "Fast", caps: ["Fast reasoning", "Coding"] },
      { id: "gpt-4o-mini", name: "GPT-4o mini", tier: "Fast", caps: ["Fast utility", "Lightweight"] },
      { id: "gpt-5.4", name: "GPT-5.4", tier: "Preview", caps: ["Frontier reasoning preview"] },
      { id: "gpt-5.5", name: "GPT-5.5", tier: "Preview", caps: ["Frontier coding preview"] },
    ],
    opencode: [
      { id: "opencode/big-pickle", name: "Big Pickle (Free)", tier: "Free", caps: ["General coding", "Zero cost"] },
      { id: "opencode/deepseek-v4-flash-free", name: "DeepSeek V4 Flash (Free)", tier: "Free", caps: ["Fast reasoning", "Code"] },
      { id: "opencode/qwen3.6-plus-free", name: "Qwen 3.6 Plus (Free)", tier: "Free", caps: ["Broad language", "Code"] },
      { id: "opencode/minimax-m2.5-free", name: "MiniMax M2.5 (Free)", tier: "Free", caps: ["Long context", "Instruction"] },
      { id: "opencode/nemotron-3-super-free", name: "Nemotron 3 Super (Free)", tier: "Free", caps: ["Refactoring", "Alignment"] },
      { id: "opencode/laguna-s-2.1-free", name: "Laguna S 2.1 (Free)", tier: "Free", caps: ["Fast utility", "Scripts"] },
    ],
    ollama: [
      { id: "deepseek", name: "DeepSeek Coder", tier: "Local", caps: ["Local private coding"] },
      { id: "llama3.3", name: "Llama 3.3", tier: "Local", caps: ["General purpose local AI"] },
      { id: "qwen2.5-coder", name: "Qwen 2.5 Coder", tier: "Local", caps: ["Local code intelligence"] },
    ],
    hermes: [
      { id: "hermes", name: "Hermes Agent (configured model)", tier: "Agent", caps: ["Coding", "Reasoning"] },
    ],
    kilo: [
      { id: "kilo-auto/free", name: "Kilo Auto (Free)", tier: "Free", caps: ["Coding", "Reasoning", "Context"] },
      { id: "kilo-auto/frontier", name: "Kilo Auto Frontier", tier: "Extreme", caps: ["Coding", "Reasoning", "Context"] },
      { id: "kilo-auto/efficient", name: "Kilo Auto Efficient", tier: "Medium", caps: ["Coding", "Reasoning", "Speed"] },
    ],
  };

  function modelTreeHtml(providerId, unavailable, known = null, newIds = new Set()) {
    const listed = known && known.length ? known : PROVIDER_MODELS[providerId] || []; // the server's list; the built-in one is only a fallback
    const models = [...listed.filter(m => !unavailable(m)), ...listed.filter(m => unavailable(m))]; // what you can use first
    if (!models.length) return "";
    return `<details class="fold model-tree">
      <summary>Supported models</summary>
      <div class="model-tree-content">
        <ul class="model-tree-branch">
          ${models.map((m, idx) => `
            <li class="model-tree-item ${idx === models.length - 1 ? 'last-node' : ''}${newIds.has(m.id) ? " model-new" : ""}">
              <div class="model-tree-row">
                <strong class="mono model-id">${escapeHtml(m.id)}</strong>
                ${m.name && m.name !== m.id ? `<span class="muted model-label">${escapeHtml(m.name)}</span>` : ""}
                ${m.tier ? `<span class="pill ${m.tier === 'Recommended' ? 'done' : m.tier === 'Free' ? 'ok' : ''}">${escapeHtml(m.tier)}</span>` : ""}
                ${m.caps?.length ? `<span class="model-caps muted">${escapeHtml(m.caps.join(" · "))}</span>` : ""}
                ${newIds.has(m.id) ? `<span class="pill working">New</span>` : ""}
                ${unavailable(m) ? `<span class="pill muted">${escapeHtml(unavailable(m))}</span>` : ""}
              </div>
            </li>
          `).join("")}
        </ul>
      </div>
    </details>`;
  }

  // Speed vs AI usage: which models a plan's tasks may use (model_router.builder_for_task). Risky work and work that needs
  // strong reasoning always keeps the Builder above.
  const STRATEGIES = [
    {id: "fastest", label: "Finish fastest", desc: "Every task uses the Builder above."},
    {id: "balanced", label: "Balanced", desc: "Small tasks use a free or lower-cost coding model; the rest use the Builder."},
    {id: "conserve", label: "Save AI usage", desc: "Small and medium tasks use a free or lower-cost coding model when one can do the work."},
  ];
  function strategyRow(current) {
    const chosen = STRATEGIES.some((s) => s.id === current) ? current : "balanced";
    return `<div class="configuration-setting-row role-row">
        <div class="main-col">
          <strong>Speed vs AI usage</strong>
          <small>${escapeHtml(STRATEGIES.find((s) => s.id === chosen).desc)} Risky work (sign-in, payments, privacy, data formats) always uses the Builder.</small>
        </div>
        <select name="strategy" class="model-select" aria-label="Speed vs AI usage">${STRATEGIES.map((s) =>
          `<option value="${s.id}"${s.id === chosen ? " selected" : ""}>${escapeHtml(s.label)}</option>`).join("")}</select>
      </div>`;
  }

  function roleAssignmentsCard(state = {}) {
    const modelsData = state.models || {};
    const assignments = modelsData.assignments || {};
    const available = modelsData.available && modelsData.available.length ? modelsData.available : [
      {id: "claude-sonnet-4-6", name: "Claude Sonnet 4.6 (Recommended)", provider: "Anthropic"},
      {id: "claude-opus-4-8", name: "Claude Opus 4.8", provider: "Anthropic"},
      {id: "gemini-3.1-pro-preview", name: "Gemini 3.1 Pro", provider: "Google"},
      {id: "gemini-3-flash-preview", name: "Gemini 3 Flash", provider: "Google"},
      {id: "gpt-4o", name: "GPT-4o", provider: "OpenAI"},
      {id: "o3-mini", name: "o3-mini", provider: "OpenAI"},
      {id: "opencode/big-pickle", name: "Big Pickle (Free)", provider: "OpenCode"},
      {id: "deepseek", name: "DeepSeek Coder", provider: "Ollama"},
      {id: "kilo-auto/free", name: "Kilo Auto (Free)", provider: "Kilo Code"},
      {id: "muse-spark-1.3", name: "Muse Spark 1.3", provider: "Meta"}
    ];
    const roles = [
      {id: "architect", label: "Architect", desc: "Checks the plan and sets the standards it must meet"},
      {id: "planner", label: "Planner", desc: "Turns a request into tasks after reading the code"},
      {id: "builder", label: "Builder", desc: "Writes the code and the tests"},
      {id: "reviewer", label: "Reviewer", desc: "Reads the changes and the test results, and looks for what could break"}
    ];
    const formRows = roles.map((role) => {
      const currentVal = assignments[role.id] || "auto";
      const listed = currentVal === "auto" || available.some((m) => m.id === currentVal);
      const options = `<option value="auto"${currentVal === "auto" ? " selected" : ""}>Auto: best for each job</option>`
        + (listed ? "" : `<option value="${escapeHtml(currentVal)}" selected>${escapeHtml(currentVal)} (not available here)</option>`)
        + available.map((m) => `<option value="${escapeHtml(m.id)}"${m.id === currentVal ? " selected" : ""}>${escapeHtml(m.label || m.name || m.id)} (${escapeHtml(m.provider)})</option>`).join("");
      return `<div class="configuration-setting-row role-row">
        <div class="main-col">
          <strong>${escapeHtml(role.label)}</strong>
          <small>${escapeHtml(role.desc)}</small>
        </div>
        <select name="${escapeHtml(role.id)}" class="model-select">${options}</select>
      </div>`;
    }).join("");
    return `<section class="card configuration-card" id="team-models">
      <div class="card-h"><h2>Team Role Assignments</h2></div>
      <form class="card-b stack" id="config-models-form">
        <p class="muted">Auto picks the best model you can use for each role, from the job's size and kind, and keeps to free models when a job asks for them. Choose a model to always use it instead.</p>
        <div class="configuration-setting-list">${formRows}${strategyRow(modelsData.strategy)}</div>
        <div class="row end mt-16">
          <button class="btn primary" type="submit" disabled title="No changes were made">Save</button>
        </div>
      </form>
    </section>`;
  }

  // Provider setup is a compact inventory; the owner can install a known provider without copying a shell command.
  function renderAi(state) {
    const available = Array.isArray(state.ai?.providers);
    const ai = state.ai || {providers: [], plugins: []};
    const providers = ai.providers || [];
    const owner = state.viewer?.role !== "member";
    const keys = Array.isArray(state.keys) ? state.keys : null;
    const newIds = new Set(state.newModels || []);
    const newCount = (p) => (ai.models?.[p.id] || []).filter((m) => newIds.has(m.id)).length;
    const keyOf = (p) => keys && p.key ? keys.find((k) => k.id === p.key) : null;
    // One green word for everything that is set up; a tool with nothing to use now says so in its model count.
    const status = (p) => p.installed ? p.ready ? `<span class="pill done">Ready</span>`
        : `<span class="pill attention">${p.key_only ? "Needs API key" : "Needs sign-in"}</span>`
      : p.key_saved ? `<span class="pill attention">Not installed · API key saved</span>` : `<span class="pill">Not installed</span>`;
    const bridge = providers.find(p => p.id === "opencode");
    // Groq is left out of every job (model_usable), so it isn't offered; one connected before can still be disconnected.
    const connections = (Array.isArray(ai.opencode_providers) ? ai.opencode_providers : []).filter((c) => c.id !== "groq" || c.connected);
    const byId = new Map(connections.map(c => [c.id, c]));
    const unavailable = m => {
      const c = byId.get(m.connection);
      if (c?.out_of_usage) return "Limit reached";
      if (c && !c.connected) return "Not connected";
      if (state.free_only && (m.free !== true || (c && !c.verified_free))) return "Excluded from free-only jobs";
      if (c && !c.ready) return "Not ready";
      return m.usable === false ? "Not offered to you" : "";
    };
    const countLabel = models => {
      if (state.free_only && models.some(m => m.free == null)) return "Free model count unavailable";
      const n = models.filter(m => !unavailable(m)).length;
      return state.free_only ? `${n} free to use` : `${n} you can use`;
    };
    const modelCount = (p) => {
      const models = ai.models?.[p.id] || [];
      if (!models.length) return "";
      const fresh = newCount(p);
      const hint = !p.ready ? "" : ` · ${countLabel(models)}`;
      return `<span class="ai-tool-count">${models.length} model${models.length === 1 ? "" : "s"}${hint}${fresh ? ` · <span class="model-new-count">${fresh} new</span>` : ""}</span>`;
    };
    const permissions = (p, uninstall) => !p.yolo_supported && !uninstall ? "" : `<details class="fold">
      <summary>Advanced settings</summary><div class="stack gap-8">
      ${!p.yolo_supported ? "" : `${owner ? `<label class="yolo-switch"><input type="checkbox" role="switch" data-yolo-cli="${escapeHtml(p.cli)}"${p.auto_approve ? " checked" : ""}><span>Auto-approve commands</span></label>`
      : `<span>Auto-approve commands · ${p.auto_approve ? "On" : "Off"}</span>`}
      <p class="muted t-secondary">Allow this tool to run commands without asking. When off, even a YOLO job may pause for permission.</p>`}${uninstall}</div></details>`;
    const connectionRow = sub => {
      const included = sub.id === "opencode-zen";
      const models = (ai.models?.opencode || []).filter(m => m.connection === sub.id);
      const [label, tone] = !bridge?.installed ? ["Needs OpenCode", "muted"]
        : !sub.connected ? ["", ""]  // the Connect button says it
        : sub.out_of_usage ? ["Limit reached", "attention"]
        : sub.ready === false ? ["Not ready", "attention"]
        : ["Ready", "done"];
      const source = sub.source === "env" ? `Managed by ${sub.env_var || "environment variable"}`
        : sub.shared_with?.length ? "Key shared with Gemini CLI"
        : sub.source === "opencode" || sub.detected_in_opencode ? "Connected on this computer" : "";
      const eligibility = sub.verified_free ? "Supports free models" : "Excluded from free-only jobs";
      const detail = !bridge?.installed ? (sub.connected ? "Already connected" : "")
        : sub.out_of_usage ? sub.hold_reason || "Try again when the limit resets"
        : sub.connected && sub.ready === false ? "No models ready yet"
        : sub.connected && sub.ready && models.length ? countLabel(models)
        : !sub.connected ? ({oauth_pkce: "Browser sign-in or API key", api_key: "API key", device_code: "Device sign-in"})[sub.auth_type] : "";
      const hints = [included ? "Included with OpenCode" : "", detail, sub.connected && !included && source, !sub.verified_free || !sub.connected || !detail ? eligibility : ""].filter(Boolean);
      const canManage = owner && bridge?.installed && !included && sub.source !== "env";
      const action = canManage ? root.Html.button({
        label: sub.connected ? "Disconnect" : "Connect", tone: sub.connected ? "ghost" : "",
        attrs: `data-opencode-${sub.connected ? "disconnect" : "connect"}="${escapeHtml(sub.id)}" data-opencode-name="${escapeHtml(sub.name)}" aria-label="${sub.connected ? "Disconnect" : "Connect"} ${escapeHtml(sub.name)}"${sub.shared_with?.length ? ' data-opencode-shared="1"' : ""}`,
      }) : "";
      const pill = label ? `<span class="pill ${tone}">${label}</span>` : "";
      const title = `<span class="ai-tool-title"><span class="ai-tool-name">${root.AiIcons?.html(sub.id) || ""}${escapeHtml(sub.name)}</span>
          <span class="ai-tool-count">${escapeHtml(hints.join(" · "))}</span></span>`;
      return sub.connected && action
        ? `<details class="fold ai-tool" data-opencode-provider="${escapeHtml(sub.id)}"><summary>${title}${pill}</summary>
          <div class="ai-tool-details">${facts([
            ["Cost", sub.verified_free ? "Has free models" : "Uses your own account", sub.verified_free ? "" : "Excluded from free-only jobs"],
            ["Models", modelFact(models, sub.ready)],
            ["Sign-in", escapeHtml(source)],
          ])}<div class="row">${action}</div></div></details>`
        : `<div class="ai-connection" data-opencode-provider="${escapeHtml(sub.id)}">${title}${pill || action || '<span class="muted t-secondary">Not connected</span>'}</div>`;
    };
    // An opened row: what it is as labelled facts, then its buttons (the way in last), then what is seldom needed, folded away.
    const facts = (rows) => `<dl class="ai-facts">${rows.filter(([, value]) => value).map(([label, value, note]) =>
      `<div><dt>${label}</dt><dd>${value}${note ? `<small class="muted">${note}</small>` : ""}</dd></div>`).join("")}</dl>`;
    const help = (link) => link ? `<a href="${escapeHtml(link)}" target="_blank" rel="noopener">Official instructions ↗</a>` : "";
    const modelFact = (models, ready) => !models.length ? "" : `${models.length}${!ready ? "" : models.every(unavailable) ? " · none you can use with the current settings" : ` · ${countLabel(models)}`}`;
    const signIn = (p) => {  // the way to a tool that isn't ready, and what it does
      if (p.ready || !owner) return ["", p.ready ? "" : p.installed ? "Ask the owner to sign in." : "Ask the owner to install this tool on the computer running Orchestrator."];
      const name = `data-ai-name="${escapeHtml(p.name)}"`;
      if (p.id === "opencode") return [`<button type="button" class="btn small primary" data-free-ai>Add free AI</button>`, "Installs it, checks its free models work and turns them on. No account or terminal needed."];
      if (p.can_connect) return [`<button type="button" class="btn small primary" data-ai-connect="${escapeHtml(p.id)}" ${name}${p.installed ? " data-ai-installed" : ""}>${p.installed ? "Sign in" : "Connect"}</button>`,
        `${p.installed ? "Signs you in" : "Installs it, then signs you in"} through your browser. No terminal needed.`];
      if (!p.installed) return [`<button type="button" class="btn small primary ai-install-button" data-ai-install="${escapeHtml(p.id)}" ${name}>Install here</button>`, "Installs it on the computer running Orchestrator."];
      return ["", p.deprecated ? "" : p.key ? "Add an API key to use it." : escapeHtml(p.sign_in)];
    };
    const toolRow = (p) => {
      const models = ai.models?.[p.id] || [], key = keyOf(p), [way, how] = signIn(p);
      const local = p.id === "ollama" && p.installed && owner ? `<button type="button" class="btn small primary" data-ollama-models>Manage models</button>` : "";
      const main = way || local;
      const uninstall = owner && p.installed ? `<div class="row"><button type="button" class="btn small danger" data-ai-uninstall="${escapeHtml(p.id)}" data-ai-name="${escapeHtml(p.name)}">Uninstall</button></div>` : "";
      const buttons = `${key ? keyButtons(key, !main && !p.ready) : ""}${main}`;
      return `<details class="fold ai-tool" data-provider="${escapeHtml(p.id)}">
        <summary><span class="ai-tool-title"><span class="ai-tool-name">${root.AiIcons?.html(p.id) || ""}${escapeHtml(p.name)}</span>${p.deprecated ? `<span class="pill attention" title="${escapeHtml(p.deprecation || '')}">Legacy · use Antigravity</span>` : ""}${modelCount(p) || `<span class="ai-tool-count">${escapeHtml(p.cost_label)}</span>`}</span>${status(p)}</summary>
        <div class="ai-tool-details">
          ${p.deprecated ? `<div class="notice warn"><strong>Google sign-in deprecated</strong><p>${escapeHtml(p.deprecation)}</p></div>` : ""}
          ${facts([
            ["Cost", escapeHtml(p.cost_label), p.deprecated ? "" : escapeHtml(p.what)],
            ["Models", modelFact(models, p.ready)],
            ["API key", key && escapeHtml(statusLabel(key)), key?.id === "gemini_api_key" ? "Shared with OpenCode (Google Gemini)" : ""],
            ["Host", key?.id === "ollama_api_key" && escapeHtml(state.ollama_host || "Default local Ollama host")],
            ["Help", help(p.link)],
          ])}
          ${how || buttons ? `<div class="stack gap-8">${how ? `<p class="muted t-secondary">${how}</p>` : ""}${buttons ? `<div class="row gap-8">${buttons}</div>` : ""}</div>` : ""}
          <div class="stack gap-4">${modelTreeHtml(p.id, unavailable, ai.models?.[p.id], newIds)}${permissions(p, uninstall)}</div>
        </div>
      </details>`;
    };
    // Each kind is a card under its own title, so a title is never read as the last row of the list above it.
    const providerGroup = (id, title, items, links) => {
      const count = items.length + links.length;
      if (!count) return "";
      const extra = id === "ai-not-installed" ? " ai-provider-group-not-installed" : "";
      const group = (label, rows, render) => rows.length
        ? `<div class="card configuration-card"><div class="card-h"><h3>${label}</h3></div><div class="ai-tool-list">${rows.map(render).join("")}</div></div>` : "";
      return `<section class="ai-provider-group${extra}" id="${id}">
        <div class="ai-group-h"><h2>${title}</h2><span class="count">${count}</span></div>
        ${group(state.ollama_host ? "Ollama server" : "Local models", items.filter(p => p.id === "ollama"), toolRow)}
        ${group("AI tools", items.filter(p => p.id !== "ollama"), toolRow)}
        ${group("Providers via OpenCode", links, connectionRow)}
      </section>`;
    };
    const installed = providers.filter(p => p.installed);
    const active = bridge?.installed ? connections : [];
    const inventory = [
      providerGroup("ai-installed", "Connected",
        installed.filter(p => p.ready), active.filter(c => c.connected)),
      providerGroup("ai-available", "Available to connect",
        installed.filter(p => !p.ready), active.filter(c => !c.connected)),
      providerGroup("ai-not-installed", "Not installed",
        providers.filter(p => !p.installed), bridge?.installed ? [] : connections),
    ].join("");
    // A provider whose API key was refused is left out of Ask AI until it is fixed; this is where to fix it.
    const allConnections = Array.isArray(ai.opencode_providers) ? ai.opencode_providers : [];
    // A model that stopped answering because its provider's key was refused is the same problem, said once.
    const reported = Array.isArray(ai.problems) ? ai.problems : [];
    const refused = new Set(reported.filter((x) => x.kind !== "unreachable").map((x) => x.provider));
    const problems = reported.filter((x) => x.kind !== "unreachable" || !refused.has(String(x.provider).split("/")[0]));
    const day = (seconds) => escapeHtml(new Date(seconds * 1000).toLocaleDateString());
    const recheck = (x, tone) => `<button type="button" class="btn small ${tone}" data-ai-recheck="${escapeHtml(x.provider)}">Check again</button>`;
    // One problem: what is wrong, one line on what to do, its buttons (the first is the thing to do), and the rest folded away.
    const problem = (attr, x, title, line, buttons, details) => `<div class="notice warn stack gap-8" ${attr}="${escapeHtml(x.provider)}">
        <strong>${escapeHtml(x.name)}: ${title}</strong><p>${line}</p>
        ${buttons ? `<div class="row gap-8 wrap align-center">${buttons}</div>` : ""}
        <details class="fold"><summary>Details</summary>${details}</details></div>`;
    const problemCard = problems.length ? `<section class="card configuration-card ai-problem-card" id="ai-problems"><div class="card-h"><h2>Needs attention</h2><span class="count">${problems.length}</span></div>
      <div class="card-b stack gap-12">${problems.map((x) => {
        if (x.kind === "unreachable") {
          return problem("data-ai-unreachable", x, "not answering", `Paused until ${day(x.until)}, then tried again by itself.`, owner ? recheck(x, "primary") : "",
            `<p class="muted">It failed ${x.fails} times in a row since ${day(x.since)}. Last error: ${escapeHtml(x.reason)}</p><p class="muted">${escapeHtml(x.fix)}</p>`);
        }
        const ocMatch = allConnections.find((c) => c.id === x.provider && c.id !== "opencode-zen");
        const toolMatch = !ocMatch ? providers.find((p) => p.id === x.provider && p.can_connect) : null;
        const canConnect = Boolean(ocMatch || toolMatch);
        const connectBtn = ocMatch
          ? `<button type="button" class="btn small primary" data-opencode-connect="${escapeHtml(ocMatch.id)}" data-opencode-name="${escapeHtml(ocMatch.name || x.name)}">Connect</button>`
          : toolMatch
            ? `<button type="button" class="btn small primary" data-ai-connect="${escapeHtml(toolMatch.id)}" data-ai-name="${escapeHtml(toolMatch.name)}"${toolMatch.installed ? " data-ai-installed" : ""}>Connect</button>`
            : "";
        const off = `${x.models === 1 ? "1 model is" : `${x.models} models are`} off until it's fixed.`;
        const todo = canConnect ? (owner ? "" : " Ask the owner to reconnect it.") : " Run <code>opencode auth login</code> on this computer and enter a new key.";
        const buttons = (canConnect ? (owner ? connectBtn : "")
            : `<button type="button" class="btn small primary" data-setup-copy="opencode auth login">Copy command</button>${owner ? recheck(x, "ghost") : ""}`)
          + (owner ? `<button type="button" class="btn small ghost" data-ai-dismiss="${escapeHtml(x.provider)}">Dismiss</button>` : "");
        return problem("data-ai-problem", x, "its API key was rejected", off + todo, buttons,
          `${x.detail ? `<p class="muted">${escapeHtml(x.name)} said: <span data-ai-detail>${escapeHtml(x.detail.replace(/^Error:\s*/i, "").replace(/\s*For details,? see:?\s*https:\/\/\S+/i, ""))}</span></p>` : ""}
          <p class="muted">Its models are left out of Ask AI. Jobs that use them move on to their other allowed ones.</p>${
          /^https:\/\//.test(x.help_url || "") ? root.Html.button({ label: "How to fix", tone: "", href: x.help_url, attrs: 'target="_blank" rel="noopener noreferrer" data-ai-help' }) : ""}`);
      }).join("")}</div></section>` : "";
    const secondary = (state.machines || []).filter((m) => m.enabled !== false && m.mode === "ssh");
    const plugins = (ai.plugins || []).map((p) => `<li><strong>${escapeHtml(p.name)}</strong>: ${escapeHtml(p.why)}</li>`).join("");
    return {
      title: "AI providers & models",
      sub: ai.any_ready ? "" : "Install and connect an AI tool to plan, build, and review jobs.",
      html: `<div class="configuration-page">
        ${problemCard}
        ${available && owner && !ai.any_ready ? `<section class="card configuration-card ai-free-card"><div class="card-b row between align-center gap-12 wrap">
          <div class="stack gap-4"><strong>Start with a free AI</strong>
            <span class="muted">One click: Orchestrator installs OpenCode and turns on its free models. No account, card or terminal needed.</span></div>
          <button type="button" class="btn primary" id="ai-free-setup">Add free AI</button></div></section>` : ""}
        ${available && owner ? `<div id="ai-models-error" role="alert" hidden></div>` : ""}
        ${available ? inventory : `<section class="card configuration-card"><div class="card-b"><p class="muted">Couldn't check the AI tools on this computer. Refresh the page to try again.</p></div></section>`}
        ${secondary.length ? `<section class="card configuration-card ai-secondary-card"><div class="card-h"><h2>Other computers</h2><button type="button" class="btn small ghost" id="ai-refresh-machines">Refresh status</button></div>
          <p class="card-b muted card-note">Checks tool installation and sign-in on enabled secondary computers. It does not run model requests.</p>
          <div class="ai-machine-status-list" id="ai-secondary-computers">${secondary.map((m) => `<div class="ai-machine-status" data-ai-machine="${escapeHtml(m.name)}"><strong>${escapeHtml(m.name)}</strong><span class="muted">Checking…</span></div>`).join("")}</div>
        </section>` : ""}
        ${available ? `<section class="card configuration-card" id="ai-abilities" hidden></section>` : ""}
        ${roleAssignmentsCard(state)}
        ${keys ? (() => {
          const opencodeKeys = new Set((ai.opencode_providers || []).map((sub) => sub.setting_key).filter(Boolean));
          return otherKeysCard(keys.filter((k) => !providers.some((p) => p.key === k.id) && !opencodeKeys.has(k.id)), state);
        })() : ""}
        <section class="card configuration-card">
          <div class="card-h"><h2>Helpful plugins for your AI tools</h2></div>
          <div class="card-b stack">
            <p class="muted">Optional. They give the AI richer context while it works; Orchestrator runs without them.</p>
            <div class="row align-center gap-12">
              <a href="#/connections?section=mcp" class="btn small">Recommended tools ↗</a>
              <a href="docs/recommended-mcp-plugins.md" target="_blank" rel="noopener" class="linklike">Plugin recommendations doc ↗</a>
            </div>
            ${plugins ? `<details class="fold mt-8"><summary>See installed plugins list</summary><ul class="plain-list mt-8">${plugins}</ul></details>` : ""}
          </div>
        </section>
      </div>`,
    };
  }

  function emailConnection(email = {}) {
    if (email.status) return email;
    // The hosted UI can reach a computer whose notification service has not been upgraded yet.
    const manual = {
      gmail: {sender: email.smtp_email, saved: email.smtp_password_set},
      resend: {sender: email.resend_from_email, saved: email.resend_api_key_set},
    };
    const chosen = manual[email.provider] || {};
    return {
      ...email, manual, sender: chosen.sender, display_name: email.resend_display_name, mode: "manual",
      status: chosen.sender && chosen.saved ? "connected" : "disconnected",
    };
  }

  function emailProviderFields(provider, email) {
    const resend = provider === "resend";
    const manual = email.manual?.[provider] || {};
    const sender = resend ? email.sender || manual.sender || "" : manual.sender || "";
    const senderName = resend ? "resend_from_email" : "smtp_email";
    const secretName = resend ? "resend_api_key" : "smtp_password";
    const label = resend ? "Resend" : "Gmail";
    const secret = resend ? "API key" : "App password";
    return `<div class="stack">
      ${resend ? `<label class="field"><span>Sender on a verified domain</span><input type="email" data-email-oauth-sender value="${escapeHtml(email.provider === provider ? sender : manual.sender || "")}" autocomplete="off"></label>` : ""}
      <div class="row"><button type="button" class="btn primary" data-email-authorize>Connect ${label}</button></div>
      <details class="fold" data-email-manual>
        <summary>Manual setup</summary>
        <label class="field"><span>${resend ? "Sender on a verified domain" : "Gmail address"}</span><input type="email" name="${senderName}" value="${escapeHtml(manual.sender || "")}" autocomplete="off"></label>
        <label class="field"><span>${secret}</span><input type="password" name="${secretName}" autocomplete="new-password"${manual.saved ? ' placeholder="Leave blank to keep saved credential"' : ""}></label>
      </details>
    </div>`;
  }

  // The sender and recipients cards, shared by the email page and the Alerts page.
  function emailCards(state) {
    const email = emailConnection(state.email);
    const recipients = Array.isArray(email.recipients) ? email.recipients : [];
    const label = email.provider === "resend" ? "Resend" : "Gmail";
    const status = {connected: "Connected", reconnect: "Reconnect needed"}[email.status] || "Disconnected";
    const ready = email.status === "connected";
    const recipientRows = recipients.map((recipient) => `<div class="configuration-setting-row">
      <span class="mono">${escapeHtml(recipient)}</span>
      <button type="button" class="btn small danger" data-config-action="email-remove" data-email="${escapeHtml(recipient)}">Remove</button>
    </div>`).join("");
    return `<section class="card configuration-card" id="email-alerts">
          <div class="card-h"><h2>Email</h2><div class="row">
            <button type="button" class="btn small go" data-config-action="email-sender">Configure sender</button>
            <button type="button" class="btn small go" data-config-action="email-add">Add recipient</button>
            ${ready && recipients.length ? `<button type="button" class="btn small" data-config-action="email-test">Send test email</button>` : ""}
          </div></div>
          <div class="configuration-setting-list">
            <div class="configuration-setting-row">
              <div class="main-col">
                <strong>${label} · ${status}</strong>
                ${email.sender ? `<span class="configuration-status">${escapeHtml(email.sender)}${email.mode === "manual" ? " · Manual setup" : ""}</span>` : ""}
              </div>
              ${state.email?.status && (email.status === "connected" || email.status === "reconnect")
                ? '<button type="button" class="btn small danger" data-config-action="email-disconnect">Disconnect</button>' : ""}
            </div>
            ${recipientRows || `<div class="empty">No recipients yet</div>`}
          </div>
        </section>`;
  }

  function renderEmail(state) {
    return {
      title: "Email alerts",
      sub: "Choose who receives updates and how Orchestrator sends them.",
      html: `<div class="configuration-page">${emailCards(state)}</div>`,
    };
  }

  // This browser or phone: filled in by the page, since it depends on this device's permission and sign-in.
  function deviceCard() {
    return `<section class="card configuration-card" id="device-alerts">
          <div class="card-h"><h2>This browser or phone</h2><div class="row" id="device-alerts-actions"></div></div>
          <div class="card-b stack" id="device-alerts-body"><span class="muted">Checking…</span></div>
        </section>`;
  }

  // A notification on the Mac that runs the worker, when a job finishes.
  function desktopCard(state) {
    const on = state.desktop_notifications !== false;
    return `<section class="card configuration-card" id="desktop-alerts" data-owner-only>
          <div class="card-h"><h2>Desktop notifications</h2>
            <label class="yolo-switch"><input type="checkbox" role="switch" data-desktop-toggle${on ? " checked" : ""}><span>${on ? "On" : "Off"}</span></label></div>
          <div class="card-b stack">
            <span class="muted">Shows a desktop banner on the computer running Orchestrator when a job finishes.</span>
          </div>
        </section>`;
  }

  // Every way Orchestrator reaches you, in one place.
  function renderAlerts(state) {
    return {
      title: "Notifications",
      sub: "",
      html: `<div class="configuration-page">
        ${deviceCard()}
        ${chatCard(state.webhook || {})}
        ${emailCards(state)}
        ${desktopCard(state)}
      </div>`,
    };
  }

  // Slack & chat alerts, for the project owner.
  function chatCard(hook = {}) {
    const destination = [hook.workspace, hook.channel].filter(Boolean).join(" · ") || hook.host;
    return `<section class="card configuration-card" id="chat-alerts" data-owner-only>
          <div class="card-h"><h2>Slack &amp; chat alerts</h2><div class="row">
            ${hook.set ? '<button type="button" class="btn small" data-config-action="chat-test">Send test message</button>' : ""}
            ${hook.oauth_enabled ? `<button type="button" class="btn small go" data-config-action="chat-connect">${hook.channel ? "Change channel" : "Connect Slack"}</button>` : ""}
          </div></div>
          <div class="card-b stack">
            <strong>${hook.set ? (hook.paused ? "Connected, paused" : "Connected") : "Not set up"}</strong>
            ${hook.set ? `<span class="configuration-status">Sending to ${escapeHtml(destination)}.</span>` : ""}
            <span class="muted">${hook.paused ? "Paused. Resume to start sending alerts again." : "Sends a message when a job needs you or when a run finishes or fails."}</span>
            ${hook.set || hook.manage_url ? `<div class="row wrap">
              ${hook.set ? `<button type="button" class="btn small" data-config-action="${hook.paused ? "chat-resume" : "chat-pause"}">${hook.paused ? "Resume" : "Pause"}</button>
                <button type="button" class="btn small danger" data-config-action="chat-clear">Disconnect</button>` : ""}
              ${hook.manage_url ? `<a class="btn small" href="${escapeHtml(hook.manage_url)}" target="_blank" rel="noopener noreferrer">Manage in Slack</a>` : ""}
            </div>` : ""}
            <details class="fold"><summary>Manual setup</summary>
              <button type="button" class="btn small" data-config-action="chat-set">${hook.set ? "Replace with webhook" : "Add webhook"}</button>
            </details>
          </div>
        </section>`;
  }

  const EMAIL_SOURCES = {
    account: "Owner",
    git: "Owner (git config)",
    environment: "from ORCHESTRATOR_ALLOWED_EMAILS",
    project: "from project.json",
    settings: "Member",
    authorized_operator: "Member",
  };

  function shortDate(seconds) {
    return new Date(seconds * 1000).toLocaleString(undefined, {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"});
  }

  function renderAccess(state) {
    const emails = Array.isArray(state.allowed_emails) ? state.allowed_emails : [];
    const signIns = Array.isArray(state.sign_ins) ? state.sign_ins : [];
    const owner = state.viewer?.role !== "member";
    const current = signIns.find(s => s.current);
    const others = signIns.filter(s => !s.current);
    const emailRows = emails.map(({email, source}) => `<div class="configuration-setting-row">
      <span class="main-col"><strong>${escapeHtml(email)}</strong><small>${escapeHtml(EMAIL_SOURCES[source] || source)}</small></span>
      ${owner && (source === "settings" || source === "authorized_operator") ? `<button type="button" class="btn small danger" data-config-action="access-remove" data-email="${escapeHtml(email)}">Remove</button>` : ""}
    </div>`).join("");
    const byEmail = new Map();
    for (const session of others) {
      if (!byEmail.has(session.email)) byEmail.set(session.email, []);
      byEmail.get(session.email).push(session);
    }
    const sessionRow = s => `<li>Last used ${escapeHtml(shortDate(s.last_seen))}
      <small>Signed in ${escapeHtml(shortDate(s.created))}${s.expires ? ` · Expires ${escapeHtml(shortDate(s.expires))}` : ""}</small></li>`;
    const rows = (items, attrs = "") => `<ul class="access-log"${attrs}>${items.join("")}</ul>`;
    let lists = 0;
    const limited = items => rows(items.slice(0, 5)) + (items.length > 5
      ? `${rows(items.slice(5), ` id="access-more-${++lists}" hidden`)}${Html.showMore(`access-more-${lists}`, items.length - 5)}` : "");
    const fold = (label, count, body) => `<details class="fold access-fold">
      <summary><span>${escapeHtml(label)}</span><span class="count">${count}</span></summary>${body}</details>`;
    const sessionGroups = Array.from(byEmail, ([email, sessions]) =>
      byEmail.size === 1 ? `<strong class="access-browser">${escapeHtml(email)}</strong>${limited(sessions.map(sessionRow))}`
        : fold(email, sessions.length, limited(sessions.map(sessionRow)))).join("");
    const events = Array.isArray(state.audit) ? state.audit : [];
    const runLabels = new Map([["resume", "resumed a job"], ["dev_preview", "started a preview"],
      ["retry_verification", "resumed verification"]]);
    const eventText = (entry) => {
      const who = escapeHtml(entry.who || "Someone");
      if (entry.event === "sign_in") return `${who} signed in`;
      if (entry.event === "sign_in_refused") return `${who} was refused sign-in`;
      if (entry.event === "sign_out") return `${who} signed out`;
      if (entry.event === "sign_in_ended") return `${who} ended a sign-in`;
      if (entry.event === "email_allowed" || entry.event === "access_granted") return `${who} granted access to ${escapeHtml(entry.email || "an email")}`;
      if (entry.event === "email_removed" || entry.event === "access_revoked") return `${who} revoked access for ${escapeHtml(entry.email || "an email")}`;
      if (entry.event === "settings_changed") return `${who} changed ${escapeHtml(entry.part || "configuration")} settings`;
      if (entry.event === "run_started") {
        const action = runLabels.get(entry.action);
        return `${who} ${action || "started " + escapeHtml(String(entry.action || "a run").replaceAll("_", " "))}`;
      }
      if (entry.event === "denied") return `${who} was denied permission to ${escapeHtml(entry.what || "perform an owner action")}`;
      return `${who}: ${escapeHtml(String(entry.event || "activity").replaceAll("_", " "))}`;
    };
    const security = new Set(["sign_in", "sign_in_refused", "sign_out", "sign_in_ended", "email_allowed",
      "email_removed", "access_granted", "access_revoked", "denied", "settings_changed"]);
    const auditRow = entry => `<li>${eventText(entry)}
      <small>${escapeHtml(shortDate(entry.at))}${entry.ip && entry.ip !== "server" ? ` · IP ${escapeHtml(entry.ip)}` : ""}</small></li>`;
    const history = (label, entries) => entries.length ? fold(label, entries.length, limited(entries.map(auditRow))) : "";
    const computer = root.state?.project?.computer?.name;
    return {
      title: "Access & permissions",
      sub: computer ? `Who can sign in to ${computer}` : "Who can sign in to this computer remotely",
      html: `<div class="configuration-page">
        <section class="card configuration-card">
          <div class="card-h"><h2>Allowed emails</h2>${owner ? '<button type="button" class="btn small go" data-config-action="access-add">Add email</button>' : ""}</div>
          <div class="configuration-setting-list">${emailRows || `<div class="empty">No one yet, so sign-in is closed. The access token still works.</div>`}</div>
        </section>
        <section class="card configuration-card">
          <div class="card-h"><h2>Sessions</h2></div>
          <div class="card-b stack gap-8">
            ${current ? `<div class="row wrap gap-8 align-center"><span class="main-col access-browser"><strong>This browser</strong>
              <span>${escapeHtml(current.email)}</span><small>Signed in ${escapeHtml(shortDate(current.created))}${current.expires ? ` · Expires ${escapeHtml(shortDate(current.expires))}` : ""}</small></span>
              <button type="button" class="btn small" data-config-action="access-revoke" data-current>Sign out</button></div>` : ""}
            ${others.length ? fold("Other sessions", others.length, `<p class="muted t-secondary">Unexpired sign-ins grouped by email. One browser can have multiple sessions.</p>${sessionGroups}`) : ""}
            ${!signIns.length ? '<p class="muted">No email sessions. Access tokens aren’t listed here.</p>' : ""}
          </div>
        </section>
        ${owner && events.length ? `<section class="card configuration-card">
          <div class="card-h"><h2>Recent activity</h2></div>
          <div class="card-b">
            ${history("Sign-ins & permissions", events.filter(e => security.has(e.event)))}
            ${history("Other activity", events.filter(e => !security.has(e.event)))}
          </div>
        </section>` : ""}
      </div>`,
    };
  }

  function renderModels(state) {
    const combined = renderAi(state);
    return {
      ...combined,
      title: "Models",
      sub: "Which AI model each role uses by default, and supported provider models.",
    };
  }

  function renderAiInstructions(state) {
    const rolePrompts = Array.isArray(state.role_prompts) ? state.role_prompts : [];
    const promptCards = rolePrompts.map((rp) => {
      const actionLabel = `${rp.custom ? "Edit" : "Customize"} ${rp.name}`;
      return `
      <div class="configuration-setting-row configuration-role-row">
        <div class="main-col">
          <div class="configuration-role-head">
            <strong>${escapeHtml(rp.name)}</strong>
            <div class="row configuration-role-actions">
              ${rp.custom ? `<button type="button" class="btn small danger" data-config-action="prompt-revert" data-id="${escapeHtml(rp.id)}">Revert</button>` : ""}
              <button type="button" class="btn small ghost icon-only" data-config-action="prompt-edit" data-id="${escapeHtml(rp.id)}" data-name="${escapeHtml(rp.name)}" data-content="${escapeHtml(rp.content || "")}" aria-label="${escapeHtml(actionLabel)}" title="${escapeHtml(actionLabel)}"><svg class="icon icon-sm" aria-hidden="true"><use href="#i-square-pencil"/></svg></button>
            </div>
          </div>
          <span class="configuration-status">${rp.custom ? "Custom instructions active" : "Using system defaults"}</span>
          <small>${escapeHtml(rp.description)} (${escapeHtml(rp.file)})</small>
        </div>
      </div>
    `;
    }).join("");
    return {
      title: "Project instructions",
      sub: root.state?.project?.name ? `${root.state.project.name} · Instructions shared with AI agents working on this project` : "Customize system prompts and behavioral guidelines for each specialized agent role.",
      html: `<div class="configuration-page">
        <section class="card configuration-card">
          <div class="card-h"><h2>Specialized Agent Roles</h2><span class="count">${rolePrompts.length}</span></div>
          <div class="configuration-setting-list">${promptCards || `<div class="empty">No role prompts found.</div>`}</div>
        </section>
      </div>`,
    };
  }

  // What an SSH worker may do for this project (compute placement). Each change saves at once.
  const HELPER_SETTINGS = [
    {id: "verification_helper", label: "Runs checks", desc: "Split checks can run here."},
    {id: "task_helper", label: "Runs AI tasks", desc: "In Act mode, plan tasks and whole jobs can run here, with this computer's own AI sign-ins."},
    {id: "takes_jobs", label: "Can be given whole jobs", desc: "The scheduler may hand it a whole job. Off for a helper that should only help."},
  ];
  function helperControls(m) {
    return `<div class="helper-settings">${HELPER_SETTINGS.map((h) => `<label class="check" title="${escapeHtml(h.desc)}"><input type="checkbox" data-helper-setting="${h.id}" data-name="${escapeHtml(m.name)}"${m[h.id] ? " checked" : ""}><span>${escapeHtml(h.label)}</span></label>`).join("")}</div>`;
  }

  const PLACEMENT_MODES = [
    {id: "act", label: "Auto (use faster computers)", desc: "Tasks run on any available computer when it would finish sooner."},
    {id: "explain", label: "This computer only (preview)", desc: "Run everything here, and show which computer would be faster."},
    {id: "off", label: "This computer only", desc: "Run all tasks on this computer."},
    {id: "trial", label: "Compare speed (50/50)", desc: "Send half of jobs to other computers so Analytics can compare speed."},
  ];
  const VERIFICATION_MODES = [
    {id: "assist", label: "Auto (split across computers)", desc: "Share eligible checks across available computers."},
    {id: "observe", label: "This computer only (measure)", desc: "Run everything here, and measure if splitting checks would save time."},
    {id: "off", label: "This computer only", desc: "Run all checks on this computer."},
  ];
  function placementCard(placement = {}, machines = []) {
    const hasRemote = Array.isArray(machines) && machines.some((m) => m.mode !== "local");
    if (!hasRemote) {
      return `<section class="card configuration-card" id="placement-settings">
        <div class="card-h"><h2>Where work runs</h2></div>
        <div class="card-b"><p class="muted">Auto mode is on, and everything runs on this computer until you add another computer below.</p></div>
      </section>`;
    }
    const select = (name, modes, current) => `<select data-${name}-mode aria-label="${name === "placement" ? "Where tasks run" : "Splitting checks"}">${modes.map((m) =>
      `<option value="${m.id}"${m.id === current ? " selected" : ""}>${escapeHtml(m.label)}</option>`).join("")}</select>`;
    const mode = PLACEMENT_MODES.some((m) => m.id === placement.mode) ? placement.mode : "act";
    const verify = VERIFICATION_MODES.some((m) => m.id === placement.verification_mode) ? placement.verification_mode : "assist";
    return `<section class="card configuration-card" id="placement-settings">
      <div class="card-h"><h2>Where work runs</h2></div>
      <div class="configuration-setting-list">
        <div class="configuration-setting-row"><div class="main-col"><strong>Tasks</strong><small>${escapeHtml(PLACEMENT_MODES.find((m) => m.id === mode).desc)}</small></div>${select("placement", PLACEMENT_MODES, mode)}</div>
        <div class="configuration-setting-row"><div class="main-col"><strong>Checks</strong><small>${escapeHtml(VERIFICATION_MODES.find((m) => m.id === verify).desc)}</small></div>${select("verification", VERIFICATION_MODES, verify)}</div>
      </div>
    </section>`;
  }

  function renderFleet(state) {
    const machines = Array.isArray(state.machines) ? state.machines : [];
    const rows = machines.map((m) => `
      <div class="configuration-setting-row">
        <div class="main-col">
          <strong>${escapeHtml(m.name)} <span class="badge ${m.enabled ? "good" : ""}">${m.enabled ? "Active" : "Disabled"}</span></strong>
          <span class="configuration-status">${escapeHtml(m.mode === "local" ? "Local machine" : (m.ssh_target || "Remote SSH"))} · Priority ${escapeHtml(m.priority)}</span>
          <small>Roles: ${(m.roles || []).join(", ") || "General"} ${m.xcode ? "· Xcode ready" : ""} ${m.simulator ? "· Simulator ready" : ""}</small>
        </div>
        ${m.mode !== "local" ? helperControls(m) : ""}
        <div class="row">
          ${m.mode !== "local" ? `<button type="button" class="btn small go" data-config-action="machine-install" data-name="${escapeHtml(m.name)}">Install</button>` : ""}
          <button type="button" class="btn small" data-disk-space${m.mode !== "local" ? ` data-machine="${escapeHtml(m.name)}"` : ""}>Free space</button>
          <button type="button" class="btn small" data-config-action="machine-toggle" data-name="${escapeHtml(m.name)}">${m.enabled ? "Disable" : "Enable"}</button>
          <button type="button" class="btn small" data-config-action="machine-slow" data-name="${escapeHtml(m.name)}" title="Say so when this computer is sluggish for you; Analytics shows whether it happens while it works on jobs.">Report slowness</button>
          ${m.mode !== "local" ? `<button type="button" class="btn small danger" data-config-action="machine-remove" data-name="${escapeHtml(m.name)}">Remove</button>` : ""}
        </div>
      </div>
    `).join("");
    const hasRemote = machines.some((m) => m.mode !== "local");
    return {
      title: "Computers",
      sub: "Account & project · Manage connected computers and execution eligibility",
      html: `<div class="configuration-page">
        ${placementCard(state.placement, machines)}
        <section class="card configuration-card">
          <div class="card-h">
            <h2>Connected computers</h2>
            <div class="row">
              ${root.Html.moreMenu([
                ...(root.Account?.active?.() ? [["Your computers", 'href="#/computers"', "The computers on your account."]] : []),
                ["Manage access", 'href="#/config/access"', "Choose who can sign in."],
                ...(hasRemote ? [["Sync code", 'data-config-action="fleet-sync"', "Copy this computer's code to the others."]] : []),
                ["Test LLMs", 'data-config-action="fleet-llm"', "Check that each AI answers. This uses a little of your AI quota."],
              ], {icon: true, ariaLabel: "More for connected computers"})}
              <button type="button" class="btn small" data-config-action="fleet-check">Check health</button>
              <button type="button" class="btn small primary" data-config-action="fleet-add">Add computer</button>
            </div>
          </div>
          <div class="configuration-setting-list">${rows || `<div class="empty">No computers configured yet.</div>`}</div>
        </section>
        <section class="card configuration-card">
          <div class="card-h"><h2>Job failover</h2></div>
          <div class="card-b stack">
            <label class="check"><input type="checkbox" data-failover-setting${(() => { try { return root.localStorage?.getItem("orchestrator_auto_failover") === "true" ? " checked" : ""; } catch { return ""; } })()}><span><strong>Auto-handoff jobs on low disk space</strong><br><span class="muted">Automatically move and run jobs on another online paired Mac with ≥15 GB free.</span></span></label>
          </div>
        </section>
      </div>`,
    };
  }

  function renderFirebase(state) {
    const fb = state.firebase || {};
    return {
      title: "Tester build setup",
      sub: "Configure Firebase App Distribution for builds you send from Delivery.",
      html: `<div class="configuration-page">
        <section class="card configuration-card">
          <div class="card-h"><h2>Firebase distribution settings</h2></div>
          <form class="card-b stack" id="config-firebase-form">
            <div class="notice ${(fb.gaps || []).length ? "" : "good"}">
              ${(fb.gaps || []).length ? `<strong>Not ready to send test builds</strong><ul>${fb.gaps.map((g) => `<li>${escapeHtml(g)}</li>`).join("")}</ul>` : "✓ Ready to send test builds."}
            </div>
            <label class="field"><span>Firebase App ID</span><input type="text" name="firebase_app_id" value="${escapeHtml(fb.app_id || "")}" placeholder="1:1234567890:ios:abcdef123456"><small>From Firebase Project Settings &gt; General &gt; Your apps.</small></label>
            <label class="field"><span>Tester Groups</span><input type="text" name="firebase_tester_groups" value="${escapeHtml(fb.tester_groups || "testers")}" placeholder="testers, qa-team"><small>Comma-separated tester group names configured in Firebase Console.</small></label>
            <label class="field"><span>Tester invite link (optional)</span><input type="url" name="firebase_invite_url" value="${escapeHtml(fb.invite_url || "")}" placeholder="https://appdistribution.firebase.dev/i/…"><small>In Firebase Console &gt; App Distribution &gt; Testers &amp; Groups, open a group and copy its invite link. People who open it can join the group and install builds without you adding them one by one. Shown on the Delivery page to copy and share.</small></label>
            <label class="field"><span>Service Account Key Path (optional)</span><input type="text" name="firebase_service_account_path" value="${escapeHtml(fb.service_account_path || "")}" placeholder="~/.orchestrator/firebase-service-account.json"><small>Or set GOOGLE_APPLICATION_CREDENTIALS in your environment.</small></label>
            <div class="row end"><button class="btn primary" type="submit">Save settings</button></div>
          </form>
        </section>
      </div>`,
    };
  }

  function renderVerification(state) {
    const xc = state.xcode_cloud || {};
    const autoVerify = state.auto_verify !== false;
    return {
      title: "Verification",
      sub: "Automatically check changes after jobs and before delivery.",
      html: `<div class="configuration-page">
        <section class="card configuration-card">
          <div class="card-b stack gap-12">
            <label class="yolo-switch">
              <input type="checkbox" role="switch" id="verification-auto-toggle"${autoVerify ? " checked" : ""}>
              <span>Automatically check changes</span>
            </label>
            <p class="muted t-secondary m-0">Run relevant tests and build checks after changes. Mandatory safety and completion checks remain enforced.</p>
            <details class="fold">
              <summary>Additional checks</summary>
              <div class="stack gap-12 pt-8">
                <div class="stack gap-4">
                  <strong>Cloud verification</strong>
                  <p class="muted t-secondary m-0">${xc.configured ? "Xcode Cloud configuration detected in this repository." : "Optional cloud builds and CI providers are managed under Integrations."}</p>
                  <div class="row"><a class="btn small ghost" href="#/connections">Builds &amp; verification</a></div>
                </div>
                <div class="stack gap-4">
                  <strong>Build and test commands</strong>
                  <p class="muted t-secondary m-0">Configure test suites, frameworks, and automated checks.</p>
                  <div class="row"><a class="btn small ghost" href="#/tests">Open Tests</a></div>
                </div>
                <div class="stack gap-4">
                  <strong>Required checks before delivery</strong>
                  <p class="muted t-secondary m-0">Manage build targets, signing, and pre-delivery prerequisites.</p>
                  <div class="row"><a class="btn small ghost" href="#/delivery/setup">Delivery setup</a></div>
                </div>
                <div class="stack gap-4">
                  <strong>Verification environment</strong>
                  <p class="muted t-secondary m-0">Inspect installed tools, SDKs, and computer readiness.</p>
                  <div class="row"><a class="btn small ghost" href="#/checkup">Project health</a></div>
                </div>
              </div>
            </details>
          </div>
        </section>
      </div>`,
    };
  }

  function renderUpdates(state) {
    return {
      title: "Software updates",
      sub: root.state?.project?.computer?.name || "",
      html: `<div class="configuration-page">
        <section class="card configuration-card">
          <div class="card-h"><h2>Orchestrator Software Updates</h2></div>
          <div class="card-b stack">
            <p>Updates pull the latest improvements, role prompts, model mappings, and bug fixes from git origin and re-install dependencies.</p>
            <div class="row">
              <button type="button" class="btn primary" data-config-action="update-local">Update Orchestrator (Local)</button>
              <button type="button" class="btn" data-config-action="update-fleet">Update Fleet-Wide</button>
            </div>
          </div>
        </section>
      </div>`,
    };
  }




  function render(section, state = {}) {
    if (section === "ai") return renderAi(state);
    if (section === "alerts") return renderAlerts(state);
    if (section === "email") return renderEmail(state);
    if (section === "access") return renderAccess(state);
    if (section === "models") return renderModels(state);
    if (section === "ai-instructions") return renderAiInstructions(state);
    if (section === "fleet") return renderFleet(state);
    if (section === "firebase") return renderFirebase(state);
    if (section === "verification") return renderVerification(state);
    if (section === "updates") return renderUpdates(state);
    return renderChooser(state);
  }

  function applyRole(role, document) {
    document.querySelectorAll("[data-owner-only]").forEach((element) => {
      element.hidden = role === "member";
    });
  }

  function canRunAction(action, state = {}) {
    return state.you?.role !== "member" || !state.actions?.[action]?.owner_only;
  }

  function createMutationGuard(send) {
    let pending = false;
    return async function run(request) {
      if (pending) return null;
      pending = true;
      try {
        return await send(request);
      } finally {
        pending = false;
      }
    };
  }

  function routeMatches(current, section) {
    if (!current || current.page !== "config") return false;
    return (current.args?.[0] || undefined) === (section || undefined);
  }

  root.ConfigurationPages = {
    groups,
    find,
    renderMenu,
    resolve,
    createMenuController,
    render,
    createMutationGuard,
    routeMatches,
    applyRole,
    canRunAction,
    chatCard,
    emailConnection,
    emailProviderFields,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);

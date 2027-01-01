"use strict";

// Shared Create composer state, draft persistence, capability gating, and hero UI.
// Reused across active-project Create (#/new), no-project setup (setup.js), and pre-connection Create.
(function (root) {
  const esc = (v) => (root.Html?.esc ? root.Html.esc(v) : String(v ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])));
  const CREATE_DRAFT_KEY = "orchestrator_create_draft";
  const LEGACY_IDEA_KEY = "orchestrator_idea";
  const DRAFT_MAX_AGE_MS = 7 * 86400000;

  const MODES = new Set(["active", "existing", "create", "import"]);
  const VALUE_KEYS = ["summary", "details", "audience", "outcome", "acceptance", "constraints", "repro", "expected", "vibe", "customVibe", "subsystems", "test_cases", "url"];

  function newDraftId() {
    if (root.crypto?.randomUUID) return root.crypto.randomUUID();
    return `draft_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
  }

  function cleanValues(raw) {
    const src = raw && typeof raw === "object" ? raw : {};
    const out = {};
    for (const k of VALUE_KEYS) {
      if (typeof src[k] === "string") out[k] = src[k].slice(0, 200000);
    }
    return out;
  }

  function cleanIntent(raw, fallbackSummary = "") {
    const src = raw && typeof raw === "object" ? raw : {};
    const mode = MODES.has(src.mode) ? src.mode : "active";
    return {
      mode,
      targetMachineId: String(src.targetMachineId || "").trim().slice(0, 200),
      targetProjectRoot: String(src.targetProjectRoot || "").trim().slice(0, 500),
      targetProjectName: String(src.targetProjectName || "").trim().slice(0, 200),
      platform: String(src.platform || "").trim().slice(0, 200),
      visibility: src.visibility === "public" ? "public" : "private",
      durableContext: String(src.durableContext || "").slice(0, 20000),
      originalRequest: String(src.originalRequest || fallbackSummary || "").slice(0, 20000),
    };
  }

  function cleanAttachments(raw) {
    if (!Array.isArray(raw)) return [];
    return raw.filter((u) => u && typeof u === "object" && (u.name || u.path || u.link)).slice(0, 30).map((u) => ({
      source: u.source ? String(u.source).slice(0, 40) : undefined,
      name: String(u.name || "").slice(0, 300),
      path: u.path ? String(u.path).slice(0, 500) : undefined,
      size: typeof u.size === "number" ? u.size : undefined,
      note: u.note ? String(u.note).slice(0, 500) : undefined,
      computer: u.computer ? String(u.computer).slice(0, 200) : undefined,
      folder: u.folder ? String(u.folder).slice(0, 500) : undefined,
      link: u.link && typeof u.link === "object" ? {
        provider: String(u.link.provider || "").slice(0, 40),
        ref: String(u.link.ref || "").slice(0, 500),
        canonical_ref: u.link.canonical_ref ? String(u.link.canonical_ref).slice(0, 200) : undefined,
      } : undefined,
    }));
  }

  function cleanDraft(raw, now = Date.now()) {
    if (!raw || typeof raw !== "object") return null;
    if (raw.at && !(now - Number(raw.at) < DRAFT_MAX_AGE_MS)) return null;
    const v = cleanValues(raw.v);
    const intent = cleanIntent(raw.intent, v.summary || "");
    const attachments = cleanAttachments(raw.attachments);
    const hasContent = Boolean(
      Object.entries(v).some(([k, val]) => k !== "vibe" && String(val || "").trim())
      || intent.originalRequest.trim()
      || attachments.length
      || intent.mode === "import"
    );
    if (!hasContent) return null;
    const pendingPreviewRef = raw.pendingPreviewRef && typeof raw.pendingPreviewRef === "object" && raw.pendingPreviewRef.provider && raw.pendingPreviewRef.ref
      ? {
          provider: String(raw.pendingPreviewRef.provider).slice(0, 40),
          ref: String(raw.pendingPreviewRef.ref).slice(0, 500),
          canonical_ref: raw.pendingPreviewRef.canonical_ref ? String(raw.pendingPreviewRef.canonical_ref).slice(0, 200) : undefined,
        }
      : null;
    return {
      draftId: String(raw.draftId || newDraftId()),
      idempotencyKey: String(raw.idempotencyKey || raw.draftId || newDraftId()),
      intent,
      v,
      type: typeof raw.type === "string" ? raw.type : "freestyle",
      overrides: raw.overrides && typeof raw.overrides === "object" ? { ...raw.overrides } : {},
      added: Array.isArray(raw.added) ? raw.added.filter((x) => typeof x === "string") : [],
      attachments,
      pendingPreviewRef,
      yolo: Boolean(raw.yolo),
      free: Boolean(raw.free),
      projectCreatedRoot: String(raw.projectCreatedRoot || "").trim(),
      jobCreatedId: String(raw.jobCreatedId || "").trim(),
      at: Number(raw.at || now),
    };
  }

  function migrateLegacyIdea(storage = root.localStorage, now = Date.now()) {
    try {
      const raw = storage.getItem(LEGACY_IDEA_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return null;
      const pitch = String(parsed.pitch || "").trim().slice(0, 600);
      const name = String(parsed.name || "").trim().slice(0, 80);
      const existing = parsed.existing === true;
      if (!pitch && !existing) {
        storage.removeItem(LEGACY_IDEA_KEY);
        return null;
      }
      // Non-destructive: keep legacy key if a unified draft already exists.
      if (storage.getItem(CREATE_DRAFT_KEY)) return null;
      const draft = cleanDraft({
        draftId: `migrated_${now}`,
        idempotencyKey: `migrated_${now}`,
        intent: existing ? { mode: "import" } : { mode: "create", targetProjectName: name, durableContext: pitch, originalRequest: pitch },
        v: { summary: pitch },
        type: "freestyle",
        added: [],
        at: now,
      }, now);
      if (draft) {
        storage.setItem(CREATE_DRAFT_KEY, JSON.stringify(draft));
        storage.removeItem(LEGACY_IDEA_KEY);
        return draft;
      }
    } catch { /* storage blocked or invalid */ }
    return null;
  }

  function matchesTarget(draft, { machineId = "", projectRoot = "" } = {}) {
    if (!draft?.intent) return false;
    if (draft.intent.targetMachineId && machineId && draft.intent.targetMachineId !== machineId) return false;
    if (draft.intent.targetProjectRoot && projectRoot && draft.intent.targetProjectRoot !== projectRoot) return false;
    return true;
  }

  function loadPendingDraft(storage = root.localStorage, now = Date.now()) {
    migrateLegacyIdea(storage, now);
    try {
      const raw = storage.getItem(CREATE_DRAFT_KEY);
      if (!raw) return null;
      const draft = cleanDraft(JSON.parse(raw), now);
      if (!draft) {
        storage.removeItem(CREATE_DRAFT_KEY);
        return null;
      }
      return draft;
    } catch {
      return null;
    }
  }

  function savePendingDraft(draft, storage = root.localStorage, now = Date.now()) {
    const cleaned = cleanDraft({ ...(draft || {}), at: now }, now);
    try {
      if (cleaned) storage.setItem(CREATE_DRAFT_KEY, JSON.stringify(cleaned));
      else storage.removeItem(CREATE_DRAFT_KEY);
    } catch { /* storage blocked */ }
    return cleaned;
  }

  function clearPendingDraft(storage = root.localStorage) {
    try { storage.removeItem(CREATE_DRAFT_KEY); } catch { /* nothing kept */ }
  }

  // Default target based on current context without forcing an extra project-picker step.
  function defaultTarget({ connected = false, project = null, projects = [] } = {}) {
    if (project?.root) {
      return { mode: "active", targetProjectRoot: project.root, targetProjectName: project.name || "" };
    }
    if (!connected) {
      return { mode: "create", targetProjectRoot: "", targetProjectName: "" };
    }
    if (Array.isArray(projects) && projects.length > 0) {
      return { mode: "existing", targetProjectRoot: projects[0].root || "", targetProjectName: projects[0].name || "" };
    }
    return { mode: "create", targetProjectRoot: "", targetProjectName: "" };
  }

  // Gate individual capabilities by their real backend dependencies (no blanket lock, no dead disabled controls).
  function capabilities({
    connected = false,
    project = null,
    features = [],
    testCases = [],
  } = {}) {
    const hasProject = Boolean(project?.root);
    return {
      canSuggest: Boolean(connected && hasProject),
      canInterpret: Boolean(connected && hasProject),
      canUploadFiles: Boolean(connected && hasProject),
      canPickLogs: Boolean(connected && hasProject),
      canPickFeatures: Boolean(connected && hasProject && Array.isArray(features) && features.length > 0),
      canImportTestCases: Boolean(connected && hasProject && Array.isArray(testCases) && testCases.length > 0),
      canCreateProject: Boolean(connected),
      canImportCodebase: Boolean(connected),
    };
  }

  // Derive a short, pithy project name from a freeform request when none was explicitly provided.
  function deriveProjectName(requestText) {
    const firstLine = String(requestText || "").trim().split(/\r?\n/)[0] || "";
    const stripped = firstLine
      .replace(/^(?:i\s+want\s+to\s+|we\s+need\s+(?:to\s+)?|please\s+)?(?:build|create|make|start|design|write|implement|develop)\s+/i, "")
      .replace(/^(?:a|an|the)\s+/i, "")
      .replace(/^(?:(?:mobile|web|ios|android|macos|desktop)\s+)*(?:app|application|website|web\s+app|tool|game|platform|service|system|project|product|site)\s+(?:that|which|to|for|where|with)\s+/i, "")
      .replace(/^(?:mimics?|emulates?|simulates?|clones?|copies|recreates?|helps?\s+(?:people|users?)\s+|lets?\s+(?:people|users?)\s+|allows?\s+(?:people|users?)\s+)/i, "")
      .replace(/[^\w\s-]/g, " ")
      .trim();
    const rawWords = stripped ? stripped.split(/\s+/).filter(Boolean) : [];
    const filler = new Set([
      "a", "an", "the", "that", "which", "who", "what", "where", "when", "with", "for",
      "from", "into", "onto", "about", "and", "or", "of", "in", "on", "to", "by", "my",
      "our", "their", "your", "its", "people", "users", "user", "mimic", "mimics",
      "emulate", "emulates", "simulate", "simulates", "helps", "help", "lets", "let",
      "allows", "allow", "app", "apps", "application", "web", "website", "tool", "tools",
      "project", "product", "system", "platform", "site",
    ]);
    const meaningful = rawWords.filter((w) => !filler.has(w.toLowerCase()));
    const chosen = (meaningful.length ? meaningful : rawWords).slice(0, 3);
    if (!chosen.length) return "New Project";
    const titled = chosen.map((w) => (/[A-Z]/.test(w.slice(1)) || w === w.toUpperCase() ? w : w[0].toUpperCase() + w.slice(1).toLowerCase()));
    let out = titled.join(" ");
    if (out.length > 32) {
      out = out.slice(0, 32).replace(/\s+\S*$/, "").trim() || out.slice(0, 32);
    }
    return out || "New Project";
  }

  // Shared hero composer markup (same classes and structure as #/new).
  function renderHeroShell({
    heroHeading = "Ready to create?",
    headingTarget = "",
    showHeading = true,
    showModeToggles = true,
    showSubmit = true,
    submitStyle = "arrow",
    compact = false,
    noValidate = false,
    summary = "",
    placeholder = "Add a way for users to save and share their favorites",
    yolo = false,
    free = false,
    modeSettings = "",
    projectFreeOnly = false,
    canAddContext = false,
    contextMenuHtml = "",
    noticeHtml = "",
    targetHtml = "",
    requestFieldHtml = "",
    afterEntryHtml = "",
    submitLabel = "Continue",
    submitTitle = "Continue",
    submitType = "button",
    formId = "new-job",
    requestBoxId = "nj-request-box",
    submitId = "nj-continue",
  } = {}) {
    const hasText = String(summary || "").trim().length > 0;
    const fieldHtml = requestFieldHtml || `<label class="field"><span>What do you want to build or do?</span><textarea name="summary" id="${esc(requestBoxId)}" required rows="2" maxlength="20000" placeholder="${esc(placeholder)}">${esc(summary)}</textarea></label>`;
    return `<div class="nj-hero${compact ? " nj-hero-compact" : ""}">
      <form class="nj-hero-form stack" id="${esc(formId)}"${noValidate ? " novalidate" : ""}>
        <div id="nj-disk-warning" hidden></div>
        ${noticeHtml}
        ${showHeading ? `<div class="nj-hero-head">
          <h2 class="nj-hero-title">${esc(heroHeading)}${headingTarget ? ` ${headingTarget} project?` : ""}</h2>
        </div>` : ""}
        ${targetHtml}
        <div class="nj-entry">
          ${fieldHtml}
          <div class="nj-entry-footer">
            ${canAddContext ? `<div class="nj-entry-actions row gap-8">${contextMenuHtml}</div>` : `<div></div>`}
            <div class="nj-entry-right row gap-8 align-center">
              ${showModeToggles ? `<div class="nj-mode-toggles" id="nj-mode-toggles">
                <label class="nj-toggle nj-toggle-yolo" title="YOLO (Autopilot): runs without confirmations or review pauses">
                  <input type="checkbox" class="sr-only" aria-label="YOLO (Autopilot)" name="yolo"${yolo ? " checked" : ""}>
                  <svg class="icon" aria-hidden="true"><use href="#i-bolt"/></svg>
                </label>
                <label class="nj-toggle nj-toggle-free${projectFreeOnly ? " is-locked" : ""}" title="${projectFreeOnly ? "Use free AI only: on for this whole project (Configuration › AI)" : "Use free AI only: only uses free models"}">
                  <input type="checkbox" class="sr-only" aria-label="Use free AI only" name="free"${(projectFreeOnly || free) ? " checked" : ""}${projectFreeOnly ? " disabled" : ""}${projectFreeOnly ? ' data-why="This project uses free AI only (Configuration › AI)."' : ""}>
                  <svg class="icon" aria-hidden="true"><use href="#i-leaf"/></svg>
                </label>
              </div>` : ""}
              ${!showSubmit ? "" : submitStyle === "button"
                ? `<button class="btn primary" type="${esc(submitType)}" id="${esc(submitId)}" data-why="${hasText ? "" : "Describe what you want first."}"${hasText ? "" : " disabled"}>${esc(submitLabel)}</button>`
                : `<button class="btn primary icon-only nj-submit-arrow" type="${esc(submitType)}" id="${esc(submitId)}" aria-label="${esc(submitTitle)}" title="${esc(submitTitle)}"${hasText ? "" : ' hidden disabled aria-hidden="true"'}><svg class="icon" aria-hidden="true"><use href="#i-arrow-up"/></svg></button>`}
            </div>
          </div>
        </div>
        ${modeSettings}
        ${afterEntryHtml}
      </form>
    </div>`;
  }

  const PROJECT_EXAMPLES = [
    "Build an app that helps people plan their meals for the week",
    "Create a multiplayer game where friends compete in puzzles",
    "Build a marketplace for local businesses",
    "Create a tool that automatically organizes documents",
    "Design a website for a photography portfolio",
  ];

  const JOB_EXAMPLES = [
    "Add a way for users to save and share their favorites",
    "Fix the issue that occurs when users sign in",
    "Simplify the navigation and improve the layout",
    "Improve the app’s loading performance",
    "Add tests for the user registration flow",
  ];

  function startTypewriterPlaceholder(box, { examples = JOB_EXAMPLES, shouldPause = () => false } = {}) {
    if (!box) return;
    const list = Array.isArray(examples) && examples.length ? examples : JOB_EXAMPLES;
    if (root.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches) {
      box.placeholder = list[0];
      return;
    }
    let exampleIndex = 0;
    let timer = null;
    const showNext = () => {
      if (!box.isConnected) return;
      if (box.value || shouldPause()) {
        timer = setTimeout(showNext, 400);
        return;
      }
      box.classList.remove("nj-example-reveal");
      box.classList.add("nj-example-conceal");
      timer = setTimeout(() => {
        if (!box.isConnected) return;
        if (box.value || shouldPause()) {
          box.classList.remove("nj-example-conceal");
          timer = setTimeout(showNext, 400);
          return;
        }
        exampleIndex = (exampleIndex + 1) % list.length;
        box.placeholder = list[exampleIndex];
        box.classList.remove("nj-example-conceal");
        box.classList.add("nj-example-reveal");
        timer = setTimeout(showNext, 3600);
      }, 700);
    };
    box.placeholder = list[exampleIndex];
    box.classList.add("nj-example-reveal");
    timer = setTimeout(showNext, 3600);
    return () => {
      if (timer) clearTimeout(timer);
      box.classList.remove("nj-example-conceal", "nj-example-reveal");
    };
  }

  function renderCreateMenuItems({ hasProject = false } = {}) {
    const item = (href, icon, label) => `<a class="create-menu-item" role="menuitem" href="${href}">
      <svg class="icon" aria-hidden="true"><use href="#i-${icon}"/></svg><strong>${label}</strong></a>`;
    return (hasProject ? item("#/new", "jobs", "New job") : "") + item("#/new-project", "folder", "New project");
  }

  function renderCreateMenu({ projectName = "", hasProject = false } = {}) {
    return `<details class="more create-menu" id="create-menu">
      <summary class="btn primary home-new-job-btn"><svg class="icon" aria-hidden="true"><use href="#i-plus"/></svg><span>Create</span></summary>
      <div class="more-menu create-menu-pop" role="menu">${renderCreateMenuItems({ projectName, hasProject })}</div>
    </details>`;
  }

  function renderOverrideChips(chips = []) {
    if (!Array.isArray(chips) || !chips.length) return "";
    return `<div class="nj-override-chips row gap-8 wrap" id="nj-override-chips" aria-live="polite">${chips.map((c) => `
      <span class="chip nj-override-chip" data-override-key="${esc(c.key)}">
        <button type="button" class="linklike nj-override-open" data-open-override="${esc(c.key)}">${esc(c.label)}</button>
        <button type="button" class="nj-override-remove" data-clear-override="${esc(c.key)}" aria-label="Reset ${esc(c.label)}">×</button>
      </span>`).join("")}</div>`;
  }

  root.CreateComposer = {
    CREATE_DRAFT_KEY,
    LEGACY_IDEA_KEY,
    PROJECT_EXAMPLES,
    JOB_EXAMPLES,
    newDraftId,
    cleanDraft,
    migrateLegacyIdea,
    loadPendingDraft,
    savePendingDraft,
    clearPendingDraft,
    matchesTarget,
    defaultTarget,
    capabilities,
    deriveProjectName,
    renderCreateMenu,
    renderCreateMenuItems,
    renderOverrideChips,
    renderHeroShell,
    startTypewriterPlaceholder,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);

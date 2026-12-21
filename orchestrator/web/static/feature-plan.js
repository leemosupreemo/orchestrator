(function (root) {
  "use strict";

  // The planning views: the epic breakdown to review and approve, and the plan being built.
  // Pure string rendering, so it can be tested without a browser.

  const escapeHtml = root.Html.escape;

  function layerTitle(layer) {
    return layer === 0 ? "Start with these (they don't depend on anything new)" : `Then these (layer ${layer + 1})`;
  }

  function storiesList(stories) {
    return stories?.length ? `<ul class="feature-stories">${stories.map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ul>` : "";
  }

  function requirementsList(requirements) {
    return requirements?.length ? `<ul class="feature-requirements">${requirements.map((r) => `<li>${escapeHtml(r)}</li>`).join("")}</ul>` : "";
  }

  const SLICE_TITLES = {MVP: "MVP: the smallest version that works end to end", Next: "Next", Later: "Later", "": "Not placed yet"};

  // The Epics section of the Product page: the breakdown of the product, split into what is waiting for a decision, what is approved, and what was declined.
  // Each takes the overview from /api/epics.
  const TECHNIQUES = [["", "Let Orchestrator choose"], ["story_map", "Story map: the flows people follow"], ["wbs", "Work breakdown: top-down deliverables"], ["list", "Short list"]];

  const jiraLink = (epic) => {
    const jira = epic.jira;
    if (!jira?.key) return "";
    const icon = `<svg class="icon icon-sm" aria-hidden="true"><use href="#i-jira"/></svg>`;
    return /^https:\/\//.test(jira.url || "")
      ? `<a class="jira-chip" href="${escapeHtml(jira.url)}" target="_blank" rel="noopener" title="Open ${escapeHtml(jira.key)} in Jira" aria-label="Open ${escapeHtml(jira.key)} in Jira">${icon}${escapeHtml(jira.key)}</a>`
      : `<span class="jira-chip" title="Linked to Jira epic ${escapeHtml(jira.key)}">${icon}${escapeHtml(jira.key)}</span>`;
  };

  function techniqueSelect(selected) {
    return `<div class="field epic-technique"><div class="row align-center gap-6"><label for="epic-technique">Technique</label><a class="btn small ghost icon-only epic-technique-help" href="#/help?section=breakdown-techniques" aria-label="Breakdown technique documentation" title="Learn the difference between breakdown techniques"><svg class="icon icon-sm" aria-hidden="true"><use href="#i-doc"/></svg></a></div><select id="epic-technique">${TECHNIQUES.map(([value, label]) =>
      `<option value="${value}" ${value === (selected || "") ? "selected" : ""}>${escapeHtml(label)}</option>`).join("")}</select></div>`;
  }

  // How the breakdown was made: the technique and why, how much detail, and what is still unanswered.
  function renderBreakdownInfo(breakdown) {
    if (!breakdown) return "";
    const how = breakdown.technique_name ? `<p><strong>${escapeHtml(breakdown.technique_name)}.</strong> ${escapeHtml(breakdown.rationale || "")}</p>` : "";
    const brief = breakdown.detail === "sparse"
      ? `<p class="muted">Your requirements are short, so these are broad. Add more above and break down again for a finer result.</p>` : "";
    const warnings = (breakdown.warnings || []).map((w) => `<div class="banner attention"><p>${escapeHtml(w)}</p></div>`).join("");
    return `${how}${brief}${warnings}`;
  }

  // Where an answer most likely belongs in the PRD, guessed from the question; the person can change it.
  const SECTION_CHOICES = [["features", "Core features"], ["pitch", "Pitch"], ["who", "Who it's for"], ["look", "Look and feel"], ["not", "What to exclude"]];
  function guessSection(question) {
    const q = String(question || "").toLowerCase();
    if (/\b(exclude|avoid|won't|will not|out of scope|non-goal|not include)\b/.test(q)) return "not";
    if (/\b(platform|native|cross-platform|codebase|stack|built for|ios|android|web app|language|framework|engine)\b/.test(q)) return "pitch";
    if (/\b(look|feel|style|visual|colou?r|theme|sound|animation|design|font|brand|monochrome|pixel|aesthetic)\b/.test(q)) return "look";
    if (/\b(who|audience|target|persona|customers?|age group)\b/.test(q)) return "who";
    return "features";
  }

  function _mergeOpenQuestions(breakdown, optionalQuestions) {
    const items = [];
    const seen = new Set();
    const norm = (s) => String(s || "").trim().replace(/\s+/g, " ").toLowerCase();
    for (const d of optionalQuestions || []) {
      if (!d || !d.question) continue;
      const key = norm(d.question);
      if (!key || seen.has(key)) continue;
      seen.add(key);
      items.push({
        id: d.id || "",
        question: String(d.question).trim(),
        options: Array.isArray(d.options) ? d.options.filter(Boolean) : [],
        recommended: String(d.recommended || "").trim(),
        importance: d.importance === "high_impact" ? "high_impact" : "preference",
        requires_rework: Boolean(d.requires_rework),
        rework_note: String(d.rework_note || ""),
      });
    }
    const structured = new Map(
      ((breakdown?.structured_questions || []).filter((q) => q && q.question)).map((q) => [norm(q.question), q]),
    );
    for (const raw of breakdown?.open_questions || []) {
      const text = typeof raw === "object" && raw ? String(raw.question || "").trim() : String(raw || "").trim();
      const key = norm(text);
      if (!key || seen.has(key)) continue;
      seen.add(key);
      const sq = (typeof raw === "object" && raw) || structured.get(key) || {};
      items.push({
        id: sq.id || "",
        question: text,
        options: Array.isArray(sq.options) ? sq.options.filter(Boolean) : [],
        recommended: String(sq.recommended || sq.default || "").trim(),
        importance: sq.importance === "high_impact" ? "high_impact" : "preference",
        requires_rework: false,
        rework_note: "",
      });
    }
    items.sort((a, b) => (a.importance === "high_impact" ? 0 : 1) - (b.importance === "high_impact" ? 0 : 1));
    return items;
  }

  // Collapsed optional open-questions section on the Product page (never a red "Requires attention" blocker).
  function renderQuestions(breakdown, optionalQuestions) {
    const questions = _mergeOpenQuestions(breakdown, optionalQuestions);
    if (!questions.length) return "";
    const hasDismissable = questions.some((q) => q.id);
    return `<section class="card mb-16" id="epic-questions">
      <details class="fold" id="epic-questions-fold">
        <summary class="card-h"><h2>Open questions (${questions.length})</h2><span class="pill">Optional</span></summary>
        <form class="card-b stack" id="epic-questions-form">
          <div class="stack gap-4">
            <strong>Help refine your project</strong>
            <p class="muted">Work continues while you answer.</p>
          </div>
          ${questions.map((q, i) => {
            const badge = q.importance === "high_impact"
              ? `<span class="pill working optional-impact-pill"><span aria-hidden="true">🔵</span> High impact</span>`
              : `<span class="pill optional-impact-pill"><span aria-hidden="true">⚪</span> Preference</span>`;
            const choices = q.options.length
              ? `<div class="row gap-8 wrap">${q.options.map((opt) => `<button type="button" class="btn small${q.recommended === opt ? "" : " ghost"}" data-prd-opt-answer="${escapeHtml(opt)}" data-prd-opt-id="${escapeHtml(q.id)}" data-prd-opt-question="${escapeHtml(q.question)}">${escapeHtml(opt)}</button>`).join("")}${q.id ? `<button type="button" class="btn small text muted" data-prd-opt-dismiss="${escapeHtml(q.id)}">Dismiss</button>` : ""}</div>`
              : (q.id ? `<div class="row"><button type="button" class="btn small text muted" data-prd-opt-dismiss="${escapeHtml(q.id)}">Dismiss</button></div>` : "");
            const defLine = q.recommended ? `<div class="muted t-secondary">Default: <strong>${escapeHtml(q.recommended)}</strong></div>` : "";
            const reworkLine = q.requires_rework ? `<div class="optional-rework-note t-secondary">${escapeHtml(q.rework_note || "Answering this may require reworking completed tasks.")}</div>` : "";
            return `<div class="epic-question stack gap-6" data-question="${escapeHtml(q.question)}"${q.id ? ` data-decision-id="${escapeHtml(q.id)}"` : ""}>
              <div class="row align-center justify-between gap-8 wrap"><span>${escapeHtml(q.question)}</span>${badge}</div>
              ${reworkLine}
              ${choices}
              ${defLine}
              <label class="field"><span class="sr-only">${escapeHtml(q.question)}</span><textarea name="a${i}" rows="2" maxlength="1000" placeholder="Custom answer…"></textarea></label>
            </div>`;
          }).join("")}
          <div class="row align-center gap-8">${hasDismissable ? `<button type="button" class="btn small text muted" data-prd-opt-dismiss-all="1">Dismiss all</button>` : ""}<span class="spacer"></span>
            <button type="submit" class="btn primary">Save automatically</button></div>
        </form>
      </details></section>`;
  }

  function epicDetails(e) {
    return `${e.summary ? `<span>${escapeHtml(e.summary)}</span>` : ""}${requirementsList(e.requirements)}${storiesList(e.stories)}
      ${e.depends_on?.length ? `<span class="muted">Builds on ${e.depends_on.map(escapeHtml).join(", ")}</span>` : ""}
      ${e.paths?.length ? `<span class="muted mono">${e.paths.map(escapeHtml).join(" · ")}</span>` : ""}`;
  }

  // The files that show how much of an epic is already in the project.
  const evidenceLine = (e) => e.evidence?.length ? `<span class="muted mono" title="Files that show what is already built">Already in: ${e.evidence.map(escapeHtml).join(" · ")}</span>` : "";

  // Epics waiting for a decision, grouped by release slice (story map) or in build order, each with a checkbox.
  function renderSuggested(epics, breakdown) {
    const list = (epics || []).filter((e) => e.status === "suggested");
    if (!list.length) return "";
    const storyMap = breakdown?.technique === "story_map";
    const idOf = new Map((epics || []).filter((e) => e.status !== "approved").map((e) => [e.name.toLowerCase(), e.id]));
    const item = (e) => `<label class="feature-proposal-item" data-epic="${escapeHtml(e.id)}">
        <input type="checkbox" name="chosen" data-needs="${escapeHtml((e.depends_on || []).map((d) => idOf.get(String(d).toLowerCase())).filter(Boolean).join("\u001f"))}" value="${escapeHtml(e.id)}" checked>
        <span class="stack"><strong>${escapeHtml(e.name)}${!storyMap || !e.slice ? "" : ` <span class="pill">${escapeHtml(e.slice)}</span>`}${e.state === "partial" ? ` <span class="pill idle" title="Part of this is already in the project. The job builds only what is missing.">Partly built</span>` : ""}</strong>${epicDetails(e)}${e.state === "partial" ? evidenceLine(e) : ""}</span></label>`;
    const layers = [...new Set(list.map((e) => e.layer || 0))].sort((a, b) => a - b);
    const groups = storyMap
      ? ["MVP", "Next", "Later", ""].map((slice) => ({title: SLICE_TITLES[slice], items: list.filter((e) => (e.slice || "") === slice)})).filter((g) => g.items.length)
      : layers.map((layer) => ({title: layerTitle(layer), items: list.filter((e) => (e.layer || 0) === layer)}));
    return `<section class="card mb-16" id="epic-suggested">
      <div class="card-h"><h2>Suggested features</h2><span class="count">${list.length}</span></div>
      <form class="card-b stack" id="epic-suggested-form">
        <p class="muted">In the order to build them. Untick any you don't want, then approve. An approved epic becomes a feature and a job marked Epic that waits until you plan it.</p>
        ${groups.map((g) => `<div class="feature-proposal-layer"><div class="tc-area-h">${escapeHtml(g.title)}</div>${g.items.map(item).join("")}</div>`).join("")}
        <div class="row"><span class="spacer"></span>
          <button type="button" class="btn ghost" id="epic-decline">Decline selected</button>
          <button type="submit" class="btn primary">Approve selected</button></div>
      </form></section>`;
  }

  // Approved epics, one line each: the epic (linking to its job), whether Jira has it, and whether it is built.
  function renderApproved(epics, {jiraConnected, canBuild} = {}) {
    const list = (epics || []).filter((e) => e.status === "approved");
    if (!list.length) return "";
    const row = (e) => {
      const job = e.job_info;
      const name = job ? `<a href="#/jobs/${encodeURIComponent(job.id)}">${escapeHtml(e.name)}</a>` : escapeHtml(e.name);
      const jira = e.jira?.key ? jiraLink(e)
        : jiraConnected ? `<button type="button" class="btn small ghost" data-epic-send="${escapeHtml(e.id)}">Send to Jira</button>` : "";
      const built = job?.group === "done";
      const featureId = e.feature_id || e.id;
      const snapshot = featureId ? `<a class="btn small ghost icon-only" href="#/docs/feature/${encodeURIComponent(featureId)}" aria-label="Share snapshot (.md)" title="Share snapshot (.md)"><svg class="icon icon-sm" aria-hidden="true"><use href="#i-download"/></svg></a>` : "";
      return `<div class="item epic-row" data-epic="${escapeHtml(e.id)}"><div class="main-col"><div class="title">${name}</div></div>
        <div class="side">${jira}${snapshot}<span class="pill ${built ? "done" : "idle"}">${built ? "Implemented" : "Not implemented"}</span></div></div>`;
    };
    const build = canBuild && list.some((e) => !e.job_info || e.job_info.group !== "done")
      ? `<button type="button" class="btn small primary" id="epic-build-plan" title="Plan and build the chosen epics in dependency order, independent ones at the same time">Build the plan</button>` : "";
    return `<section class="card mb-16" id="epic-approved"><div class="card-h"><h2>Approved</h2><span class="count">${list.length}</span>${build}</div>
      <div class="list">${list.map(row).join("")}</div></section>`;
  }

  // Epics the project already has: no job is made for them unless the person brings one back.
  function renderBuilt(epics) {
    const list = (epics || []).filter((e) => e.status === "built");
    if (!list.length) return "";
    return `<section class="card mb-16" id="epic-built"><details class="fold" open><summary class="card-h"><h2>Already built</h2><span class="count">${list.length}</span></summary>
      <div class="list"><p class="muted card-b">These are already in the project, so no jobs are made for them. Bring one back if it needs more work.</p>${list.map((e) => `<div class="item epic-row" data-epic="${escapeHtml(e.id)}"><div class="main-col"><div class="title">${escapeHtml(e.name)}</div>
        ${e.summary ? `<div class="meta">${escapeHtml(e.summary)}</div>` : ""}${evidenceLine(e)}</div>
        <div class="side"><button type="button" class="btn small" data-epic-restore="${escapeHtml(e.id)}">Not finished</button></div></div>`).join("")}</div></details></section>`;
  }

  function renderDeclined(epics) {
    const list = (epics || []).filter((e) => e.status === "declined");
    if (!list.length) return "";
    return `<section class="card mb-16" id="epic-declined"><details class="fold"><summary class="card-h"><h2>Declined</h2><span class="count">${list.length}</span></summary>
      <div class="list">${list.map((e) => `<div class="item epic-row" data-epic="${escapeHtml(e.id)}"><div class="main-col"><div class="title">${escapeHtml(e.name)}</div>
        ${e.summary ? `<div class="meta">${escapeHtml(e.summary)}</div>` : ""}</div>
        <div class="side"><button type="button" class="btn small" data-epic-restore="${escapeHtml(e.id)}">Bring back</button></div></div>`).join("")}</div></details></section>`;
  }

  // Epics found in the Jira project that are not here yet, to pick from.
  function renderJiraImport(found, project) {
    if (!found.length) return `<p class="muted">Every open epic in ${escapeHtml(project)} is already here.</p>`;
    return `<form class="stack" id="epic-jira-form"><p class="muted">Open epics in ${escapeHtml(project)}. Each you import becomes an approved epic with a job that waits until you plan it, and stays linked to its Jira epic.</p>
      ${found.map((i) => `<label class="feature-proposal-item"><input type="checkbox" name="keys" value="${escapeHtml(i.key)}" checked>
        <span class="stack"><strong>${escapeHtml(i.summary)} <span class="muted">${escapeHtml(i.key)}</span></strong>${i.description ? `<span class="muted">${escapeHtml(i.description.slice(0, 240))}</span>` : ""}</span></label>`).join("")}
      <div class="row"><span class="spacer"></span><button type="button" class="btn ghost" id="epic-jira-cancel">Cancel</button><button type="submit" class="btn primary">Import selected</button></div></form>`;
  }

  // "Build the plan": choose features and whether plans approve themselves. Ticked: the `preselect` ids (the approved MVP
  // epics, from the Product page), or else planned features that have no jobs yet.
  function renderStartForm(features, preselect = null) {
    const ordered = [...(features || [])].sort((a, b) => a.layer - b.layer);
    return `<p class="muted">Features are built in dependency order: each starts once everything it builds on is done, and independent
        ones run at the same time when your machines can take them. Running work is never stopped by pausing.</p>
      <fieldset class="field stack">${ordered.map((f) => `<label class="check"><input type="checkbox" name="f_${escapeHtml(f.id)}"
        ${(preselect ? preselect.has(f.id) : f.status === "planned" && !f.jobs_total) ? "checked" : ""}><span>${escapeHtml(f.name)}${f.jobs_total ? ` <span class="muted">(has ${f.jobs_total} job${f.jobs_total === 1 ? "" : "s"})</span>` : ""}</span></label>`).join("")}</fieldset>
      <label class="check"><input type="checkbox" name="auto_approve"><span>Approve plans automatically
        <small class="hint-text">Otherwise each feature's plan waits for you to approve it. Plans with an open question or the architect's concerns always wait.</small></span></label>`;
  }

  function chosenFeatures(values) {
    return Object.keys(values || {}).filter((key) => key.startsWith("f_")).map((key) => key.slice(2));
  }

  const RUN_STATE = {done: ["Done", "done"], working: ["Working", "working"], planning: ["Planning", "working"],
    attention: ["Needs you", "attention"], failed_start: ["Stuck", "failed"], waiting: ["Waiting", "muted"], ready: ["Ready", "muted"]};

  // The plan being built: each feature's state, with Pause/Resume and Stop.
  // Do the plan's branches work together? The last check in plain words, one action to check (again), and once they pass
  // (merged, built, tested), the combined build sent to testers. `act(action, params)` gives a button's attributes.
  function renderCombine(c, act) {
    if (!c || !c.branches?.length || !act) return "";
    if (c.branches.length === 1) {  // one branch: nothing to combine, so that branch is the build
      return `<div class="row gap-12 plan-combine"><span class="muted">One branch so far.</span>
        <button type="button" class="btn small" ${act("distribute", {branch: c.branches[0], notes: "Build the plan: first iteration"})}>Send this build to testers</button></div>`;
    }
    const r = c.result;
    const stale = c.stale ? ` <span class="muted">Out of date: a branch or the base has changed since.</span>` : "";
    const files = (r?.conflicts || []).map((x) => `${escapeHtml(x.branch)}${x.files.length ? ` (${x.files.map(escapeHtml).join(", ")})` : ""}`).join("; ");
    const say = !r ? `<span class="muted">${c.branches.length} branches. Each passed alone; this checks them together.</span>`
      : r.status === "pass" ? `<span class="pill done">Works together</span> <span class="muted">${r.merged.length} branches merged, build and tests pass.</span>`
      : r.status === "conflict" ? `<span class="pill failed">Conflict</span> <span class="muted">These don't merge cleanly: ${files}.</span>`
      : r.status === "build-failed" || r.status === "test-failed" ? `<span class="pill failed">${r.status === "build-failed" ? "Build fails" : "Tests fail"} together</span> <span class="muted">Each branch passed alone; the combination doesn't.</span>`
      : `<span class="muted">${escapeHtml(r.error || "Couldn't check.")}</span>`;
    const ready = r?.status === "pass" && !c.stale && r.branch;
    const send = ready ? `<button type="button" class="btn small primary" ${act("distribute", {branch: r.branch, notes: `Build the plan: ${r.merged.length} branches combined`})}>Send this build to testers</button>` : "";
    return `<div class="row gap-12 wrap plan-combine">${say}${stale}<button type="button" class="btn small${ready ? "" : " primary"}" ${act("verify_plan", {})}>${r ? "Check again" : "Check together"}</button>${send}</div>`;
  }

  function renderRun(plan, {act} = {}) {
    if (!plan) return "";
    const done = plan.rows.filter((r) => r.state === "done").length;
    const rows = plan.rows.map((r) => {
      const [label, tone] = RUN_STATE[r.state] || [r.state, "muted"];
      const name = r.job ? `<a href="#/jobs/${encodeURIComponent(r.job)}">${escapeHtml(r.name)}</a>` : escapeHtml(r.name);
      return `<div class="item" data-plan-feature="${escapeHtml(r.feature)}"><div class="main-col"><div class="title">${name}</div>
        ${r.detail ? `<div class="meta">${escapeHtml(r.detail)}</div>` : ""}</div><span class="pill ${tone}">${escapeHtml(label)}</span></div>`;
    }).join("");
    const controls = plan.finished ? `<button type="button" class="btn small" data-plan-action="stop">Dismiss</button>`
      : `${plan.paused ? `<button type="button" class="btn small primary" data-plan-action="resume">Resume</button>`
        : `<button type="button" class="btn small" data-plan-action="pause">Pause</button>`}
        <button type="button" class="btn small danger" data-plan-action="stop">Stop</button>`;
    return `<section class="card mb-16" id="plan-run">
      <div class="card-h"><h2>${plan.finished ? "The plan is built" : plan.paused ? "Building the plan (paused)" : "Building the plan"}</h2>
        <span class="count">${done}/${plan.rows.length}</span><div class="row gap-12">${controls}</div></div>
      <div class="card-b stack">${plan.auto_approve ? `<p class="muted">Plans are approved automatically unless they raise a question.</p>` : `<p class="muted">Each feature's plan waits for you to approve it.</p>`}
        <div class="list">${rows}</div>${renderCombine(plan.combine, act)}</div></section>`;
  }

  // The product roadmap: only for a product planned as milestones (a complex or large one). What is under way and what comes
  // straight after show in full; later milestones stay one line (name, outcome, what they wait for), so the whole product
  // isn't planned in detail before it has to be. Everything shown (blockers, open decisions, the next action) is worked out
  // on the computer (milestones.annotate); this only draws it. `owner` is who may record a demonstration or set a failure aside.
  const MILESTONE_STATE = {waiting: ["Waiting", "muted"], planned: ["Planned", "muted"], "in-progress": ["In progress", "working"],
    "ready-to-demonstrate": ["Ready to show", "attention"], complete: ["Complete", "done"]};
  const ROADMAP_GROUPS = [["current", "Now"], ["upcoming", "Next"], ["future", "Later"], ["complete", "Done"]];

  function renderMilestone(m, owner) {
    const [label, tone] = MILESTONE_STATE[m.status] || [m.status, "muted"];
    const pill = `<span class="pill ${tone}">${escapeHtml(label)}</span>`;
    const id = escapeHtml(m.id);
    if (m.focus === "future") {
      return `<div class="item" data-milestone="${id}"><div class="main-col"><div class="title">${escapeHtml(m.name)}</div>
        <div class="meta">${escapeHtml(m.outcome)}</div>${m.next_action ? `<div class="meta">${escapeHtml(m.next_action)}</div>` : ""}</div>${pill}</div>`;
    }
    const epics = m.epics_detail?.length ? `<ul class="feature-stories">${m.epics_detail.map((e) =>
      `<li>${escapeHtml(e.name)} <span class="muted">${e.state === "complete" ? "complete" : e.state === "in-progress" ? "in progress" : "not started"}</span></li>`).join("")}</ul>` : "";
    const criteria = m.acceptance_criteria?.length ? `<details class="advanced"><summary>Acceptance criteria</summary>${storiesList(m.acceptance_criteria)}</details>` : "";
    const stuck = (m.blockers || []).map((b) => `<div class="notice warn row gap-12 wrap"><span>${escapeHtml(b.name)}: ${escapeHtml(b.why)}</span>${
      owner ? `<button type="button" class="btn small" data-ms-waive="${escapeHtml(b.feature)}">Set aside…</button>` : ""}</div>`).join("");
    const asks = (m.decisions || []).length && !m.stop && !String(m.next_action || "").startsWith("Answer:") ? `<div class="meta">Waiting for a decision: ${m.decisions.map(escapeHtml).join("; ")}</div>` : "";
    const proof = (m.demonstrated?.criteria || []).length ? `<details class="advanced"><summary>Evidence for each criterion</summary><ul class="feature-stories">${
      m.demonstrated.criteria.map((c) => `<li>${escapeHtml(c.criterion)} <span class="muted">${escapeHtml(c.evidence)}</span></li>`).join("")}</ul></details>` : "";
    const shown = m.demonstrated ? `<div class="meta">${m.demonstration_stale ? "Shown before, but the epics have changed since: show it again." : `Shown${m.demonstrated.evidence ? ": " + escapeHtml(m.demonstrated.evidence) : "."}`}</div>${proof}` : "";
    const lacking = (m.missing_epics || []).length ? `<div class="meta">Still needed and not here: ${m.missing_epics.map(escapeHtml).join(", ")}</div>` : "";
    const better = (m.improvements || []).length ? `<details class="advanced"><summary>Optional improvements (${m.improvements.length})</summary>${storiesList(m.improvements)}<p class="muted">These don't hold the milestone back.</p></details>` : "";
    const actions = !owner ? "" : m.status === "ready-to-demonstrate" ? `<button type="button" class="btn small" data-ms-demonstrate="${id}">Show it…</button>`
      : m.status === "waiting" || m.status === "planned" ? ""   // nothing to improve before work on it has started
      : `<button type="button" class="btn small ghost" data-ms-improve="${id}">Note an improvement…</button>`;
    return `<div class="item" data-milestone="${id}"><div class="main-col"><div class="title">${escapeHtml(m.name)}</div>
      <div class="meta">${escapeHtml(m.outcome)}</div>
      <div class="meta">${m.epics_done}/${m.epics_total} epics complete</div>${epics}${lacking}${criteria}${stuck}${asks}${shown}
      ${m.next_action ? `<div class="meta"><strong>Next:</strong> ${escapeHtml(m.next_action)}</div>` : m.stop ? `<div class="meta">Done. More work on it is optional.</div>` : ""}${better}</div>
      <div class="row gap-12">${pill}${actions}</div></div>`;
  }

  // The form for showing a milestone: evidence for EACH acceptance criterion (a general remark covers none of them), an optional
  // note, and any improvements noticed. Fields are c0, c1, ... in the order of `m.acceptance_criteria`, then note and improvements.
  function renderDemonstrateForm(m) {
    const field = (name, label, hint, rows = 2) => `<label class="field"><span>${label}</span><textarea name="${name}" rows="${rows}"></textarea>${hint ? `<small class="hint-text">${hint}</small>` : ""}</label>`;
    return `<p class="muted">Say how you saw each criterion met, such as what you ran and what happened. Every criterion needs its own evidence before the milestone can be marked complete.</p>${
      (m.acceptance_criteria || []).map((c, i) => field(`c${i}`, escapeHtml(c), "")).join("")}${
      field("evidence", "Anything else (optional)", "", 2)}${field("improvements", "Optional improvements", "One per line. They don't hold the milestone back.")}`;
  }

  // The evidence typed into that form, as the computer wants it: one text per criterion, in order.
  function demonstrateBody(m, values) {
    const split = (text) => String(text || "").split("\n").map((l) => l.trim()).filter(Boolean);
    return {criteria: (m.acceptance_criteria || []).map((c, i) => String(values?.[`c${i}`] || "").trim()),
      evidence: String(values?.evidence || "").trim(), improvements: split(values?.improvements)};
  }

  function renderRoadmap(milestones, {owner = true} = {}) {
    if (!milestones?.length) return "";
    const done = milestones.filter((m) => m.status === "complete").length;
    const groups = ROADMAP_GROUPS.map(([focus, title]) => {
      const mine = milestones.filter((m) => m.focus === focus).sort((a, b) => a.layer - b.layer);
      return mine.length ? `<div class="feature-proposal-layer"><div class="tc-area-h">${title}</div><div class="list">${mine.map((m) => renderMilestone(m, owner)).join("")}</div></div>` : "";
    }).join("");
    return `<section class="card mb-16" id="roadmap"><div class="card-h"><h2>Product roadmap</h2><span class="count">${done}/${milestones.length}</span></div>
      <div class="card-b stack">${groups}</div></section>`;
  }

  root.FeaturePlan = {renderRoadmap, renderDemonstrateForm, demonstrateBody, renderBreakdownInfo, renderQuestions, guessSection, renderSuggested, renderApproved, renderBuilt, renderDeclined, renderJiraImport, techniqueSelect, jiraLink,
    requirementsList, renderStartForm, chosenFeatures, renderRun, renderCombine};
})(typeof globalThis !== "undefined" ? globalThis : window);

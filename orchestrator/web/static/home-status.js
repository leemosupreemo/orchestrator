(function (root) {
  "use strict";
  const esc = (s) => root.Html.escape(String(s ?? ""));

  // A job the AI stopped to ask about. The server, and a computer on an older version, call this state "Question for you", which
  // doesn't say the job has stopped: `reword` names it as it is shown, once, as an answer from the server arrives.
  const NEEDS_ANSWER = "Paused: needs answer";
  const WAITS_FOR_AI = "Waiting for an AI";  // nothing went wrong with the job: every AI it may use is out of usage
  // The architect stopped between parts because what was built no longer fits the plan. "Architect checkpoint" names the check, not what's wanted.
  const CHECKPOINT = "Architect checkpoint", DECISION = "Decision needed";
  // A saved reason that named no problem (risk_engine.py now says which): what to do about it instead.
  const VAGUE_REASON = "The task breakdown or proposed tests need review.";
  const PLAIN_REASON = "Check its tasks and tests, then approve it or ask for changes.";
  function reword(data) {
    if (!data || typeof data !== "object") return data;
    if (data.label === CHECKPOINT) Object.assign(data, {label: DECISION, checkpoint: true});
    for (const key of ["reason", "yolo_stop_reason"]) if (data[key] === VAGUE_REASON) data[key] = PLAIN_REASON;
    if (data.label === "Question for you") data.label = NEEDS_ANSWER;
    if (data.label === "Run interrupted" && (data.free_ai_exhausted || data.primary_cta === "connect_ai")) data.label = WAITS_FOR_AI;
    for (const value of Object.values(data)) if (value && typeof value === "object") reword(value);
    return data;
  }

  // The kind of job a request typed without a type is: what planning decided (its `kind:` tag, intake.tag_kind), else what its
  // title plainly says (one not planned yet, or planned before that was kept). "" rather than a guess that could be wrong.
  const KINDS = { feature: "Feature", bug: "Bug fix", design: "Design", coverage: "Tests", quick: "Quick change" };
  const SAYS = [
    ["bug", /^(?:please )?(?:fix|repair|resolve|debug)\b|\b(?:crash(?:es|ed|ing)?|broken|bugs?|freez(?:es|ing)|(?:doesn'?t|does not|not|stopped) work(?:ing)?)\b/i],
    ["coverage", /\b(?:unit|ui|e2e|integration|regression|end-to-end|more|missing) tests?\b|\btest coverage\b|^(?:add|write|improve|expand) tests?\b/i],
    ["design", /\b(?:redesign|restyle|mock-?ups?|wireframes?)\b/i],
    ["feature", /^(?:please )?(?:add|build|create|make|implement|introduce|support|allow|let|enable)\b/i],
  ];
  function decidedKind(job) {
    const tag = String(job.tag || "");
    if (tag.startsWith("kind:") && KINDS[tag.slice(5)]) return KINDS[tag.slice(5)];
    const title = String(job.title || "").replace(/^(?:\s*\[[^\]]*\])+\s*/, "").trim();
    return KINDS[SAYS.find(([, says]) => says.test(title))?.[0]] || "";
  }

  function category(job) {
    const st = job.state || {};
    if (st.blocker_kind || job.status === "blocked") return "blocked";
    if (st.tone === "failed" || job.status === "failed" || st.next?.action === "debug") return "failed";
    if (job.status !== "designing" && !job.question &&
        (st.next?.action === "approve" || ["Pending approval", "Approve again", "Review unavailable"].includes(st.label))) return "approval";
    return "other";
  }

  // Terminal escape sequences and control characters never reach the page.
  function clean(value) {
    return String(value ?? "").replace(/\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]/g, "")
      .replace(/[\x00-\x1f\x7f-\x9f]/g, " ").replace(/\s+/g, " ").trim();
  }

  // The server's pending_requests policy decides what each saved planning request relates to (exact lineage, equivalent
  // attempts, feature or requirement association); this only attaches the jobs it named. `visible` is the job filter
  // chosen on Home: the banners summarise exactly the jobs in view.
  function derive(jobs, archived, runs, pending, product, filters, {visible = () => true} = {}) {
    const planning = pending?.planning || runs.some(r => ["new_job", "plan_epic"].includes(r.action));
    const work = [...jobs, ...archived].filter(j => !j.corrupt);
    const knownJobIds = new Set(work.map(j => j.id));
    const recovery = (pending?.requests || []).map(request => {
      const ids = request.candidate_job_ids || [];
      const candidates = work.filter(j => ids.includes(j.id));
      const unavailable = ids.filter(id => !work.some(j => j.id === id));
      return {...request, attempts: request.attempts?.length ? request.attempts : [request], candidates, unavailable,
        needsReview: Boolean(ids.length || request.coverage_unknown)};
    });
    const hasActiveRecovery = recovery.some(r => r.active);
    const planningRuns = runs.filter(r => r && r.running && ["new_job", "plan_epic"].includes(r.action)
      && !knownJobIds.has(r.result_job || r.job) && !hasActiveRecovery);
    const shown = jobs.filter(visible);
    const running = jobs.filter(filters.working[1]);
    const attention = shown.filter(j => filters.needs_you[1](j) ||
      (filters.working[1](j) && !j.active_run && /^Paused/.test(j.state.label || "")));
    const approvals = attention.filter(j => category(j) === "approval" && !requirements(j).length);
    const hasWork = Boolean(jobs.length || archived.length || planning || planningRuns.length || recovery.length);
    const depsByJob = new Map(attention.map(j => [j.id, requirements(j)]));
    const shared = sharedRequirements(attention, depsByJob);
    return { jobs, product, planning, planningRuns, recovery, attention, approvals, running, shared, depsByJob, hasWork,
      collapsed: hasWork || Boolean(product?.sections?.length && product.sections.every(s => s.filled)) };
  }

  // Without the planner's tag in front ("[app/game] Snake engine"): the job's page has the whole title.
  function title(job) {
    const full = job.short_title || job.title || job.id;
    return full.replace(/^\[[^\]]+\]\s+(?=\S)/, "");
  }

  // Where each job comes in the product plan (epics.py): what the others are built on first.
  function buildOrder(epics) {
    const jobs = [...(epics || [])].filter(e => e.job).sort((a, b) => (a.layer || 0) - (b.layer || 0)).map(e => e.job);
    return new Map(jobs.map((id, n) => [id, n]));
  }

  function href(job) {
    return job.remote_machine
      ? `#/remote-job/${encodeURIComponent(job.remote_machine.id)}/${encodeURIComponent(job.id)}`
      : `#/jobs/${encodeURIComponent(job.id)}`;
  }

  function link(job, label, dep = null) {
    const target = dep?.id ? `${href(job)}?dep=${encodeURIComponent(dep.id)}` : href(job);
    return `<a class="btn small" href="${esc(target)}">${esc(label)}</a>`;
  }

  function button(label, action, params) {
    return `<button type="button" class="btn small" data-action="${esc(action)}" data-params="${esc(JSON.stringify(params))}">${esc(label)}</button>`;
  }

  function requirements(job) {
    const st = job.state || {};
    // Only the AI usage limit itself: other "capability" problems (a computer that can't take the job, a failed start) must stay listed.
    const isAiLimit = (d) => d.kind === "usage_limit" || d.blocker_kind === "usage_limit"
      || /^AI usage limit reached$/i.test(String(d.name || "").trim());
    const deps = (job.dependencies || []).filter(d => d.name && !isAiLimit(d));
    const open = deps.filter(d => d.status !== "ready" && d.impact !== "optional");
    const matches = (d, p) => [d.id, d.resource_id, d.finding_id].includes(p.id) ||
      d.name === p.name || (p.id === "blocker" && d.blocker_kind && d.blocker_kind === st.blocker_kind);
    return [...open, ...(st.prerequisites || []).filter(p => p.name && !isAiLimit(p) && !deps.some(d => matches(d, p)))];
  }

  function dependencyAction(job, dep, canAct) {
    if (!canAct || job.remote_machine || job.moved_to) return link(job, "View requirement", dep);
    if (dep.status === "resolving") return link(job, "View requirement", dep);
    if (dep.kind === "license" && /unity/i.test([dep.key, dep.id, dep.name].join(" ")) && dep.status !== "unverified") {
      return button("Set up license", "setup-license-modal", {job: job.id, dep});
    }
    if (dep.action === "locate_files" && dep.resource_id) {
      return button("Add reference", "locate-dep-folder", {job: job.id, resourceId: dep.resource_id});
    }
    if (dep.action === "confirm_prerequisite" && dep.finding_id) {
      return button(dep.action_label || "Confirm prerequisite", "confirm-dep-prereq", {job: job.id, id: dep.finding_id});
    }
    if (dep.action === "free_ai") return link(job, "Choose AI", dep);
    if (["choose_computer", "start_failed"].includes(dep.action)) return link(job, "See why", dep);
    if (dep.action === "install_tool") return link(job, "Review setup", dep);
    if (["check_license", "clear_lock"].includes(dep.action)) {
      const label = {check_license: "Check license", clear_lock: "Clear lock"}[dep.action];
      return button(label, "resolve-dependency", {
        id: dep.id, kind: dep.kind, key: dep.key, scope: dep.scope, scope_id: dep.scope_id || "", action: dep.action,
      });
    }
    return button("Review requirements", "open-requirements-modal", {job: job.id});
  }

  // A plan its review sent back: what the row says about it, or "". A plan that only waited for an AI has nothing to read first.
  function planFixes(job) {
    const st = job.state || {}, said = st.review_findings;
    if (st.next?.action !== "revise" || !said || st.review_stop === "resource") return "";
    const count = (said.suggestions || []).length || (said.risks || []).length;
    return `Plan needs ${count ? `${count} ${count === 1 ? "fix" : "fixes"}` : "fixes"}.`;
  }

  const MAX_WHY = 90;
  // Why the architect stopped, short enough for a row: its first clause, without the evidence in brackets (which may be cut off) and requirement ids.
  function checkpointWhy(job) {
    let why = clean(job.state?.reason).replace(/^Architect checkpoint:\s*/i, "").replace(/\s*\([^)]*(?:\)|$)/g, "")
      .replace(/\b(?:R|FR|NFR|AC|TC|REQ)-\d+(?:(?:\s*[\/,]\s*|\.\.)(?:R|FR|NFR|AC|TC|REQ)-\d+)*\s*/g, "").trim();
    why = why.split(/(?<=[.!?])\s|\s[—–]\s/)[0].replace(/[\s.…]+$/, "");
    if (why.length > MAX_WHY) return `${why.slice(0, MAX_WHY - 1).replace(/\s+\S*$/, "").replace(/[,;:\s—-]+$/, "")}…`;
    return why ? `${why}.` : "";
  }
  const atCheckpoint = (job) => Boolean(job.state?.checkpoint) || job.state?.label === CHECKPOINT;

  function jobAction(job, canAct) {
    const st = job.state || {};
    const next = st.next;
    if (job.remote_machine || job.moved_to || !canAct) return link(job, category(job) === "approval" ? "Review" : "Open");
    if (atCheckpoint(job)) return link(job, "Decide");  // the job page has the choices and the architect's findings
    // Waiting for an AI: the card says so and the job reopens by itself when one is free, so it has no button.
    if (st.primary_cta === "connect_ai" || ["connect_ai", "ai_connect"].includes(next?.action)) return "";
    if (st.primary_cta === "machine_restricted" || !next) return link(job, "Open");
    if (next.action === "confirm_prerequisite" && next.params?.id) {
      return button(next.label || "Confirm prerequisite", "confirm-dep-prereq", {job: job.id, id: next.params.id});
    }
    if (planFixes(job)) return link(job, "See fixes");  // the job page lists them beside the button that sends them to the planner
    if (["answer", "revise", "resume", "retry_verification"].includes(next.action)) {
      const nextLabel = /^Retry\b/.test(next.label) ? "Retry" : next.label?.replace(/^Resume .*/, "Resume");
      const label = next.action === "answer" ? "Answer" : nextLabel || {revise: "Revise plan", resume: "Resume", retry_verification: "Verify"}[next.action];
      return button(label, next.action, {...next.params, job: job.id});
    }
    const labels = {approve: "Review", schedule: "Review", merge: "Review merge",
      complete: "Review changes", debug: "Review failure", fix: "Review failure"};
    const label = st.label === "Design ready" && next.action === "approve" ? "Review design" : labels[next.action];
    return link(job, label || "Open");
  }

  function requirementHeading(dep) {
    if (["choose_computer", "start_failed"].includes(dep.action)) return "Didn't start";
    if (dep.status === "resolving") return `${dep.name} is being resolved`;
    if (dep.status === "unverified") return `${dep.name} needs verification`;
    return `${dep.name} required`;
  }

  function sharedRequirements(attention, depsByJob) {
    const groups = new Map();
    for (const job of attention) {
      if (job.moved_to && !job.remote_machine) continue;
      for (const dep of depsByJob.get(job.id) || []) {
        if (!dep.id || !dep.scope_id || !["computer", "project"].includes(dep.scope) ||
            !["check_license", "clear_lock", "install_tool"].includes(dep.action)) continue;
        const key = JSON.stringify([job.remote_machine?.id || "local", dep.id, dep.scope, dep.scope_id]);
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push({job, dep});
      }
    }
    return [...groups.values()].filter(group => new Set(group.map(x => x.job.id)).size > 1)
      .sort((a, b) => b.length - a.length);
  }

  const availability = (m) => m.online ? "" : m.known_presence === false ? `${m.name} · Availability unknown` : `${m.name} is offline`;
  // A remote plan can be inspected when its synced record carries one; a local plan always can.
  const inspectable = (job) => !job.moved_to && (!job.remote_machine ||
    Boolean((job.plan && (job.plan.tasks?.length || job.plan.overview || job.plan.summary)) || job.tasks?.length || job.summary));

  // A request still waiting for its plan, as Home says it: one status, why in a sentence, and the one thing to do about it. An existing
  // job may cover it (review first), it starts again by itself, a retry is already running, or it needs a retry.
  function planningState(request) {
    const outcome = request.outcome || {};
    if (request.active) return {label: "Planning", tone: "working", icon: "thinking", note: "Running again now."};
    if (request.needsReview) return {label: "Check before retrying", tone: "attention", icon: "blocked", needsYou: true, op: "review",
      note: request.candidates.length || request.unavailable.length ? "Existing jobs may cover this request." : "Some shared jobs couldn't be checked.",
      action: request.candidates.length ? "Review jobs" : "Review request"};
    // Retrying stops at the same place until the person has dealt with these: the request's page says what it is, then offers Retry.
    const blocked = {requirement_missing: "Set up", needs_input: "Add details"}[outcome.status];
    if (blocked) return {label: outcome.headline, tone: "attention", icon: "blocked", note: outcome.explanation, needsYou: true, op: "open", action: blocked,
      blocker: planningErrors(request).find(e => e !== clean(outcome.explanation)) || ""};
    const waits = Boolean(outcome.auto_resume);
    const [tone, icon] = waits ? ["neutral", "queued"] : outcome.status === "paused" ? ["neutral", "paused"]
      : outcome.status === "failed" || !outcome.status ? ["failed", "failed"] : ["attention", "blocked"];
    return {label: outcome.headline || "Planning couldn't finish", tone, icon,
      note: outcome.explanation || "Your request is saved.", needsYou: !waits, op: waits ? "" : "restart", action: waits ? "" : "Retry"};
  }

  // What was asked for, without the rest of the product pitch the new-project page puts after it.
  const requestTitle = (request) => clean(request.summary).replace(/\s+(?:Problem|Built for|Technology):\s.*$/i, "") || "New job";

  const requestPlatform = (request) => {
    if (Array.isArray(request?.platforms) && request.platforms.length) return request.platforms.join(", ");
    const m = clean(request?.summary).match(/\bBuilt for:\s*([^;\n]+?)(?:\s+Technology:|$)/i);
    return m ? m[1].trim() : "";
  };

  // It sits in the list like a job, because it is one that doesn't exist yet. Opening it goes to its detail page (#/planning/<id>).
  function planningRow(request, {canAct = true, pill = (s) => `<span class="pill ${s.tone}">${esc(s.label)}</span>`} = {}) {
    const s = planningState(request), id = esc(request.id);
    const act = canAct && s.action ? `<div class="home-job-action"><button type="button" class="btn small" data-unfinished-plan="${id}" data-op="${s.op}">${esc(s.action)}</button></div>` : "";
    const showNote = s.note && (request.outcome?.status !== "paused" || request.needsReview || request.active);
    const row = `<div class="home-job-main" data-planning-request="${id}">
      <a class="job-table-row${s.needsYou ? ` ${root.RunProgressView?.needsYouClass(s.tone) || ""}` : ""}" href="#/planning/${encodeURIComponent(request.id)}">
        <span class="col-job"><span class="col-job-main"><span class="job-title">${esc(requestTitle(request))}</span>
          <span class="job-mobile-info">${pill(s)}</span>${showNote ? `<span class="job-meta">${esc(s.note)}</span>` : ""}</span></span>
        <span class="col-type"></span><span class="col-status">${pill(s)}</span></a>${act}</div>`;
    if (!canAct || request.active || !s.needsYou) return row;
    return `<div class="job-swipe-wrap">
      <button type="button" class="job-swipe-archive" data-unfinished-plan="${id}" data-op="archive" aria-label="Archive ${esc(requestTitle(request))}">Archive</button>
      ${row}</div>`;
  }

  // An active planning run whose job record doesn't exist yet sits in the Jobs list so it shows as a job row
  // linking straight to its live run instead of an empty "Planning is in progress." message.
  function planningRunRow(run, {pill = (s) => `<span class="pill ${s.tone}">${esc(s.label)}</span>`} = {}) {
    const id = esc(run.id);
    const name = clean(run.title || "New job").replace(/^(?:Build|Plan)\s*·\s*/i, "") || "New job";
    const s = {label: "Planning", tone: "working", icon: "thinking", note: clean(run.progress?.label || "") || "Planning is in progress."};
    return `<div class="home-job-main" data-planning-run="${id}">
      <a class="job-table-row" href="#/runs/${encodeURIComponent(run.id)}">
        <span class="col-job"><span class="col-job-main"><span class="job-title">${esc(name)}</span>
          <span class="job-mobile-info">${pill(s)}</span><span class="job-meta">${esc(s.note)}</span></span></span>
        <span class="col-type"></span><span class="col-status">${pill(s)}</span></a></div>`;
  }

  // The request in full and each different reason an attempt gave, for its dialog.
  // What went wrong, one of each. A run that was cut off recorded no error: its last output says nothing about why it ended.
  const planningErrors = (request) => [...new Set((request.attempts || [])
    .filter(a => !(a.outcome || (a.id === request.id ? request.outcome : null))?.cut_off).map(a => clean(a.error)).filter(Boolean))];

  function planningDetails(request) {
    const errors = planningErrors(request);
    return `<p>${esc(planningState(request).note)}</p><p class="muted">${esc(clean(request.description || request.summary))}</p>${
      errors.length ? `<ul class="part-list muted">${errors.map(e => `<li>${esc(e)}</li>`).join("")}</ul>` : ""}`;
  }

  // What happens when the AI that ran out is back (comeback.plan): when, which tool, and which job goes first. Nothing to do about it.
  function comebackRow(plan, now = Date.now()) {
    if (!plan?.jobs?.length) return "";
    const at = (tool) => {
      const back = new Date(tool.until * 1000), today = back.toDateString() === new Date(now).toDateString();
      return `${tool.estimated ? "around" : "at"} ${back.toLocaleString([], {...(today ? {} : {weekday: "short"}), hour: "numeric", minute: "2-digit"})}`;
    };
    const job = (j) => `${esc(clean(j.title))}${j.next ? ` (${esc(j.next)})` : ""}`;
    const [first, second, ...more] = plan.jobs, [tool, ...later] = plan.tools || [];
    const tools = !tool ? "" : later.length ? `${esc(tool.name)} is back first, then ${later.slice(0, 2).map(t => `${esc(t.name)} ${at(t)}`).join(" and ")}.` : `Waiting for ${esc(tool.name)}.`;
    const jobs = second ? `Starts with ${job(first)}, then ${job(second)}${more.length ? ` and ${more.length} more` : ""}.` : `Carries on with ${job(first)}.`;
    return `<div class="home-comeback" id="home-comeback"><div class="main-col"><strong>Work resumes ${plan.until * 1000 > now ? at(plan) : "shortly"}</strong>
      <div class="home-aggregate-note muted">${[tools, jobs].filter(Boolean).join(" ")}</div></div></div>`;
  }

  // Only shared actions belong above the rows. The job itself supplies everything else.
  function render(home, {canAct = true, comeback = null} = {}) {
    const rows = [], waiting = comebackRow(comeback);
    for (const group of home.shared) {
      const count = new Set(group.map(x => x.job.id)).size;
      const {job, dep} = group.find(x => x.dep.status === "missing") || group[0];
      const remote = Boolean(job.remote_machine);
      const options = remote && !job.remote_machine.online ? 2 : 1;  // the requirement, and getting the computer back
      rows.push(`<div class="home-aggregate-row"><div class="main-col"><strong>${esc(requirementHeading(dep))}</strong>
        <div class="home-aggregate-note muted">${count} jobs waiting · ${esc(dep.scope_id)}</div></div>
        ${remote ? link(job, options > 1 ? "View options" : "View requirement", dep) : dependencyAction(job, dep, canAct)}</div>`);
    }
    if (home.approvals.length > 1) {
      const machines = [...new Map(home.approvals.filter(j => j.remote_machine).map(j => [j.remote_machine.id, j.remote_machine])).values()];
      const offlineNote = machines.map(availability).filter(Boolean).join(" · ");
      const note = offlineNote
        ? `Review plans before building begins. · ${offlineNote} · Approved jobs will start when a suitable computer is available.`
        : "Review plans before building begins.";
      const label = home.approvals.some(inspectable) ? "Review plans" : "Review jobs";
      rows.push(`<div class="home-aggregate-row"><div class="main-col"><strong>${home.approvals.length} plans awaiting approval</strong>
        <div class="home-aggregate-note muted">${esc(note)}</div></div><button class="btn small" id="review-plans">${label}</button></div>`);
    }
    if (!rows.length) return waiting;
    return `${waiting}<div class="home-project-status" id="home-project-status">${rows[0]}
      ${rows.length > 2 ? `<details class="fold home-shared-more"><summary>More actions (${rows.length - 1})</summary>${rows.slice(1).join("")}</details>` : rows[1] || ""}
      </div>`;
  }

  const MAX_REQ_NOTE = 80;
  function shortRequirementName(raw) {
    let text = clean(raw)
      .replace(/\s*\((?:verified|confirmed|checked|inspected|observed)\s+(?:by|via|from|in)\b[^)]*\)/gi, "")
      .replace(/(?:(?<=[.!?])\s+|;\s+)(?:Blocks|Affects|Prevents|Applies to)\b[^.!?]*\b(?:R|FR|NFR|AC|TC|REQ)-\d+[^.!?]*[.!?]?\s*$/gi, "")
      .replace(/\s+/g, " ")
      .trim();
    const cut = text.search(/;\s|\.\s/);
    if (cut > 0) text = text.slice(0, cut).trim();
    return text.replace(/[.!?]+$/, "").trim();
  }
  function summarizeRequirements(deps) {
    const seen = new Set();
    const unique = [];
    for (const d of deps) {
      const name = shortRequirementName(d.name);
      const key = name.toLowerCase();
      if (name && !seen.has(key)) { seen.add(key); unique.push(name); }
    }
    const joined = unique.join(", ");
    if (joined.length <= MAX_REQ_NOTE) return joined;
    return joined.slice(0, MAX_REQ_NOTE - 1).replace(/\s+\S*$/, "").replace(/[,;:\s]+$/, "") + "…";
  }

  // What a job's own row adds: its one button when it needs the person (never none: at least the way to its options), and what it needs.
  function row(home, job, {canAct = true} = {}) {
    const deps = home.depsByJob.get(job.id) || [];
    const shared = new Set(home.shared.flatMap(group => group.filter(x => x.job.id === job.id).map(x => x.dep)));
    const remaining = deps.filter(d => !shared.has(d));
    const local = canAct && !job.remote_machine && !job.moved_to;
    if (remaining.length === 1) {
      const dep = remaining[0];
      return {label: requirementHeading(dep), action: dependencyAction(job, dep, canAct)};
    }
    if (remaining.length) {
      const label = "Needs setup";
      const note = summarizeRequirements(remaining);
      return {label, note, action: local ? button("Set up", "open-requirements-modal", {job: job.id}) : link(job, "Requirements")};
    }
    if (!home.depsByJob.has(job.id)) return {};
    if (!deps.length && atCheckpoint(job)) {
      return {note: [checkpointWhy(job), local ? "Revise the plan or go ahead?" : ""].filter(Boolean).join(" "), action: jobAction(job, canAct)};
    }
    if (!deps.length && planFixes(job)) return {note: planFixes(job), action: jobAction(job, canAct)};
    return {action: deps.length ? link(job, "View requirement", deps[0]) : jobAction(job, canAct)};
  }

  root.HomeStatus = { NEEDS_ANSWER, reword, decidedKind, derive, category, render, comebackRow, row, planningState, planningRow, planningRunRow, planningDetails, planningErrors, requestTitle, requestPlatform, title, buildOrder, clean };
})(typeof globalThis !== "undefined" ? globalThis : this);

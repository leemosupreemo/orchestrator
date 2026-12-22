(function (root) {
  "use strict";
  const esc = (s) => root.Html.escape(String(s ?? ""));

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
    const history = [...(pending?.history || [])].sort((a, b) => (b.at || 0) - (a.at || 0));
    const work = [...jobs, ...archived].filter(j => !j.corrupt);
    const recovery = (pending?.requests || []).map(request => {
      const ids = request.candidate_job_ids || [];
      const candidates = work.filter(j => ids.includes(j.id));
      const unavailable = ids.filter(id => !work.some(j => j.id === id));
      return {...request, attempts: request.attempts?.length ? request.attempts : [request], candidates, unavailable,
        needsReview: Boolean(ids.length || request.coverage_unknown)};
    });
    const shown = jobs.filter(visible);
    const running = jobs.filter(filters.working[1]);
    const attention = shown.filter(j => filters.needs_you[1](j) ||
      (filters.working[1](j) && !j.active_run && /^Paused/.test(j.state.label || "")));
    const approvals = attention.filter(j => category(j) === "approval" && !requirements(j).length);
    const offline = new Map();
    for (const job of shown) {
      const m = job.remote_machine;
      if (!m || m.online || job.state.group === "done") continue;
      if (!offline.has(m.id)) offline.set(m.id, []);
      offline.get(m.id).push(job);
    }
    const hasWork = Boolean(jobs.length || archived.length || planning || recovery.length);
    const depsByJob = new Map(attention.map(j => [j.id, requirements(j)]));
    const shared = sharedRequirements(attention, depsByJob);
    return { jobs, product, planning, history, recovery, attention, approvals, running, offline, shared, depsByJob, hasWork,
      collapsed: hasWork || Boolean(product?.sections?.length && product.sections.every(s => s.filled)) };
  }

  function title(job) {
    const full = job.short_title || job.title || job.id;
    const prefix = job.feature_name ? "[" + job.feature_name + "] " : "";
    return prefix && full.startsWith(prefix) ? full.slice(prefix.length) : full;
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
    const deps = (job.dependencies || []).filter(d => d.name);
    const open = deps.filter(d => d.status !== "ready" && d.impact !== "optional");
    const matches = (d, p) => [d.id, d.resource_id, d.finding_id].includes(p.id) ||
      d.name === p.name || (p.id === "blocker" && d.blocker_kind && d.blocker_kind === st.blocker_kind);
    return [...open, ...(st.prerequisites || []).filter(p => p.name && !deps.some(d => matches(d, p)))];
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
    if (dep.action === "install_tool") return link(job, "Review setup", dep);
    if (["check_license", "clear_lock", "check_again"].includes(dep.action)) {
      const label = {check_license: "Check license", clear_lock: "Clear lock", check_again: "Check again"}[dep.action];
      return button(label, "resolve-dependency", {
        id: dep.id, kind: dep.kind, key: dep.key, scope: dep.scope, scope_id: dep.scope_id || "", action: dep.action,
      });
    }
    return button("Review requirements", "open-requirements-modal", {job: job.id});
  }

  function jobAction(job, canAct) {
    const st = job.state || {};
    const next = st.next;
    if (job.remote_machine || job.moved_to || !canAct) return category(job) === "approval" ? link(job, "Review") : "";
    // The job page has the model availability, guidance and review panels. Navigation
    // never promises that a fix, installation or merge has already started.
    if (st.primary_cta === "connect_ai" || ["connect_ai", "ai_connect"].includes(next?.action)) {
      return link(job, "Review AI options");
    }
    if (st.primary_cta === "machine_restricted" || !next) return "";
    if (next.action === "confirm_prerequisite" && next.params?.id) {
      return button(next.label || "Confirm prerequisite", "confirm-dep-prereq", {job: job.id, id: next.params.id});
    }
    if (["answer", "revise", "resume", "retry_verification"].includes(next.action)) {
      const label = next.action === "answer" ? "Answer" : next.label || {revise: "Revise plan", resume: "Resume", retry_verification: "Retry verification"}[next.action];
      return button(label, next.action, {...next.params, job: job.id});
    }
    const labels = {approve: "Review", schedule: "Review", merge: "Review merge",
      complete: "Review changes", debug: "Review failure", fix: "Review failure"};
    const label = st.label === "Design ready" && next.action === "approve" ? "Review design" : labels[next.action];
    return label ? link(job, label) : "";
  }

  function requirementHeading(dep) {
    if (dep.status === "resolving") return `${dep.name} is being resolved`;
    if (dep.status === "unverified") return `${dep.name} needs verification`;
    return `${dep.name} required`;
  }

  // Keep the reported reason intact, with at most one short, readable sentence in the row.
  function reasonHtml(info, {showSummary = true} = {}) {
    const reason = String(info.reason || "").trim();
    const firstLine = reason.split(/\r?\n/)[0].trim();
    const sentence = firstLine.match(/^.*?[.!?](?=\s|$)/)?.[0] || firstLine;
    const technical = /Traceback|\b\w*(?:Error|Exception):|^\s*[\[{]|\x1b|\b(?:error|fatal):/i.test(firstLine);
    const description = showSummary && !technical && sentence.length <= 140 ? sentence : "";
    const steps = Array.isArray(info.steps) ? info.steps : [];
    const detail = String(info.technical_details || "").trim();
    const fullReason = description ? reason.slice(description.length).trim() : reason;
    const supporting = [
      fullReason ? `<p class="chat-text">${esc(fullReason)}</p>` : "",
      detail && detail !== reason ? `<pre class="hero-error-pre">${esc(detail)}</pre>` : "",
      steps.length ? `<ol>${steps.map(step => `<li>${esc(step)}</li>`).join("")}</ol>` : "",
    ].filter(Boolean).join("");
    return `${description ? `<p class="status-text">${esc(description)}</p>` : ""}${
      supporting ? `<details class="fold"><summary>Details</summary>${supporting}</details>` : ""}`;
  }

  function sharedRequirements(attention, depsByJob) {
    const groups = new Map();
    for (const job of attention) {
      if (job.moved_to && !job.remote_machine) continue;
      for (const dep of depsByJob.get(job.id) || []) {
        if (!dep.id || !dep.scope_id || !["computer", "project"].includes(dep.scope) ||
            !["check_license", "clear_lock", "check_again", "install_tool"].includes(dep.action)) continue;
        const key = JSON.stringify([job.remote_machine?.id || "local", dep.id, dep.scope, dep.scope_id]);
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push({job, dep});
      }
    }
    return [...groups.values()].filter(group => new Set(group.map(x => x.job.id)).size > 1)
      .sort((a, b) => b.length - a.length);
  }

  const fleet = (label) => `<a class="btn small" href="#/config/fleet">${esc(label)}</a>`;
  const availability = (m) => m.online ? "" : m.known_presence === false ? `${m.name} · Availability unknown` : `${m.name} is offline`;
  // A remote plan can be inspected when its synced record carries one; a local plan always can.
  const inspectable = (job) => !job.moved_to && (!job.remote_machine ||
    Boolean((job.plan && (job.plan.tasks?.length || job.plan.overview || job.plan.summary)) || job.tasks?.length || job.summary));

  // One saved planning request, shown by what is known about it: nothing relates to it (retry or wait), existing jobs
  // may cover it (review them first), or a retry is already running. Technical text lives only in Details.
  function recoveryRow(request, canAct) {
    const review = request.needsReview;
    const outcome = request.outcome || {};
    const autoResume = Boolean(outcome.auto_resume) && !review && !request.active;
    const [heading, note] = request.active ? ["Planning is running again", "Your request is saved. This updates when planning finishes."]
      : review ? [request.candidates.length || request.unavailable.length ? "Existing jobs may cover this request" : (outcome.headline || "Planning couldn't finish"),
        request.candidates.length || request.unavailable.length ? "Review related work before trying again." : "Some shared jobs couldn't be checked. Review before trying again."]
      : [outcome.headline || "Planning couldn't finish", outcome.explanation || "Your request is saved."];
    const lines = request.attempts.map(a => `<li>${esc([clean(a.summary), a.type, a.yolo && "YOLO", a.start && "starts by itself", clean(a.error)].filter(Boolean).join(" · "))}</li>`).join("");
    const id = esc(request.id);
    const retryInDetails = autoResume && canAct ? `<button type="button" class="btn small" data-unfinished-plan="${id}" data-op="restart">Retry planning</button>` : "";
    const keep = canAct && !request.active ? `<button type="button" class="btn small" data-unfinished-plan="${id}" data-op="dismiss">Keep in history</button>` : "";
    const act = !canAct || request.active || autoResume ? "" : review
      ? `<button type="button" class="btn small" data-unfinished-plan="${id}" data-op="review">${request.candidates.length ? "Review jobs" : "Review request"}</button>`
      : `<button type="button" class="btn small" data-unfinished-plan="${id}" data-op="restart">Retry planning</button>`;
    return `<div class="home-aggregate-row" data-planning-request="${id}"><div class="main-col"><strong>${esc(heading)}</strong>
      <div class="home-aggregate-note muted">${esc(note)}</div>
      <details class="fold"><summary>Details</summary><p>${esc(clean(request.description || request.summary))}</p><ul>${lines}</ul>${retryInDetails}${keep}</details></div>${act}</div>`;
  }

  // Resolved attempts: collapsed, no counts of failures.
  function historyHtml(home) {
    if (!home.history.length) return "";
    const items = home.history.map(h => `<li><strong>${esc(clean(h.summary))}</strong>${h.error ? `<details class="fold"><summary>Details</summary><p>${esc(clean(h.error))}</p></details>` : ""}</li>`).join("");
    return `<details class="card fold mb-16" id="planning-history"><summary class="card-h">Planning history</summary><ul class="part-list muted">${items}</ul></details>`;
  }

  // Only shared actions belong above the rows. The job itself supplies everything else.
  function render(home, ago = () => "", {canAct = true, showPlanning = true} = {}) {
    const rows = [];
    for (const group of home.shared) {
      const count = new Set(group.map(x => x.job.id)).size;
      const {job, dep} = group.find(x => x.dep.status === "missing") || group[0];
      const remote = Boolean(job.remote_machine);
      const options = remote && !job.remote_machine.online ? 2 : 1;  // the requirement, and getting the computer back
      rows.push(`<div class="home-aggregate-row"><div class="main-col"><strong>${esc(requirementHeading(dep))}</strong>
        <div class="home-aggregate-note muted">${count} jobs waiting · ${esc(dep.scope_id)}</div></div>
        ${remote ? link(job, options > 1 ? "View options" : "View requirement", dep) : dependencyAction(job, dep, canAct)}</div>`);
    }
    const representedMachines = new Set();
    if (home.approvals.length > 1) {
      const machines = [...new Map(home.approvals.filter(j => j.remote_machine).map(j => [j.remote_machine.id, j.remote_machine])).values()];
      machines.forEach(m => representedMachines.add(m.id));
      const offlineNote = machines.map(availability).filter(Boolean).join(" · ");
      const note = offlineNote
        ? `Review plans before building begins. · ${offlineNote} · Approved jobs will start when a suitable computer is available.`
        : "Review plans before building begins.";
      const label = home.approvals.some(inspectable) ? "Review plans" : "Review jobs";
      rows.push(`<div class="home-aggregate-row"><div class="main-col"><strong>${home.approvals.length} plans awaiting approval</strong>
        <div class="home-aggregate-note muted">${esc(note)}</div></div><button class="btn small" id="review-plans">${label}</button></div>`);
    }
    for (const [id, group] of home.offline) {
      if (representedMachines.has(id) || group.length < 2) continue;
      const m = group[0].remote_machine;
      const last = Math.max(...group.map(j => Number(j.synced_at) || 0));
      rows.push(`<div class="home-aggregate-row"><div class="main-col"><strong>${esc(availability(m))}</strong>
        <div class="home-aggregate-note muted">${group.length} job${group.length === 1 ? "" : "s"}${last ? " · Last synced " + esc(ago(last)) : ""}</div></div>
        ${fleet("Check computer")}</div>`);
    }
    if (showPlanning) for (const request of home.recovery) rows.push(recoveryRow(request, canAct));
    if (!rows.length) return "";
    return `<div class="home-project-status" id="home-project-status">${rows[0]}
      ${rows.length > 1 ? `<details class="fold home-shared-more"><summary>More actions (${rows.length - 1})</summary>${rows.slice(1).join("")}</details>` : ""}
      </div>`;
  }

  function row(home, job, {canAct = true} = {}) {
    const deps = home.depsByJob.get(job.id) || [];
    const shared = new Set(home.shared.flatMap(group => group.filter(x => x.job.id === job.id).map(x => x.dep)));
    const remaining = deps.filter(d => !shared.has(d));
    const local = canAct && !job.remote_machine && !job.moved_to;
    if (remaining.length === 1) {
      const dep = remaining[0];
      const info = deps.length === 1 ? {...dep, reason: dep.reason || job.state.blocker_reason || job.state.reason,
        steps: dep.steps?.length ? dep.steps : job.state.blocker_steps || job.state.steps} : dep;
      const details = reasonHtml(info, {showSummary: false});
      return {label: requirementHeading(dep), action: dependencyAction(job, dep, canAct),
        details: details ? `<div class="home-job-single-detail">${details}</div>` : ""};
    }
    if (remaining.length) {
      const label = "Needs setup";
      const note = remaining.map(d => d.name).join(", ");
      const panel = remaining.map(d => `<div class="item"><div class="main-col"><strong>${esc(d.name)}</strong>
        ${reasonHtml(d, {showSummary: false})}</div>${dependencyAction(job, d, canAct)}</div>`).join("");
      const id = `home-requirements-${encodeURIComponent(job.id)}`;
      return {label, note, action: `<button class="btn small" type="button" data-home-requirements-toggle aria-controls="${esc(id)}" aria-expanded="false">${local ? "Set up" : "Requirements"}</button>`,
        details: `<div class="home-job-details" id="${esc(id)}" hidden>${panel}${job.state.saved ? '<p class="muted">Your progress is saved.</p>' : ""}</div>`};
    }
    if (deps.length || !home.depsByJob.has(job.id)) return {};
    const grouped = home.approvals.length > 1 && home.approvals.some(j => j.id === job.id);
    return {action: grouped ? "" : jobAction(job, canAct)};
  }

  root.HomeStatus = { derive, category, render, row, title, clean, historyHtml };
})(typeof globalThis !== "undefined" ? globalThis : this);

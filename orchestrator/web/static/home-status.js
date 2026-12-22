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

  function derive(jobs, archived, runs, pending, product, filters) {
    const planning = pending?.planning || runs.some(r => ["new_job", "plan_epic"].includes(r.action));
    const history = [...(pending?.history || [])];
    const attempts = [...(pending?.requests || [])].sort((a, b) => b.at - a.at);
    const completed = new Set([...jobs, ...archived].map(j => j.planning_run_id).filter(Boolean));
    const resolved = new Set([...history, ...attempts].filter(r => completed.has(r.id)).map(r => r.request_id || r.id));
    for (const job of [...jobs, ...archived]) {
      if (job.planning_request_id) resolved.add(job.planning_request_id);
    }
    for (const id of pending?.active_request_ids || []) resolved.add(id);
    const work = [...jobs, ...archived].filter(j => !j.corrupt);
    const recovery = [], byRequest = new Map();
    for (const attempt of attempts) {
      const key = attempt.request_id || attempt.id;
      if (resolved.has(key) || attempt.represented) { history.push(attempt); continue; }
      const match = new Set(attempt.candidate_job_ids || []);
      const candidates = work.filter(j => match.has(j.id) ||
        (attempt.feature ? j.feature === attempt.feature || (j.remote_machine && !j.feature) : true));
      // Equivalent saved launch parameters group attempts for review. Only lineage
      // establishes that a request actually produced work.
      const unavailable = [...match].filter(id => !work.some(j => j.id === id));
      const prior = byRequest.get(key) || (attempt.fingerprint && byRequest.get(attempt.fingerprint));
      if (prior) {
        prior.attempts.push(attempt);
        prior.candidates = [...new Map([...prior.candidates, ...candidates].map(j => [j.id, j])).values()];
        prior.unavailable = [...new Set([...prior.unavailable, ...unavailable])];
        prior.needsReview = Boolean(prior.candidates.length || prior.unavailable.length);
        byRequest.set(key, prior);
        if (attempt.fingerprint) byRequest.set(attempt.fingerprint, prior);
        continue;
      }
      const entry = {...attempt, candidates, unavailable, attempts: [attempt], needsReview: Boolean(candidates.length || unavailable.length)};
      recovery.push(entry);
      byRequest.set(key, entry);
      if (attempt.fingerprint) byRequest.set(attempt.fingerprint, entry);
    }
    const running = jobs.filter(filters.working[1]);
    const attention = jobs.filter(j => filters.needs_you[1](j) ||
      (running.includes(j) && !j.active_run && /^Paused/.test(j.state.label || "")));
    const approvals = attention.filter(j => category(j) === "approval" && !requirements(j).length);
    const offline = new Map();
    for (const job of jobs) {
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

  // Only shared actions belong above the rows. The job itself supplies everything else.
  function render(home, ago = () => "", {canAct = true} = {}) {
    const rows = [];
    for (const group of home.shared) {
      const count = new Set(group.map(x => x.job.id)).size;
      const {job, dep} = group.find(x => x.dep.status === "missing") || group[0];
      rows.push(`<div class="home-aggregate-row"><div class="main-col"><strong>${esc(requirementHeading(dep))}</strong>
        <div class="home-aggregate-note muted">${count} jobs waiting · ${esc(dep.scope_id)}</div></div>
        ${job.remote_machine ? link(job, "View options", dep) : dependencyAction(job, dep, canAct)}</div>`);
    }
    const representedMachines = new Set();
    if (home.approvals.length > 1) {
      const remote = home.approvals.filter(j => j.remote_machine);
      const allOnOne = remote.length === home.approvals.length && remote.every(j => j.remote_machine.id === remote[0].remote_machine.id);
      const computer = allOnOne ? remote[0].remote_machine : null;
      if (computer) representedMachines.add(computer.id);
      const note = computer ? `${computer.name}${computer.online ? "" : computer.known_presence === false ? " · Availability unknown" : " is offline"}` : "";
      const canReview = canAct && home.approvals.some(j => !j.remote_machine && !j.moved_to);
      rows.push(`<div class="home-aggregate-row"><div class="main-col"><strong>${home.approvals.length} plans awaiting approval</strong>
        ${note ? `<div class="home-aggregate-note muted">${esc(note)}</div>` : ""}</div>
        <button class="btn small" id="review-plans">${canReview ? "Review plans" : "View options"}</button></div>`);
    }
    for (const [id, group] of home.offline) {
      if (representedMachines.has(id) || group.length < 2) continue;
      const m = group[0].remote_machine;
      const last = Math.max(...group.map(j => Number(j.synced_at) || 0));
      const label = m.known_presence === false ? `${m.name} · Availability unknown` : `${m.name} is offline`;
      rows.push(`<div class="home-aggregate-row"><div class="main-col"><strong>${esc(label)}</strong>
        <div class="home-aggregate-note muted">${group.length} job${group.length === 1 ? "" : "s"}${last ? " · Last synced " + esc(ago(last)) : ""}</div></div>
        <a class="btn small" href="#/config/fleet">View options</a></div>`);
    }
    if (!rows.length) return "";
    return `<div class="home-project-status" id="home-project-status">${rows[0]}
      ${rows.length > 1 ? `<details class="fold home-shared-more"><summary>Other shared actions (${rows.length - 1})</summary>${rows.slice(1).join("")}</details>` : ""}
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
      const label = `${remaining.length} requirements needed`;
      const panel = remaining.map(d => `<div class="item"><div class="main-col"><strong>${esc(d.name)}</strong>
        ${reasonHtml(d, {showSummary: false})}</div>${dependencyAction(job, d, canAct)}</div>`).join("");
      const id = `home-requirements-${encodeURIComponent(job.id)}`;
      return {label, action: `<button class="btn small" type="button" data-home-requirements-toggle aria-controls="${esc(id)}" aria-expanded="false">${local ? "Resolve" : "Requirements"}</button>`,
        details: `<div class="home-job-details" id="${esc(id)}" hidden>${panel}${job.state.saved ? '<p class="muted">Your progress is saved.</p>' : ""}</div>`};
    }
    if (deps.length || !home.depsByJob.has(job.id)) return {};
    const grouped = home.approvals.length > 1 && home.approvals.some(j => j.id === job.id);
    return {action: grouped ? "" : jobAction(job, canAct)};
  }

  root.HomeStatus = { derive, category, render, row, title };
})(typeof globalThis !== "undefined" ? globalThis : this);

(function (root) {
  "use strict";
  const esc = (s) => root.Html.escape(String(s ?? ""));

  function category(job) {
    const st = job.state || {};
    if (st.blocker_kind || job.status === "blocked") return "blocked";
    if (st.tone === "failed" || job.status === "failed" || st.next?.action === "debug") return "failed";
    if (job.status !== "designing" && !job.question && !job.approved &&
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
    const recovery = [];
    for (const attempt of attempts) {
      const key = attempt.request_id || attempt.id;
      if (resolved.has(key)) history.push(attempt);
      else recovery.push(attempt);
      resolved.add(key);
    }
    const running = jobs.filter(filters.working[1]);
    const attention = jobs.filter(j => filters.needs_you[1](j) ||
      (running.includes(j) && !j.active_run && /^Paused/.test(j.state.label || "")));
    const approvals = attention.filter(j => category(j) === "approval" && !requirements(j).length && !j.remote_machine && !j.moved_to);
    const offline = new Map();
    for (const job of jobs) {
      const m = job.remote_machine;
      if (!m || m.online || m.known_presence === false || job.state.group === "done") continue;
      if (!offline.has(m.id)) offline.set(m.id, []);
      offline.get(m.id).push(job);
    }
    const hasWork = Boolean(jobs.length || archived.length || planning || recovery.length);
    return { jobs, product, planning, history, recovery, attention, approvals, running, offline, hasWork,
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
    if (job.remote_machine || job.moved_to || !canAct) return link(job, "View job");
    // The job page has the model availability, guidance and review panels. Navigation
    // never promises that a fix, installation or merge has already started.
    if (st.primary_cta === "connect_ai" || ["connect_ai", "ai_connect"].includes(next?.action)) {
      return link(job, "Review AI options");
    }
    if (st.primary_cta === "machine_restricted" || !next) return link(job, "View job");
    if (next.action === "confirm_prerequisite" && next.params?.id) {
      return button(next.label || "Confirm prerequisite", "confirm-dep-prereq", {job: job.id, id: next.params.id});
    }
    if (["answer", "revise", "resume", "retry_verification"].includes(next.action)) {
      const label = next.action === "answer" ? "Answer" : next.label || {revise: "Revise plan", resume: "Resume", retry_verification: "Retry verification"}[next.action];
      return button(label, next.action, {...next.params, job: job.id});
    }
    const labels = {approve: "Review plan", schedule: "Review plan", merge: "Review merge",
      complete: "Review changes", debug: "Review failure", fix: "Review failure"};
    const label = st.label === "Design ready" && next.action === "approve" ? "Review design" : labels[next.action];
    return link(job, label || "View job");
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

  // Shared blockers are added separately at priority 0. The remaining rows
  // follow the impact of the current backend state, then the number of jobs.
  function priority(job, deps) {
    const st = job.state || {};
    if (st.paused_by_user || /^Paused(?: by you)?$/.test(st.label || "")) return 4;
    if (deps.length || st.primary_cta === "machine_restricted" || job.question ||
        ["answer", "confirm_prerequisite"].includes(st.next?.action) || /decision needed|question for you/i.test(st.label || "")) return 1;
    if (st.tone === "failed" || category(job) === "failed" || st.primary_cta === "connect_ai") return 2;
    if (category(job) === "blocked") return 1;
    if (["revise", "resume", "retry_verification"].includes(st.next?.action)) return 2;
    return 3;
  }

  function render(home, ago = () => "", {canAct = true} = {}) {
    const lastReported = job => job.remote_machine
      ? `<p class="muted">Last reported state · ${esc(job.remote_machine.name)}${job.synced_at ? " · Synced " + esc(ago(job.synced_at)) : ""}</p>` : "";
    const rows = [];
    const addRow = (priority, count, html) => rows.push({priority, count, html});
    const groups = new Map();
    const handled = new Set();
    const depsByJob = new Map(home.attention.map(j => [j, requirements(j)]));
    for (const [job, deps] of depsByJob) {
      if (job.remote_machine || job.moved_to) continue;
      for (const dep of deps) {
        // Only globally resolved computer/project dependencies can share a single action.
        if (!dep.id || !dep.scope_id || !["computer", "project"].includes(dep.scope) ||
            !["check_license", "clear_lock", "check_again", "install_tool"].includes(dep.action)) continue;
        const key = JSON.stringify([dep.id, dep.scope, dep.scope_id]);
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push({job, dep});
      }
    }
    for (const group of groups.values()) {
      const count = new Set(group.map(x => x.job.id)).size;
      if (count < 2) continue;
      const {job, dep} = group.find(x => x.dep.status === "missing" && x.dep.action === "install_tool")
        || group.find(x => x.dep.status === "missing") || group[0];
      group.forEach(x => handled.add(x.dep));
      addRow(0, count, `<div class="item"><div class="main-col"><strong>${esc(requirementHeading(dep))}</strong>
        <div class="muted">${count} jobs waiting · ${esc(dep.scope_id)}</div>
        ${reasonHtml(dep, {showSummary: false})}
        ${group.every(x => x.job.state.saved) ? '<p class="muted">Your progress is saved.</p>' : ""}</div>${dependencyAction(job, dep, canAct)}</div>`);
    }
    const approvals = home.approvals;
    if (approvals.length > 1 && canAct) {
      addRow(3, approvals.length, `<div class="item"><div class="main-col"><strong>${approvals.length} plans awaiting approval</strong></div>
        <button class="btn small" id="review-plans">Review plans</button></div>`);
    }
    const failures = new Map();
    for (const [job, deps] of depsByJob) {
      if (deps.length || priority(job, deps) !== 2 || category(job) !== "failed" || !job.state.label) continue;
      const key = job.state.blocker_headline || job.state.label;
      if (!failures.has(key)) failures.set(key, []);
      failures.get(key).push(job);
    }
    const groupedFailures = new Set();
    for (const [label, jobs] of failures) {
      if (jobs.length < 2) continue;
      jobs.forEach(j => groupedFailures.add(j));
      addRow(2, jobs.length, `<details class="fold card-b"><summary>${esc(label)} · ${jobs.length} jobs</summary>
        ${jobs.map(j => `<div class="item"><div class="main-col"><strong>${esc(title(j))}</strong>
          ${lastReported(j)}${reasonHtml(j.state)}
          ${j.state.saved ? '<p class="muted">Your progress is saved.</p>' : ""}</div>${jobAction(j, canAct)}</div>`).join("")}</details>`);
    }
    for (const [job, deps] of depsByJob) {
      if (groupedFailures.has(job)) continue;
      if (approvals.length > 1 && canAct && approvals.includes(job)) continue;
      const st = job.state || {};
      const remaining = deps.filter(d => !handled.has(d));
      if (deps.length && !remaining.length) continue;
      const single = remaining.length === 1 ? remaining[0] : null;
      const singleInfo = single && deps.length === 1
        ? {...single, reason: single.reason || st.blocker_reason || st.reason,
          steps: single.steps?.length ? single.steps : st.blocker_steps || st.steps,
          technical_details: st.technical_details}
        : single;
      const heading = remaining.length > 1 ? `${remaining.length} requirements needed`
        : single ? requirementHeading(single) : st.blocker_headline || st.label || "Job needs attention";
      const details = remaining.length > 1 ? remaining.map(d => `<div class="item"><div class="main-col"><strong>${esc(d.name)}</strong>
        ${d.status === "resolving" ? '<div class="muted">Being resolved</div>' : d.status === "unverified" ? '<div class="muted">Needs verification</div>' : ""}
        ${reasonHtml(d, {showSummary: false})}</div>${dependencyAction(job, d, canAct)}</div>`).join("") : "";
      addRow(priority(job, deps), 1, `<div class="card-b"><div class="row wrap align-center justify-between"><div>
        <strong>${esc(heading)}</strong><div class="muted">${esc(title(job))}</div></div>
        ${single ? dependencyAction(job, single, canAct) : remaining.length ? "" : jobAction(job, canAct)}</div>
        ${lastReported(job)}${details || (single ? reasonHtml(singleInfo, {showSummary: false}) : reasonHtml(st))}
        ${st.saved ? '<p class="muted">Your progress is saved.</p>' : ""}</div>`);
    }
    rows.sort((a, b) => a.priority - b.priority || b.count - a.count);
    const summary = rows.length ? `<section class="card mb-16 home-project-status has-attention" id="home-project-status">
      ${rows.length > 1 ? `<div class="card-h"><h2>${home.attention.length} jobs need attention</h2></div>` : ""}
      ${rows.slice(0, 3).map(row => row.html).join("")}
      ${rows.length > 3 ? `<details class="fold card-b"><summary>View all</summary>${rows.slice(3).map(row => row.html).join("")}</details>` : ""}
      </section>` : "";
    const notices = [...home.offline.values()].map(group => {
      const last = Math.max(...group.map(j => Number(j.synced_at) || 0));
      return `<details class="notice warn fold mb-16"><summary>${esc(group[0].remote_machine.name)} is offline
        ${last ? " · Last synced " + esc(ago(last)) : ""}</summary>
        <p>Reconnect this computer or open a job to see its available handoff options.</p>
        ${group.map(j => link(j, title(j))).join("")}</details>`;
    });
    return summary + notices.join("");
  }

  root.HomeStatus = { derive, category, render, title };
})(typeof globalThis !== "undefined" ? globalThis : this);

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

  function link(job, label) {
    return `<a class="btn small" href="${esc(href(job))}">${esc(label)}</a>`;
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
    if (!canAct || job.remote_machine || job.moved_to) return link(job, "View requirement");
    if (dep.status === "resolving") return link(job, "View progress");
    if (dep.kind === "license" && /unity/i.test([dep.key, dep.id, dep.name].join(" ")) && dep.status !== "unverified") {
      return button("Set up license", "setup-license-modal", {job: job.id, dep});
    }
    if (dep.action === "locate_files" && dep.resource_id) {
      return button("Add reference", "locate-dep-folder", {job: job.id, resourceId: dep.resource_id});
    }
    if (dep.action === "confirm_prerequisite" && dep.finding_id) {
      return button(dep.action_label || "Confirm prerequisite", "confirm-dep-prereq", {job: job.id, id: dep.finding_id});
    }
    if (dep.action === "install_tool") return link(job, dep.action_label || "Set up tool");
    if (["check_license", "clear_lock", "check_again"].includes(dep.action)) {
      return button(dep.action_label || "Check again", "resolve-dependency", {
        id: dep.id, kind: dep.kind, key: dep.key, scope: dep.scope, scope_id: dep.scope_id || "", action: dep.action,
      });
    }
    return button("Resolve requirement", "open-requirements-modal", {job: job.id});
  }

  function jobAction(job, canAct) {
    const st = job.state || {};
    if (job.remote_machine || job.moved_to || !canAct || (!st.next && st.primary_cta !== "connect_ai")) return link(job, "View job");
    const labels = { approve: "Review plan", merge: "Review & merge", complete: "Review changes",
      debug: "Fix issues", answer: "Answer", schedule: "Review plan" };
    const label = st.primary_cta === "connect_ai" ? "Choose another model"
      : st.label === "Design ready" ? "Review design"
      : st.label === "Build failing" ? "Fix build" : labels[st.next?.action] || st.next?.label || "View job";
    // These existing actions open a dialog or resume through the normal run handler.
    if (["answer", "revise", "resume", "retry_verification"].includes(st.next?.action)) {
      return button(label, st.next.action, {...st.next.params, job: job.id});
    }
    // Job pages apply plan inspection and review safeguards.
    return link(job, label);
  }

  function render(home, ago = () => "", {canAct = true} = {}) {
    const rows = [];
    const groups = new Map();
    const handled = new Set();
    const depsByJob = new Map(home.attention.map(j => [j, requirements(j)]));
    for (const [job, deps] of depsByJob) {
      if (job.remote_machine || job.moved_to) continue;
      for (const dep of deps) {
        // Only globally resolved computer/project dependencies can share a single action.
        if (!dep.id || !dep.scope_id || !["computer", "project"].includes(dep.scope) ||
            !["check_license", "clear_lock", "check_again"].includes(dep.action)) continue;
        const key = JSON.stringify([dep.id, dep.scope, dep.scope_id]);
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push({job, dep});
      }
    }
    for (const group of groups.values()) {
      if (group.length < 2) continue;
      const {job, dep} = group.find(x => x.dep.status === "missing") || group[0];
      group.forEach(x => handled.add(x.dep));
      rows.push(`<div class="item"><div class="main-col"><strong>${esc(dep.name)} required</strong>
        <div class="muted">${group.length} jobs waiting · ${esc(dep.scope_id)}</div>
        ${group.every(x => x.job.state.saved) ? '<p class="muted">Your progress is saved.</p>' : ""}</div>${dependencyAction(job, dep, canAct)}</div>`);
    }
    const approvals = home.approvals;
    if (approvals.length > 1 && canAct) {
      rows.push(`<div class="item"><div class="main-col"><strong>${approvals.length} plans awaiting approval</strong></div>
        <button class="btn small" id="review-plans">Review plans</button></div>`);
    }
    const failures = new Map();
    for (const [job, deps] of depsByJob) {
      if (deps.length || category(job) !== "failed" || !job.state.label) continue;
      const key = job.state.label;
      if (!failures.has(key)) failures.set(key, []);
      failures.get(key).push(job);
    }
    const groupedFailures = new Set();
    for (const [label, jobs] of failures) {
      if (jobs.length < 2) continue;
      jobs.forEach(j => groupedFailures.add(j));
      rows.push(`<details class="fold card-b"><summary>${esc(label)} · ${jobs.length} jobs</summary>
        ${jobs.map(j => `<div class="item"><div class="main-col"><strong>${esc(title(j))}</strong>
          ${j.state.reason ? `<p>${esc(j.state.reason)}</p>` : ""}
          ${j.state.saved ? '<p class="muted">Your progress is saved.</p>' : ""}</div>${jobAction(j, canAct)}</div>`).join("")}</details>`);
    }
    for (const [job, deps] of depsByJob) {
      if (groupedFailures.has(job)) continue;
      if (approvals.length > 1 && canAct && approvals.includes(job)) continue;
      const st = job.state || {};
      const stale = job.remote_machine ? `<p class="muted">Last reported state · ${esc(job.remote_machine.name)}${job.synced_at ? " · Synced " + esc(ago(job.synced_at)) : ""}</p>` : "";
      const remaining = deps.filter(d => !handled.has(d));
      if (deps.length && !remaining.length) continue;
      const heading = remaining.length > 1 ? `${remaining.length} requirements needed`
        : remaining.length === 1 ? `${remaining[0].name} needed` : st.label || "Job needs attention";
      const details = remaining.map(d => `<div class="item"><div class="main-col"><strong>${esc(d.name)}</strong>
        ${d.status === "resolving" ? '<div class="muted">Being resolved</div>' : ""}
        ${d.steps?.length || d.reason ? `<details class="fold"><summary>Details</summary><p>${esc(d.reason || "")}</p>
          <ul>${(d.steps || []).map(step => `<li>${esc(step)}</li>`).join("")}</ul></details>` : ""}</div>
          ${dependencyAction(job, d, canAct)}</div>`).join("");
      rows.push(`<div class="card-b"><div class="row wrap align-center justify-between"><div>
        <strong>${esc(heading)}</strong><div class="muted">${esc(title(job))}</div></div>
        ${remaining.length ? "" : jobAction(job, canAct)}</div>
        ${stale}${details || (st.reason ? `<p>${esc(st.reason)}</p>` : "")}
        ${!remaining.length && st.steps?.length ? `<details class="fold"><summary>Resolution steps</summary><ol>${st.steps.map(step => `<li>${esc(step)}</li>`).join("")}</ol></details>` : ""}
        ${st.saved ? '<p class="muted">Your progress is saved.</p>' : ""}</div>`);
    }
    const summary = rows.length ? `<section class="card mb-16 home-project-status has-attention" id="home-project-status">
      ${rows.length > 1 ? `<div class="card-h"><h2>${home.attention.length} jobs need attention</h2></div>` : ""}
      ${rows.slice(0, 3).join("")}
      ${rows.length > 3 ? `<details class="fold card-b"><summary>View all</summary>${rows.slice(3).join("")}</details>` : ""}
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

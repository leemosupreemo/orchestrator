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
    const attention = jobs.filter(filters.needs_you[1]);
    const blockers = new Map();
    for (const job of attention) {
      if (job.remote_machine) continue;
      for (const dep of job.dependencies || []) {
        if (!dep.id || dep.status === "ready") continue;
        const key = JSON.stringify([dep.id, dep.scope, dep.scope_id]);
        if (!blockers.has(key)) blockers.set(key, { dep, jobs: new Set() });
        blockers.get(key).jobs.add(job.id);
      }
    }
    const shared = [...blockers.values()].filter(b => b.jobs.size > 1).sort((a, b) => b.jobs.size - a.jobs.size)[0];
    const approvals = attention.filter(j => category(j) === "approval");
    const running = jobs.filter(filters.working[1]);
    const paused = running.filter(j => j.state.paused_by_user || /^Paused/.test(j.state.label)).length;
    const offline = new Map();
    for (const job of jobs) {
      const m = job.remote_machine;
      if (!m || m.online || m.known_presence === false || job.state.group === "done") continue;
      if (!offline.has(m.id)) offline.set(m.id, []);
      offline.get(m.id).push(job);
    }
    const hasWork = Boolean(jobs.length || archived.length || planning || recovery.length);
    return { jobs, product, shared, paused, planning, history, recovery, attention, approvals, running, offline, hasWork,
      collapsed: hasWork || Boolean(product?.sections?.length && product.sections.every(s => s.filled)) };
  }

  function render(home, ago) {
    const n = home.approvals.length;
    const others = home.attention.length - n;
    const counts = [n && (n === 1 ? "1 plan awaiting approval" : n + " plans awaiting approval"),
      others && (others + " need" + (others === 1 ? "s" : "") + " attention"),
      home.planning && "Planning in progress", home.paused && (home.paused + " paused"),
      home.running.length > home.paused && (home.running.length - home.paused + " running")].filter(Boolean);
    const dep = home.shared?.dep;
    const canCheck = dep && ["check_license", "clear_lock", "check_again", "install_tool"].includes(dep.action);
    if (dep) counts.push([dep.name, dep.scope_id].filter(Boolean).join(" · "));
    const action = n ? '<button class="btn small" id="review-plans">Review plans</button>'
      : canCheck ? `<button class="btn small" data-action="resolve-dependency" data-params="${esc(JSON.stringify({
        id: dep.id, kind: dep.kind, key: dep.key, scope: dep.scope, scope_id: dep.scope_id || "", action: dep.action,
      }))}">${esc(dep.action_label || "Check again")}</button>`
      : others ? '<a class="btn small" data-status-link="state" href="#/?filter=needs_you&amp;jump=jobs">Needs you</a>'
      : home.running.length ? '<a class="btn small" data-status-link="state" href="#/?filter=working&amp;jump=jobs">View jobs</a>' : "";
    const summary = counts.length ? `<section class="card mb-16 home-project-status${home.attention.length ? " has-attention" : ""}" id="home-project-status"><div class="card-h">
      <div><h2>${esc(counts.join(" · "))}</h2>${n ? '<p class="muted">Review the proposed work before building.</p>' : ""}</div>${action}</div></section>` : "";
    const notices = [...home.offline.values()].map(group => {
      const last = Math.max(...group.map(j => Number(j.synced_at) || 0));
      return `<details class="notice warn fold mb-16"><summary>${esc(group[0].remote_machine.name)} is offline
        ${last ? " · Last synced " + esc(ago(last)) : ""}</summary>
        <p>Reconnect this computer to update ${esc(group.map(j => j.title).join(", "))}.</p></details>`;
    });
    return summary + notices.join("");
  }

  root.HomeStatus = { derive, category, render };
})(typeof globalThis !== "undefined" ? globalThis : this);

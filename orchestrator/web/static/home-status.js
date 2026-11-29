(function (root) {
  "use strict";
  // Home's Project status card: the last commit, the last job run and, when it isn't that one, the last job run that
  // succeeded. One short line each.
  const esc = (s) => root.Html.escape(String(s ?? ""));

  // Jobs that have run: planned, designed, queued or epic-only ones haven't yet.
  const NOT_RUN = new Set(["planned", "designing", "backlog", "scheduled", "unknown", ""]);
  // A run that succeeded: built and ready to review or merge, or finished.
  const SUCCEEDED = new Set(["review-needed", "completed"]);
  const NON_JOB_RUN_ACTIONS = new Set(["dev_preview", "ai_connect", "export_job", "console"]);

  const stamp = (j) => {
    // `worked` is when work happened; `updated` can be only when the file last changed (a restore or sync)
    const raw = j.worked || j.updated || j.completed_at || j.updated_at || j.created || j.created_at;
    return Number(raw) || Date.parse(raw) / 1000 || 0;
  };
  const runStamp = (r) => {
    const raw = r.ended || r.started;
    return Number(raw) || Date.parse(raw) / 1000 || 0;
  };

  function ago(seconds, now = Date.now() / 1000) {
    const s = Math.max(0, now - seconds);
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    if (s < 86400 * 30) return `${Math.floor(s / 86400)}d ago`;
    return new Date(seconds * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  }

  function when(iso) {
    const t = Date.parse(iso || "");
    if (!t) return "";
    return new Date(t).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  }

  // "abc123 Fix score (Ann, 4 hours ago)" → "Fix score · Nov 10, 3:42 PM", the hash and author in the tooltip.
  function commitLine(raw, at = "") {
    if (!raw) return "No commits yet";
    const m = String(raw).match(/^(\S+) (.*?)(?: \((.+), ([^,]+)\))?$/);
    if (!m) return esc(raw);
    const [, hash, subject, author, relative] = m;
    const tip = [hash, author].filter(Boolean).join(" by ");
    const date = when(at) || relative || "";
    return `<span title="${esc(tip)}">${esc(subject)}</span>${date ? ` <span class="muted">· ${esc(date)}</span>` : ""}`;
  }

  function jobLabel(j) {
    if (j.state?.label) return j.state.label;
    if (j.outcome) return j.outcome;
    if (j.status === "completed") return "Completed";
    if (j.status === "archived") return "Shelved";
    return j.status || "";
  }

  function didRun(j) {
    const st = String(j.status || "");
    if (j.archived) {
      if (st === "completed") return true;
      if (typeof j.has_run === "boolean") return j.has_run;
      return !NOT_RUN.has(st) && st !== "archived";
    }
    return !NOT_RUN.has(st) && st !== "archived";
  }

  function jobLine(j, now) {
    return `<a href="#/jobs/${encodeURIComponent(j.id)}">${esc(j.title || "Untitled job")}</a>`
      + ` <span class="muted">· ${esc(jobLabel(j))}${stamp(j) ? ` · ${esc(ago(stamp(j), now))}` : ""}</span>`;
  }

  function runLine(r, now) {
    const label = r.running ? "Running" : r.stopped ? "Stopped" : r.exit_code === 0 ? "Finished" : "Failed";
    const t = runStamp(r);
    return `<a href="#/runs/${encodeURIComponent(r.id)}">${esc(r.job_title || r.title || "Job run")}</a>`
      + ` <span class="muted">· ${esc(label)}${t ? ` · ${esc(ago(t, now))}` : ""}</span>`;
  }

  function blockerRow(g) {
    const jobs = Array.isArray(g.jobs) ? g.jobs : [];
    const waiting = jobs.length === 1
      ? `<a href="#/jobs/${encodeURIComponent(jobs[0].id)}">${esc(jobs[0].title || "1 job")}</a>`
      : jobs.length > 1 ? `${jobs.length} jobs waiting` : "";
    const fix = g.cleared ? `<span class="pill ok">Cleared · resuming</span>`
      : g.kind === "git_lock" ? `<button type="button" class="btn small ghost" data-clear-git-lock>Clear lock</button>`
      : g.kind === "sign_in" && g.provider && g.provider !== "ai"
        ? `<button type="button" class="btn small ghost" data-action="ai_connect" data-params="${esc(JSON.stringify({ provider: g.provider, name: g.name }))}">Sign in to ${esc(g.name)}</button>`
      : g.kind === "tool" && g.tool?.installable
        ? `<button type="button" class="btn small ghost" data-install-tool="${esc(g.tool.id)}" data-install-tool-info="${esc(JSON.stringify(g.tool))}">Install ${esc(g.tool.name)}…</button>`
      : "";
    return `<div class="home-status-blocker" title="${esc(g.detail || "")}"><span>${esc(g.title || "Blocked")}${waiting ? ` <span class="muted">· ${waiting}</span>` : ""}</span>${fix}</div>`;
  }

  function render({ git = {}, jobs = [], archived = [], runs = [], blockers = [], now } = {}) {
    const seen = new Set(jobs.map((j) => j.id).filter(Boolean));
    const archivedEntries = (Array.isArray(archived) ? archived : [])
      .filter((j) => j && !j.corrupt && !seen.has(j.id) && !/_task_\d+$/.test(String(j.id || "")))
      .map((j) => ({ ...j, archived: true }));
    const ran = jobs.concat(archivedEntries)
      .filter(didRun)
      .sort((a, b) => stamp(b) - stamp(a));
    const ranIds = new Set(ran.map((j) => j.id).filter(Boolean));
    const jobRuns = (Array.isArray(runs) ? runs : [])
      .filter((r) => r && (r.job || r.result_job) && !NON_JOB_RUN_ACTIONS.has(String(r.action || "")))
      .sort((a, b) => runStamp(b) - runStamp(a));
    const latestJob = ran[0] || null;
    const latestRun = jobRuns[0] || null;
    const useRunForLast = Boolean(
      latestRun && (!latestJob || (!ranIds.has(latestRun.job || latestRun.result_job) && runStamp(latestRun) > stamp(latestJob)))
    );
    const lastRunHtml = useRunForLast ? runLine(latestRun, now) : latestJob ? jobLine(latestJob, now) : "No jobs have run yet";
    const lastGoodJob = ran.find((j) => SUCCEEDED.has(String(j.status || ""))) || null;
    const lastGoodRun = !lastGoodJob ? (jobRuns.find((r) => !r.running && !r.stopped && r.exit_code === 0) || null) : null;
    const showLastGood = lastGoodJob ? (useRunForLast || lastGoodJob !== latestJob)
      : Boolean(lastGoodRun && (!useRunForLast || lastGoodRun !== latestRun));
    const lastGoodHtml = lastGoodJob ? jobLine(lastGoodJob, now) : lastGoodRun ? runLine(lastGoodRun, now) : "";
    const active = runs.filter((r) => r.running && r.action !== "dev_preview" && r.action !== "ai_connect").length;
    const needsYou = jobs.filter((j) => j.state?.group === "needs_you" && !j.active_run).length;
    const pill = active ? `<span class="pill working">${active} run${active === 1 ? "" : "s"} in progress</span>`
      : needsYou ? `<a class="pill attention" href="#/?filter=needs_you&amp;jump=jobs" title="Show them">${needsYou} job${needsYou === 1 ? " needs" : "s need"} you</a>` : "";
    const blockerList = Array.isArray(blockers) ? blockers : [];
    return `<section class="card home-project-status mb-16" id="home-project-status" aria-labelledby="home-project-status-title">
      <div class="card-h"><h2 id="home-project-status-title">Project status</h2>${pill}</div>
      <div class="card-b"><ul class="home-status-facts">
        <li><strong>Last commit</strong><span>${commitLine(git?.last_commit, git?.last_commit_at)}</span></li>
        <li><strong>Last job run</strong><span>${lastRunHtml}</span></li>
        ${showLastGood ? `<li><strong>Last success</strong><span>${lastGoodHtml}</span></li>` : ""}
        ${blockerList.length ? `<li class="home-status-blocked"><strong>Blocked</strong><span class="home-status-blockers">${blockerList.map(blockerRow).join("")}</span></li>` : ""}
      </ul></div>
    </section>`;
  }

  root.HomeStatus = { render, commitLine };
})(typeof globalThis !== "undefined" ? globalThis : this);

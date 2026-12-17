(function (root) {
  "use strict";
  // Home's Project status card: how many jobs need attention and why, and how many are running. Only counts, each linking
  // to those jobs; which jobs, the last run and the last commit are on the job list, Activity and Git pages.
  const esc = (s) => root.Html.escape(String(s ?? ""));

  // attention: how many jobs need attention; states: [{label, count}] of their statuses; running: runs in progress.
  function render({ attention = 0, states = [], running = 0 } = {}) {
    const href = (state) => `#/?${new URLSearchParams({ filter: "needs_you", ...(state ? { state } : {}), jump: "jobs" })}`;
    const runningLink = running ? `<a class="pill working" data-status-link="running" href="#/">${running} running</a>` : "";
    const head = (side) => `<div class="card-h"><h2 id="home-project-status-title">Project status</h2>${side}</div>`;
    const open = (cls) => `<section class="card home-project-status${cls} mb-16" id="home-project-status" aria-labelledby="home-project-status-title">`;
    if (!attention) {
      return `${open("")}${head(`<span class="home-status-side"><span class="muted">No jobs need attention</span>${runningLink}</span>`)}</section>`;
    }
    const why = states.length === 1
      ? `<p class="home-status-why">${esc(states[0].label)}</p>`
      : `<ul class="home-status-why">${states.map((s) => `<li><a data-status-link="state" href="${esc(href(s.label))}">${s.count} · ${esc(s.label)}</a></li>`).join("")}</ul>`;
    return `${open(" has-attention")}${head(runningLink)}
      <div class="card-b"><a class="home-status-count" data-status-link="attention" href="${esc(href(""))}">${attention} job${attention === 1 ? " needs" : "s need"} attention</a>${why}</div>
    </section>`;
  }

  root.HomeStatus = { render };
})(typeof globalThis !== "undefined" ? globalThis : this);

(function (root) {
  "use strict";
  // Home's Project status card: an actionable rollup of job states. Shows which jobs need attention or are paused,
  // why they are in that state, and the authoritative next action or direct link to resolve/review them.
  const esc = (s) => root.Html.escape(String(s ?? ""));

  function renderAction(action) {
    if (!action || !action.label) return "";
    const cls = `btn small${action.primary ? " primary" : ""}`;
    if (action.command) {
      const params = action.params ? ` data-params="${esc(JSON.stringify(action.params))}"` : "";
      return `<button type="button" class="${cls}" data-action="${esc(action.command)}"${params}>${esc(action.label)}</button>`;
    }
    if (action.href) return `<a class="${cls}" href="${esc(action.href)}">${esc(action.label)}</a>`;
    return "";
  }

  function render({ attention = 0, pausedCount = 0, states = [], groups = null, running = 0 } = {}) {
    const href = (state, filter = "needs_you") => `#/?${new URLSearchParams({ filter, ...(state ? { state } : {}), jump: "jobs" })}`;
    const runningLink = running ? `<a class="pill working" data-status-link="running" href="#/">${running} running</a>` : "";
    const head = (side) => `<div class="card-h"><h2 id="home-project-status-title">Project status</h2>${side}</div>`;
    const open = (cls) => `<section class="card home-project-status${cls} mb-16" id="home-project-status" aria-labelledby="home-project-status-title">`;
    const hasGroups = Array.isArray(groups) && groups.length > 0;

    if (!attention && !pausedCount && !hasGroups) {
      return `${open("")}${head(`<span class="home-status-side"><span class="muted">No jobs need attention</span>${runningLink}</span>`)}</section>`;
    }

    if (hasGroups) {
      const headline = attention > 0
        ? `<a class="home-status-count" data-status-link="attention" href="${esc(href(""))}">${attention} job${attention === 1 ? " needs" : "s need"} attention</a>`
        : pausedCount > 0
          ? `<a class="home-status-count" data-status-link="paused" href="#/?filter=working&amp;jump=jobs">${pausedCount} paused job${pausedCount === 1 ? "" : "s"}</a>`
          : `<span class="home-status-count">${esc(groups[0].label)}</span>`;
      const showGroupHeaders = groups.length > 1 || groups.some((g) => g.items.length > 1);
      const bodyGroups = groups.map((g) => {
        const groupLink = g.filter
          ? `<a data-status-link="state" href="${esc(href(g.stateLabel || "", g.filter))}">${g.items.length} · ${esc(g.label)}</a>`
          : `<span>${g.items.length} · ${esc(g.label)}</span>`;
        const rows = g.items.map((item) => `
          <div class="home-status-item" data-status-job="${esc(item.id || "")}">
            <div class="home-status-item-main">
              <a class="home-status-job" href="${esc(item.href || "#/")}">${esc(item.title)}</a>
              ${item.reason ? `<div class="home-status-reason">${esc(item.reason)}</div>` : ""}
            </div>
            ${item.action ? `<div class="home-status-action">${renderAction(item.action)}</div>` : ""}
          </div>`).join("");
        return `<div class="home-status-group" data-status-group="${esc(g.key)}">
          ${showGroupHeaders ? `<div class="home-status-group-h">${groupLink}</div>` : ""}
          <div class="home-status-items">${rows}</div>
        </div>`;
      }).join("");
      return `${open(attention > 0 ? " has-attention" : "")}${head(runningLink)}
        <div class="card-b">${headline}${bodyGroups}</div>
      </section>`;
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

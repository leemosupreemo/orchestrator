(function (root) {
  "use strict";
  // Home's Project status card: an adaptive project-level triage rollup.
  // - Zero jobs: hidden.
  // - One job: direct job, concise reason, missing requirements, and contextual action.
  // - Multiple jobs: collapsible status categories (initially collapsed, max 3 previews + View all when > 3)
  //   plus at most one highest-impact shared dependency resolution.
  const esc = (s) => root.Html.escape(String(s ?? ""));
  const MAX_PREVIEW = 3;
  const CAT_ICONS = { blocked: "i-alert", failed: "i-stop", approval: "i-eye", paused: "i-pause" };

  function renderIcon(key) {
    const id = CAT_ICONS[key] || "i-alert";
    return `<svg class="icon icon-sm home-status-cat-icon is-${esc(key)}" aria-hidden="true"><use href="#${id}"/></svg>`;
  }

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

  function renderSingleJob(g, item, { attention, pausedCount, runningLink, open, head }) {
    const headline = attention > 0
      ? ""
      : `<a class="home-status-count" data-status-link="paused" href="#/?filter=working&amp;jump=jobs">${pausedCount} paused job${pausedCount === 1 ? "" : "s"}</a>`;
    const blockers = Array.isArray(item.blockers) ? item.blockers : [];
    const inlineBlockers = blockers.length > 0 && blockers.length <= 2;
    const reqs = !inlineBlockers && Array.isArray(item.requirements) && item.requirements.length
      ? `<div class="home-status-reqs">${esc(item.requirements.join(" · "))}</div>`
      : "";
    const blockerRows = inlineBlockers ? `<div class="home-status-blockers">${blockers.map((b) => `
      <div class="home-status-blocker" data-blocker-id="${esc(b.id || "")}">
        <div class="home-status-item-main">
          <div class="home-status-blocker-name">${esc(b.name || "Requirement")}</div>
          ${b.reason ? `<div class="home-status-reason">${esc(b.reason)}</div>` : ""}
        </div>
        ${b.action ? `<div class="home-status-action">${renderAction(b.action)}</div>` : ""}
      </div>`).join("")}</div>` : "";
    const bodyContent = inlineBlockers
      ? `<details class="home-status-job-fold" open data-status-job="${esc(item.id || "")}">
          <summary class="home-status-item">
            <div class="home-status-item-main">
              <a class="home-status-job" href="${esc(item.href || "#/")}">${esc(item.title)}</a>
              ${item.reason ? `<div class="home-status-reason">${esc(item.reason)}</div>` : ""}
            </div>
            <svg class="icon icon-sm home-status-chev" aria-hidden="true"><use href="#i-chevron"/></svg>
          </summary>
          ${blockerRows}
        </details>`
      : `<div class="home-status-item" data-status-job="${esc(item.id || "")}">
          <div class="home-status-item-main">
            <a class="home-status-job" href="${esc(item.href || "#/")}">${esc(item.title)}</a>
            ${item.reason ? `<div class="home-status-reason">${esc(item.reason)}</div>` : ""}
            ${reqs}
          </div>
          ${item.action ? `<div class="home-status-action">${renderAction(item.action)}</div>` : ""}
        </div>`;
    return `${open(attention > 0 ? " has-attention" : "")}${head(runningLink)}
      <div class="card-b">
        ${headline}
        ${bodyContent}
      </div>
    </section>`;
  }

  function renderCategory(g, href, { openByDefault = false } = {}) {
    const filterParams = new URLSearchParams({ filter: g.filter || "needs_you", category: g.key, jump: "jobs" });
    const filterHref = `#/?${filterParams}`;
    const preview = g.items.slice(0, MAX_PREVIEW);
    const rows = preview.map((item) => `
      <a class="home-status-preview" data-status-job="${esc(item.id || "")}" href="${esc(item.href || "#/")}">
        <span class="home-status-preview-main">
          <span class="home-status-job">${esc(item.title)}</span>
          ${item.reason ? `<span class="home-status-reason">${esc(item.reason)}</span>` : ""}
        </span>
      </a>`).join("");
    const viewAll = g.items.length > MAX_PREVIEW
      ? `<a class="home-status-view-all" data-status-link="category" href="${esc(filterHref)}">View all ${g.items.length} ›</a>`
      : "";
    return `<details class="home-status-cat" data-status-group="${esc(g.key)}"${openByDefault ? " open" : ""}>
      <summary class="home-status-cat-summary">
        <span class="home-status-cat-left">${renderIcon(g.key)}<span>${esc(g.label)}</span></span>
        <span class="home-status-cat-right"><span class="count">${g.items.length} issue${g.items.length === 1 ? "" : "s"}</span><svg class="icon icon-sm home-status-chev" aria-hidden="true"><use href="#i-chevron"/></svg></span>
      </summary>
      <div class="home-status-cat-body">${rows}${viewAll}</div>
    </details>`;
  }

  function renderSharedDependency(dep) {
    if (!dep || !dep.name || !(dep.count >= 2)) return "";
    const action = dep.action ? renderAction(dep.action) : "";
    const scopeNote = dep.scope_id && dep.scope_id !== "local" ? ` · ${dep.scope_id}` : "";
    return `<div class="home-status-shared" data-shared-dep="${esc(dep.id || "")}">
      <div class="home-status-item-main">
        <div class="home-status-job">${esc(dep.name)}</div>
        <div class="home-status-reason">Blocking ${dep.count} jobs${esc(scopeNote)}</div>
      </div>
      ${action ? `<div class="home-status-action">${action}</div>` : ""}
    </div>`;
  }

  function render({ attention = 0, pausedCount = 0, states = [], groups = null, sharedDependency = null, running = 0 } = {}) {
    const href = (state, filter = "needs_you") => `#/?${new URLSearchParams({ filter, ...(state ? { state } : {}), jump: "jobs" })}`;
    const runningLink = running ? `<a class="pill working" data-status-link="running" href="#/">${running} running</a>` : "";
    const head = (side) => `<div class="card-h"><h2 id="home-project-status-title">Project status</h2>${side}</div>`;
    const open = (cls) => `<section class="card home-project-status${cls} mb-16" id="home-project-status" aria-labelledby="home-project-status-title">`;
    const hasGroups = Array.isArray(groups) && groups.length > 0;

    if (!attention && !pausedCount && !hasGroups) {
      return "";
    }

    if (hasGroups) {
      const attentionGroups = groups.filter((g) => g.key !== "paused" && Array.isArray(g.items) && g.items.length > 0);
      const pausedGroups = groups.filter((g) => g.key === "paused" && Array.isArray(g.items) && g.items.length > 0);
      const groupedAttentionCount = attentionGroups.reduce((sum, g) => sum + g.items.length, 0);
      const effectiveAttention = groupedAttentionCount || attention;

      // Single job needing attention
      if (effectiveAttention === 1 && attentionGroups.length === 1 && attentionGroups[0].items.length === 1 && !pausedGroups.length) {
        return renderSingleJob(attentionGroups[0], attentionGroups[0].items[0], {
          attention: effectiveAttention,
          pausedCount,
          runningLink,
          open,
          head,
          href,
        });
      }
      // Only paused jobs (kept separate from attention counts)
      if (!effectiveAttention && pausedGroups.length === 1 && pausedGroups[0].items.length === 1) {
        return renderSingleJob(pausedGroups[0], pausedGroups[0].items[0], {
          attention: 0,
          pausedCount: pausedGroups[0].items.length,
          runningLink,
          open,
          head,
          href,
        });
      }

      const headline = effectiveAttention > 0
        ? ""
        : pausedCount > 0
          ? `<a class="home-status-count" data-status-link="paused" href="#/?filter=working&amp;jump=jobs">${pausedCount} paused job${pausedCount === 1 ? "" : "s"}</a>`
          : "";

      const catHtml = attentionGroups.map((g) => renderCategory(g, href)).join("");
      const sharedHtml = renderSharedDependency(sharedDependency);
      const pausedHtml = pausedGroups.map((g) => renderCategory(g, href)).join("");

      return `${open(effectiveAttention > 0 ? " has-attention" : "")}${head(runningLink)}
        <div class="card-b">${headline}${catHtml}${sharedHtml}${pausedHtml}</div>
      </section>`;
    }

    const why = states.length === 1
      ? `<p class="home-status-why">${esc(states[0].label)}</p>`
      : `<ul class="home-status-why">${states.map((s) => `<li><a data-status-link="state" href="${esc(href(s.label))}">${s.count} · ${esc(s.label)}</a></li>`).join("")}</ul>`;
    return `${open(" has-attention")}${head(runningLink)}
      <div class="card-b">${why}</div>
    </section>`;
  }

  function depQuickAction(jobId, d, fallbackHref = `#/jobs/${encodeURIComponent(jobId || "")}`) {
    if (!d) return { label: "View job", href: fallbackHref };
    if (d.kind === "license" && d.status !== "unverified") {
      return { label: "Set up license", command: "setup-license-modal", params: { job: jobId, dep: d }, primary: true };
    }
    if (d.action === "locate_files" || d.kind === "reference" || d.resource_id) {
      if (d.here) {
        return { label: "Use this folder", command: "use-dep-folder", params: { job: jobId, resourceId: d.resource_id || d.id, here: d.here }, primary: true };
      }
      return { label: "Locate folder", command: "locate-dep-folder", params: { job: jobId, resourceId: d.resource_id || d.id }, primary: true };
    }
    if (d.action === "confirm_prerequisite") {
      return { label: d.action_label || "Confirm prerequisite", command: "confirm-dep-prereq", params: { job: jobId, id: d.finding_id || d.id }, primary: true };
    }
    if (["check_license", "clear_lock", "check_again", "install_tool"].includes(d.action)) {
      return {
        label: d.action_label || (d.kind === "license" ? "Check license" : "Check again"),
        command: "resolve-dependency",
        params: { id: d.id, kind: d.kind, key: d.key, scope: d.scope, scope_id: d.scope_id || "", action: d.action },
        primary: true,
      };
    }
    return { label: "Resolve requirements", command: "open-requirements-modal", params: { job: jobId }, primary: true };
  }

  root.HomeStatus = { render, depQuickAction };
})(typeof globalThis !== "undefined" ? globalThis : this);

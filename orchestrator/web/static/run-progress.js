(function (root) {
  "use strict";

  function computeProgress(r) {
    const p = (r && r.progress) || {};
    const done = Boolean(
      r && !r.running && r.exit_code === 0
      && !r.result?.partial
      && !(r.result?.tone && r.result.tone !== "ok")
      && !(r.result?.next?.action && r.result?.next?.label),
    );
    const reported = Number.isFinite(p.percent) ? p.percent : (Number.isFinite(p.pct) ? p.pct : null);
    const frozen = Boolean(r && (r.stopping || r.stopped));
    const percent = done ? 100 : (reported !== null ? Math.max(0, Math.min(99, Math.round(reported))) : null);
    const indeterminate = Boolean(r && r.running && !frozen && percent === null);
    const stages = Array.isArray(p.stages) ? p.stages : [];
    const metrics = p.metrics && typeof p.metrics === "object" ? p.metrics : {};
    const retrying = Boolean(r && r.running && !frozen && p.retrying);
    const retry = p.retry && typeof p.retry === "object" ? p.retry : null;
    return { p, done, percent, indeterminate, stages, metrics, retrying, retry };
  }

  function renderBar(state) {
    if (state.indeterminate) {
      return '<div class="live-run-progress is-indeterminate" role="progressbar" aria-label="Working" aria-valuetext="In progress"><div class="live-run-progress-fill"></div></div>';
    }
    if (state.percent !== null) {
      return `<progress class="live-run-progress" value="${state.percent}" max="100" aria-label="Progress: ${state.percent}%"></progress>`;
    }
    return "";
  }

  function formatMetrics(metrics, esc) {
    const items = [];
    if (Number.isFinite(metrics.tasks_total) && metrics.tasks_total > 0) {
      items.push(`${metrics.tasks_done ?? 0}/${metrics.tasks_total} tasks`);
    }
    if (Number.isFinite(metrics.parallel_active) && metrics.parallel_active > 1) {
      items.push(`${metrics.parallel_active} parallel`);
    }
    if (Number.isFinite(metrics.build_targets_total) && metrics.build_targets_total > 0) {
      items.push(`${metrics.build_targets_done ?? 0}/${metrics.build_targets_total} targets`);
    }
    if (Number.isFinite(metrics.tests_total) && metrics.tests_total > 0) {
      const failed = metrics.tests_failed ? ` (${metrics.tests_failed} failed)` : "";
      items.push(`${metrics.tests_passed ?? 0}/${metrics.tests_total} tests${failed}`);
    }
    if (Number.isFinite(metrics.requirements_total) && metrics.requirements_total > 0) {
      items.push(`${metrics.requirements_verified ?? 0}/${metrics.requirements_total} requirements`);
    }
    return items.length
      ? `<div class="run-progress-metrics muted">${items.map((x) => `<span>${esc(x)}</span>`).join(" · ")}</div>`
      : "";
  }

  function renderStages(stages, esc) {
    if (!stages.length) return "";
    return `<ol class="run-status-stages" aria-label="Stages">${stages.map((st) => {
      const status = st.status || "pending";
      const current = status === "running" || status === "retrying" ? ' aria-current="step"' : "";
      const tag = status === "completed" ? " ✓"
        : status === "skipped" ? " (skipped)"
        : status === "failed" ? " (failed)"
        : status === "retrying" ? " (retrying)"
        : "";
      return `<li class="is-${esc(status)}"${current}>${esc(st.label || st.id)}${esc(tag)}</li>`;
    }).join("")}</ol>`;
  }

  function retryNotice(state, esc) {
    if (!state.retrying) return "";
    const parts = ["Retrying"];
    if (state.retry?.model) parts.push(`after ${state.retry.model}`);
    if (state.retry?.reason) parts.push(`(${state.retry.reason})`);
    return `<div class="run-retry-note muted">${esc(parts.join(" "))}</div>`;
  }

  function renderCompact(r, esc) {
    const state = computeProgress(r);
    const bar = renderBar(state);
    const pctText = state.percent !== null && r.running ? `<span class="run-progress-pct muted">${state.percent}%</span>` : "";
    const retry = retryNotice(state, esc);
    return `${bar || ""}${pctText ? `<div class="row align-center gap-8">${pctText}</div>` : ""}${retry}`;
  }

  function renderDetails(r, esc) {
    const state = computeProgress(r);
    const bar = renderBar(state);
    const pctText = state.percent !== null ? `<span class="run-progress-pct muted">${state.percent}%</span>` : "";
    const stages = renderStages(state.stages, esc);
    const metrics = formatMetrics(state.metrics, esc);
    const retry = retryNotice(state, esc);
    return `${bar ? `<div class="row align-center gap-8">${bar}${pctText}</div>` : ""}${retry}${stages}${metrics}`;
  }

  function orbState(r, jobState = null) {
    const p = (r && r.progress) || {};
    const label = String(p.label || jobState?.label || "").toLowerCase();
    const stage = String(p.stage || "").toLowerCase();
    const status = String(jobState?.status || "").toLowerCase();
    const partial = Boolean(r && !r.running && r.result?.partial);
    const doneOk = Boolean(
      (r && !r.running && r.exit_code === 0 && !partial && !(r.result?.tone && r.result.tone !== "ok"))
      || (!r && ["completed", "done"].includes(status)),
    );
    if (doneOk) return "complete";
    if ((r && r.stopping) || /^stopping/.test(label)) {
      return "stopping";
    }
    if (
      (r && (r.stopped || partial))
      || status === "paused"
      || /paused|stopped/.test(label)
    ) {
      return "paused";
    }
    if (
      (r && r.waiting)
      || p.retrying
      || (Number.isFinite(p.stall) && p.stall > 0)
      || jobState?.free_ai_exhausted
      || jobState?.blocker_kind
      || status === "human-needed"
    ) {
      return "waiting";
    }
    if (!r && !["building", "fixing", "planning", "designing", "verifying", "reviewing"].includes(status) && !["building", "fixing"].includes(jobState?.label?.toLowerCase() || "")) {
      return "";
    }
    if (
      ["test", "verify", "review", "coverage"].includes(stage)
      || /verif|test|review|gate/.test(label)
      || ["verifying", "reviewing"].includes(status)
    ) {
      return "verifying";
    }
    if (
      (Array.isArray(p.calls) && p.calls.length > 0)
      || (Array.isArray(p.active_models) && p.active_models.length > 0)
      || (Number.isInteger(p.agents) && p.agents > 0)
      || /thinking|waiting for|synthesiz|planning|reading|analyzing|refining/.test(label)
      || ["planning", "designing"].includes(status)
    ) {
      return "thinking";
    }
    if (r?.running || ["building", "fixing"].includes(status) || ["building", "fixing"].includes(jobState?.label?.toLowerCase() || "")) {
      return "executing";
    }
    return "";
  }

  function renderOrb(r, jobState = null) {
    const state = orbState(r, jobState);
    if (!state) return "";
    const labels = {
      thinking: "AI thinking",
      executing: "Executing",
      verifying: "Verifying",
      waiting: "Waiting for resources",
      stopping: "Stopping",
      paused: "Paused",
      complete: "Complete",
    };
    if (state === "paused") {
      return `<span class="ai-orb is-static" data-orb-state="paused" role="img" aria-label="Paused" title="Paused"><svg class="icon icon-sm" aria-hidden="true"><use href="#i-pause"/></svg></span>`;
    }
    return `<span class="ai-orb" data-orb-state="${state}" role="img" aria-label="${labels[state] || "Active"}" title="${labels[state] || ""}">
      <span class="ai-orb-halo" aria-hidden="true"></span>
      <span class="ai-orb-core" aria-hidden="true"></span>
      <span class="ai-orb-orbit" aria-hidden="true"><span class="ai-orb-dot"></span></span>
      <svg class="ai-orb-check" viewBox="0 0 24 24" aria-hidden="true"><path d="M6.5 12.5 10.5 16.5 17.5 8.5"/></svg>
    </span>`;
  }

  root.RunProgressView = { computeProgress, renderBar, renderCompact, renderDetails, renderStages, formatMetrics, orbState, renderOrb };
})(typeof window !== "undefined" ? window : globalThis);

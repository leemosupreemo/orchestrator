(function (root) {
  "use strict";

  // These are display states. Execution and permission decisions stay with the server.
  const states = {
    starting: ["Starting", "working"],
    thinking: ["Planning / thinking", "working"],
    executing: ["Executing", "working"],
    verifying: ["Verifying", "working"],
    retrying: ["Retrying", "working"],
    "retry-scheduled": ["Waiting to retry", "neutral", "i-refresh"],
    "waiting-resources": ["Waiting for resources", "attention", "i-alert"],
    queued: ["Queued", "neutral", "i-checklist"],
    input: ["Waiting for you", "attention", "i-chat"],
    stopping: ["Stopping…", "attention", "i-stop"],
    paused: ["Paused", "neutral", "i-pause"],
    complete: ["Complete", "done", "i-check"],
    failed: ["Failed", "failed", "i-alert"],
    blocked: ["Blocked", "attention", "i-alert"],
    offline: ["Connection unavailable", "attention", "i-alert"],
  };
  const verifying = new Set(["test", "verify", "review", "coverage", "visual_check", "test_suite", "test_plan", "test_command", "retry_verification", "final_check"]);
  const planning = new Set(["planning", "plan", "design", "new_job", "plan_epic", "revise", "splinter"]);
  const interrupted = new Set([-15, -9, 143, 130]);
  const animated = (key) => Boolean(states[key] && !states[key][2]);

  function runActivity(run, { connected = true, waitingForResources = false } = {}) {
    if (!run) return "";
    if (run.running === true || run.starting === true) {
      if (!connected) return "offline";
      if (run.stopping) return "stopping";
      if (run.waiting) return "input";
      if (run.queued || run.status === "queued") return "queued";
      const p = run.progress || {};
      if (p.retry?.scheduled === true) return "retry-scheduled";
      if (waitingForResources || run.waiting_for_resources || p.waiting_for_resources) return "waiting-resources";
      if (p.retrying) return "retrying";
      if (verifying.has(p.stage) || verifying.has(run.action)) return "verifying";
      if (planning.has(p.step_kind) || planning.has(p.stage) || planning.has(run.action) ||
          p.calls?.length || p.active_models?.length || p.agents > 0) return "thinking";
      return run.starting || (!p.stage && !p.step && !p.activity && !p.stages?.length && !p.metrics && !run.last_line)
        ? "starting" : "executing";
    }
    if (run.status === "queued") return "queued";
    if (run.stopped || interrupted.has(run.exit_code) || run.result?.partial) return "paused";
    if (run.exit_code === 0 && run.result?.next?.action) {
      return run.result.tone === "bad" ? "failed" : "input";
    }
    if (run.exit_code === 0 && (!run.result?.tone || run.result.tone === "ok")) return "complete";
    if (run.exit_code != null || run.result?.tone === "bad") return "failed";
    return "";
  }

  function jobActivity(job, run, { connected = true } = {}) {
    const status = job?.status;
    const state = job?.state || {};
    if (!connected && (run?.running === true || job?.active_run || state.group === "working")) return "offline";
    if (run?.running === true || run?.starting === true) {
      return runActivity(run, { waitingForResources: state.waiting_for_resources === true });
    }
    if (state.stopping) return "stopping";
    if (state.paused_by_user || status === "paused") return "paused";
    if (status === "completed" || state.tone === "done") return "complete";
    if (state.free_ai_exhausted || state.waiting_for_resources) return "waiting-resources";
    if (state.blocker_kind) return "blocked";
    if (state.tone === "failed" || status === "failed") return "failed";
    if (job?.question || status === "human-needed" || state.group === "needs_you") return "input";
    if (["scheduled", "queued"].includes(status)) return "queued";
    return "";
  }

  function taskActivity(task, parent = "") {
    switch (task?.state) {
      case "running": return ["offline", "stopping", "paused"].includes(parent) ? parent : "executing";
      case "queued": return "queued";
      case "waiting": return "input";
      case "waiting_task":
      case "waiting_prerequisite": return "waiting-resources";
      case "complete": return "complete";
      case "failed": return "failed";
      case "paused": return "paused";
      default: return "";
    }
  }

  function recordActivity(status, live, options) {
    if (live) return runActivity(live, options);
    return { queued: "queued", waiting: "input", succeeded: "complete", failed: "failed", stopped: "paused" }[status] || "";
  }

  function renderLoading({ compact = false } = {}) {
    return compact
      ? '<span class="run-spin" aria-hidden="true"></span>'
      : '<span class="spinner" aria-hidden="true"></span>';
  }

  function renderIcon(key) {
    const icon = states[key]?.[2];
    return icon ? `<svg class="icon activity-status-icon" aria-hidden="true"><use href="#${icon}"/></svg>` : "";
  }

  function labelFor(key) {
    return states[key]?.[0] || "";
  }

  function renderStatus(key, esc, { label = labelFor(key), tone = states[key]?.[1] || "neutral" } = {}) {
    return `<span class="pill ${esc(tone)} activity-status"${key ? ` data-activity-state="${esc(key)}"` : ""}>${animated(key) ? renderLoading({ compact: true }) : renderIcon(key)}${esc(label)}</span>`;
  }

  function renderHero(key, { ai = false } = {}) {
    if (!Object.hasOwn(states, key)) return "";
    if (!animated(key)) return `<span class="activity-hero-slot" data-activity-state="${key}" aria-hidden="true">${renderIcon(key)}</span>`;
    if (!ai) return `<span class="activity-hero-slot" data-activity-state="${key}" aria-hidden="true">${renderLoading()}</span>`;
    return `<span class="ai-orb" data-orb-state="${key}" aria-hidden="true">
      <span class="ai-orb-halo"></span><span class="ai-orb-core"></span>
      <span class="ai-orb-orbit"><span class="ai-orb-dot"></span></span>
    </span>`;
  }

  function usesAI(run) {
    return run?.uses_ai ?? Boolean(run?.job || run?.result_job || run?.progress?.calls?.length || run?.progress?.models?.length);
  }

  function alignAnimations(element) {
    if (root.document?.hidden) return;
    for (const animation of element?.getAnimations?.({ subtree: true }) || []) {
      if (animation.effect?.getComputedTiming?.().iterations === Infinity) animation.startTime = 0;
    }
  }

  function computeProgress(r, options) {
    const p = r?.progress || {};
    const activity = runActivity(r, options);
    const done = activity === "complete";
    const countedSteps = Number.isInteger(p.step) && p.step > 0 && Number.isInteger(p.total) && p.total >= p.step;
    const fraction = Number.isFinite(p.step_fraction) ? Math.max(0, Math.min(1, p.step_fraction)) : 0;
    const reported = Number.isFinite(p.percent) ? p.percent : Number.isFinite(p.pct) ? p.pct
      : !("percent" in p) && countedSteps ? (p.step - 1 + fraction) / p.total * 100 : null;
    const percent = done ? 100 : reported !== null ? Math.max(0, Math.min(99, Math.round(reported))) : null;
    const indeterminate = Boolean(r?.running && animated(activity) && percent === null);
    const stages = Array.isArray(p.stages) ? p.stages : r?.running && p.step_kind === "task" && p.stage
      ? [["implement", "Implement"], ["build", "Build"], ["test", "Test"]].map(([id, label]) => ({
        id, label, status: p.stage === id ? "running" : "pending",
      })) : [];
    const metrics = p.metrics && typeof p.metrics === "object" ? p.metrics : {};
    const retry = p.retry && typeof p.retry === "object" ? p.retry : null;
    return { activity, done, percent, indeterminate, stages, metrics, retry };
  }

  function renderBar(state, { className = "live-run-progress", label = "Progress" } = {}) {
    if (state.indeterminate) {
      return '<div class="live-run-progress is-indeterminate" role="progressbar" aria-label="Working" aria-valuetext="In progress"><div class="live-run-progress-fill"></div></div>';
    }
    if (state.percent !== null) {
      return `<progress class="${className}" value="${state.percent}" max="100" aria-label="${label}: ${state.percent}%"></progress>`;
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

  function renderStages(stages, esc, active = true) {
    if (!stages.length) return "";
    return `<ol class="run-status-stages" aria-label="Stages">${stages.map((st) => {
      const status = st.status || "pending";
      const current = active && (status === "running" || status === "retrying") ? ' aria-current="step"' : "";
      const tag = status === "completed" ? " ✓"
        : status === "skipped" ? " (skipped)"
        : status === "failed" ? " (failed)"
        : status === "retrying" ? " (retrying)"
        : "";
      return `<li class="is-${esc(status)}"${current}>${esc(st.label || st.id)}${esc(tag)}</li>`;
    }).join("")}</ol>`;
  }

  function retryNotice(state, esc) {
    if (!["retrying", "retry-scheduled"].includes(state.activity)) return "";
    const parts = [labelFor(state.activity)];
    if (state.retry?.model) parts.push(`after ${state.retry.model}`);
    if (state.retry?.reason) parts.push(`(${state.retry.reason})`);
    return `<div class="run-retry-note muted">${esc(parts.join(" "))}</div>`;
  }

  function renderCompact(r, esc, options) {
    const state = computeProgress(r, options);
    const bar = renderBar(state);
    const pctText = state.percent !== null && r.running ? `<span class="run-progress-pct muted">${state.percent}%</span>` : "";
    const retry = retryNotice(state, esc);
    return `${bar || ""}${pctText ? `<div class="row align-center gap-8">${pctText}</div>` : ""}${retry}`;
  }

  function renderDetails(r, esc, options) {
    const state = computeProgress(r, options);
    const bar = renderBar(state);
    const pctText = state.percent !== null ? `<span class="run-progress-pct muted">${state.percent}%</span>` : "";
    const stages = renderStages(state.stages, esc, animated(state.activity));
    const metrics = formatMetrics(state.metrics, esc);
    const retry = retryNotice(state, esc);
    return `${bar ? `<div class="row align-center gap-8">${bar}${pctText}</div>` : ""}${retry}${stages}${metrics}`;
  }

  root.RunProgressView = {
    runActivity, jobActivity, taskActivity, recordActivity, animated, usesAI, labelFor,
    renderHero, renderIcon, renderLoading, renderStatus, alignAnimations,
    computeProgress, renderBar, renderCompact, renderDetails,
  };
})(typeof window !== "undefined" ? window : globalThis);

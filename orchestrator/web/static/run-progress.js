(function (root) {
  "use strict";

  // These are display states. Execution and permission decisions stay with the server.
  const states = {
    starting: ["Starting", "working"],
    thinking: ["Planning", "working"],
    implementing: ["Implementing", "working"],
    building: ["Building", "working"],
    looking: ["Checking what's available", "working"],
    executing: ["Executing", "working"],
    verifying: ["Verifying", "working"],
    retrying: ["Retrying", "working"],
    "retry-scheduled": ["Waiting to retry", "neutral", "i-refresh"],
    "waiting-resources": ["Waiting for resources", "attention", "i-alert"],
    queued: ["Queued", "neutral", "i-checklist"],
    input: ["Waiting for you", "attention", "i-chat"],
    stopping: ["Stopping…", "neutral", "i-stop"],
    paused: ["Paused", "neutral", "i-pause"],
    complete: ["Complete", "done", "i-check"],
    ready: ["Ready to finish", "done", "i-check"],  // built and passed: the last decision is yours
    failed: ["Failed", "failed", "i-alert"],
    blocked: ["Blocked", "attention", "i-alert"],
    offline: ["Connection unavailable", "attention", "i-alert"],
  };
  const verifying = new Set(["test", "acceptance", "verify", "review", "coverage", "visual_check", "test_suite", "test_plan", "test_command", "retry_verification", "final_check"]);
  const planning = new Set(["planning", "plan", "design", "new_job", "plan_epic", "revise", "add_task", "splinter"]);
  // Ended from outside (a stop, a signal, a restart) rather than by finishing or failing.
  const cutShort = (run) => Boolean(run?.stopped || run?.exit_code < 0 || [129, 130, 137, 143].includes(run?.exit_code));

  // What a run said that can be an error. Rules between sections, and what an AI's tools print along the way ([stderr] …) unless
  // it reads like an error, are neither a reason nor a detail.
  const saysError = /error|fail|fatal|exception|cannot|can't|not found|denied|refused|timed? ?out/i;
  const errorText = (text) => String(text || "").split("\n").filter((l) => !/^\s*[-=_*─━═]{3,}\s*$/.test(l)
    && (!/^\s*\[stderr\]/.test(l) || saysError.test(l))).join("\n").replace(/\n\s*\n+/g, "\n\n").trim();
  const animated = (key) => Boolean(states[key] && !states[key][2]);

  // Older run records only have the headline. Keep that fallback out of execution decisions.
  function planOutcome(run) {
    if (!run || run.running || cutShort(run) || run.exit_code !== 0) return "";
    const result = run.result || run;
    const outcome = result.plan_outcome || run.plan_outcome;
    const title = result.headline || run.headline || "";
    if (outcome === "failed" || title.startsWith("Plan couldn't pass review")) return "failed";
    if (outcome === "resource" || title.startsWith("AI usage limit reached — plan improvements")) return "blocked";
    if (outcome === "review" || title.includes("(nothing built yet)")) return "input";
    return "";
  }

  // Newest first. Preserve each attempt for deep links, task filters and recovery.
  function historyGroups(runs) {
    const groups = [];
    for (const run of runs) {
      const group = groups[groups.length - 1];
      const retry = group?.attempts.at(-1);
      const parent = retry?.recovery_of_run_id || retry?.parent_run_id;
      if (retry?.action === "revise" && retry.corrective !== false && run.phase === "plan" && !run.side &&
          ["new_job", "revise", "answer"].includes(run.action) &&
          (parent ? parent === run.id : retry.launch_settings?.yolo && run.launch_settings?.yolo &&
            planOutcome(run) === "failed")) {
        group.attempts.push(run);
      } else {
        groups.push({ run, attempts: [run] });
      }
    }
    return groups;
  }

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
      if (run.action === "check_resource") return "looking";  // it reads for the job; it doesn't plan or build it
      if (verifying.has(p.stage) || verifying.has(run.action)) return "verifying";
      const plans = planning.has(p.step_kind) || planning.has(p.stage) || planning.has(run.action);
      if (!plans && p.stage === "implement") return "implementing";  // an AI writing the code isn't planning it
      if (!plans && p.stage === "build") return "building";
      if (plans || p.calls?.length || p.active_models?.length || p.agents > 0) return "thinking";
      return run.starting || (!p.stage && !p.step && !p.activity && !p.stages?.length && !p.metrics && !run.last_line)
        ? "starting" : "executing";
    }
    if (run.status === "queued") return "queued";
    if (cutShort(run) || run.result?.partial) return "paused";
    if (planOutcome(run)) return planOutcome(run);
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
    if (state.tone === "failed" || status === "failed" || state.next?.action === "debug") return "failed";  // a build or tests that need a fix
    if (["merge", "complete"].includes(state.next?.action)) return "ready";
    if (job?.question || status === "human-needed" || state.group === "needs_you") return "input";
    if (["scheduled", "queued"].includes(status)) return "queued";
    return "";
  }

  function toneFor(key) {
    return states[key]?.[1] || "";
  }

  // The one colour a job has, wherever it is shown: Home, its page, its steps and the page of the run that got it there.
  function jobTone(job, run, options) {
    return toneFor(jobActivity(job, run, options)) || job?.state?.tone || "neutral";
  }

  // How a row or a card shows that it waits for the person: `needs-you`, in the colour of the state it is in. "" when it doesn't: a
  // machine's turn, nobody's yet, or paused by the person, who knows.
  const needsYouClass = (tone) => ({ attention: "needs-you", failed: "needs-you is-failed", done: "needs-you is-ready" })[tone] || "";
  function jobNeedsYou(job, run) {
    if (run?.running ? !run.waiting : job?.active_run || job?.archived || job?.state?.group !== "needs_you") return "";
    return needsYouClass(jobTone(job, run));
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

  // A mark before a title only once things have settled (done, paused, failed...): work in progress is said in words.
  function renderHero(key) {
    if (!Object.hasOwn(states, key) || animated(key)) return "";
    return `<span class="activity-hero-slot" data-activity-state="${key}" aria-hidden="true">${renderIcon(key)}</span>`;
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
    const measured = done ? 100 : reported !== null ? Math.max(0, Math.min(99, Math.round(reported))) : null;
    // A run that is going always shows how far along it is, from 0%: a bar that loops says nothing about progress.
    const percent = measured ?? (r?.running && animated(activity) ? 0 : null);
    const metrics = p.metrics && typeof p.metrics === "object" ? p.metrics : {};
    return { activity, done, percent, metrics };
  }

  function renderBar(state, { className = "live-run-progress", label = "Progress", showPercent = false } = {}) {
    if (state.percent !== null) {
      const bar = `<progress class="${className}" value="${state.percent}" max="100" aria-label="${label}: ${state.percent}%"></progress>`;
      return showPercent
        ? `<div class="live-run-progress-row">${bar}<span class="progress-text live-run-progress-pct" aria-hidden="true">${state.percent}%</span></div>`
        : bar;
    }
    return "";
  }

  // "Task 2 of 5", for a numbered run. Nothing when there is only one: "1 of 1" reads as finished.
  function countLabel(p, step = p.step) {
    if (!(p.total > 1)) return "";
    if (p.step_kind !== "task") return `Step ${step} of ${p.total}`;
    return `${p.step_through > step ? `Tasks ${step}–${p.step_through}` : `Task ${step}`} of ${p.total}`;
  }

  function formatMetrics(metrics, esc) {
    const items = [];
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

  // Shows a visible percentage beside the bar. The stage and task count
  // stay in the status line and "Task 2 of 5". A model that failed is listed under the run's details (Skipped models).
  function renderCompact(r, esc, options) {
    return renderBar(computeProgress(r, options), { showPercent: true });
  }

  function renderDetails(r, esc, options) {
    return `${renderCompact(r, esc, options)}${formatMetrics(computeProgress(r, options).metrics, esc)}`;
  }

  // A job no AI can work on until a limit resets: the same words and the same way on, wherever it is shown.
  const MANAGE_AI = `<a class="btn small primary" href="#/config/ai">Manage AI models</a>`;
  const waitsForAi = (state) => Boolean(state?.free_ai_exhausted || state?.primary_cta === "connect_ai" || state?.blocker_kind === "usage_limit" || state?.label === "Waiting for an AI");
  const aiWaitHeadline = (job, free) => job?.blocker?.needs ? `${job.blocker.needs}.` : free ? "Your free AI models are out of usage." : "";
  function aiWaitText(state, job, freeProject = false) {  // a project kept to free models can't use paid ones
    const back = state?.auto_resume_enabled ? Number(job?.blocker?.until || 0) * 1000 : 0;
    const clock = back > Date.now() ? new Date(back).toLocaleString([], {
      ...(new Date(back).toDateString() === new Date().toDateString() ? {} : { weekday: "short" }), hour: "numeric", minute: "2-digit" }) : "";
    if (job?.blocker?.needs) return `It carries on by itself when ${(job.blocker.tools || []).join(" or ") || "one"} is back${clock ? `, around ${clock}` : ""}. Resume to build with the AI available now instead.`;  // keep_moving.py
    return `${freeProject ? "Connect another free model" : job?.free_only ? "Connect more, or turn off Free AI only in this job's settings" : "Connect another AI, or pick other models in this job's settings"}.${clock ? ` Otherwise it carries on by itself around ${clock}.` : ""}`;
  }

  root.RunProgressView = { waitsForAi, aiWaitHeadline, aiWaitText, MANAGE_AI,
    runActivity, planOutcome, historyGroups, cutShort, errorText, jobActivity, jobTone, jobNeedsYou, needsYouClass, toneFor, taskActivity, recordActivity, animated, labelFor, countLabel,
    renderHero, renderIcon, renderLoading, renderStatus, alignAnimations,
    computeProgress, renderBar, renderCompact, renderDetails,
  };
})(typeof window !== "undefined" ? window : globalThis);

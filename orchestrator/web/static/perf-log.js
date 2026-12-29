// How long a person waits: from clicking to a page drawn, and from opening the app to its first page. For each, which API
// call took longest, so "slow" comes with a suspect. Numbers and page names only; they join the connection log
// (app.js ConnectionLog), reach this computer's client.jsonl, and `orchestrator perf` reads them back.
(function (root) {
  "use strict";

  // `/api/jobs/20261226-090728-feature-1?x=1` -> `jobs/:id`, so calls to one endpoint add up and nothing typed is kept.
  function endpoint(path) {
    return String(path || "").split("?")[0].replace(/^\/?(?:api\/)?/, "")
      .replace(/^((?:jobs|runs|epics))\/[^/]+/, "$1/:id").slice(0, 80);
  }

  // One navigation at a time: begin() when a page starts loading, call() for each API answer that arrives meanwhile,
  // end() when the page is drawn. A newer begin() replaces an older one that never finished.
  function create(now) {
    const clock = now || (() => root.performance.now());
    let nav = null;
    return {
      begin(page) { nav = { page: String(page || ""), start: clock(), calls: [] }; },
      call(path, ms) { if (nav) nav.calls.push({ path: endpoint(path), ms: Math.round(ms) }); },
      cancel() { nav = null; },
      end() {
        if (!nav) return null;
        const done = nav;
        nav = null;
        const slowest = done.calls.reduce((worst, c) => (!worst || c.ms > worst.ms ? c : worst), null);
        return { page: done.page, ms: Math.round(clock() - done.start), calls: done.calls.length,
          slow_path: slowest ? slowest.path : "", slow_ms: slowest ? slowest.ms : 0 };
      },
    };
  }

  // What the browser measured about opening the app: when the server first answered, when something first appeared, and
  // how much was downloaded. Missing pieces (an older browser) are left out.
  function loadTimings(perf) {
    const p = perf || root.performance;
    const out = {};
    try {
      const nav = p.getEntriesByType("navigation")[0];
      if (nav && nav.responseStart > 0) out.ttfb_ms = Math.round(nav.responseStart);
      const paint = p.getEntriesByType("paint").find((e) => e.name === "first-contentful-paint");
      if (paint) out.first_paint_ms = Math.round(paint.startTime);
      const bytes = p.getEntriesByType("resource").reduce((sum, r) => sum + (r.transferSize || 0), 0) + (nav?.transferSize || 0);
      if (bytes > 0) out.kb = Math.round(bytes / 1024);
    } catch { /* not available here */ }
    return out;
  }

  root.PerfLog = { create, endpoint, loadTimings };
})(typeof window !== "undefined" ? window : globalThis);

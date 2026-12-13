(function (root) {
  "use strict";

  // A job that is kept on another computer is the same job as any other. What differs is three separate facts, which are
  // worked out separately and never inferred from one another:
  //   - the job's own status (its state, from the job page's one set of rules; not decided here),
  //   - the computer that holds it: online, offline, or online but not reachable (and whether it was running the job),
  //   - how fresh this copy is: whether sharing works, and when the record and the unfinished files were last saved.
  // This module only words the last two and decides whether continuing here needs a warning first.

  const FRESH_SECONDS = 300; // a copy written this recently, with the computer online, is as current as we can say

  function connection(name, machine, wasRunning) {
    const online = Boolean(machine && (machine.online || machine.reachable)); // either signal says it is up
    const reachable = Boolean(machine && machine.reachable);
    if (online && reachable) {
      return wasRunning
        ? { state: "running", tone: "info", text: `${name} is running this job now.` }
        : { state: "online", tone: "ok", text: `${name} is online.` };
    }
    if (online) return { state: "unreachable", tone: "warn", text: `Can't connect to ${name}.` };
    return wasRunning
      ? { state: "offline-interrupted", tone: "warn", text: `Work was interrupted when ${name} went offline.` }
      : { state: "offline", tone: "warn", text: `${name}, which was handling this job, is offline.` };
  }

  function syncState(input, conn, nowSeconds) {
    if (input.sharing === false) {
      return { state: "off", text: "Sync is off. Changes on " + input.machineName + " may not be available here." };
    }
    if (input.syncFailing) return { state: "failing", text: "Sync failed. You're viewing the last saved version." };
    if (!input.syncedAt) return { state: "unknown", text: "Unable to confirm whether all changes are available." };
    const live = conn.state === "online" || conn.state === "running";
    if (live && conn.state === "online" && nowSeconds - input.syncedAt <= FRESH_SECONDS) {
      return { state: "current", text: "All saved work is up to date." };
    }
    return { state: "delayed", text: "Some recent work may be missing." };
  }

  /**
   * @param {object} input machineName, machine {online, reachable}, wasRunning (the last snapshot showed a run), syncedAt
   *   (seconds), wipAt (seconds) / wipError, sharing, syncFailing, ago(seconds) -> "2h ago", now (ms)
   */
  function describe(input) {
    const name = input.machineName || "the other computer";
    const nowSeconds = (input.now == null ? Date.now() : input.now) / 1000;
    const conn = connection(name, input.machine, Boolean(input.wasRunning));
    const sync = syncState({ ...input, machineName: name }, conn, nowSeconds);
    const ago = input.ago || ((t) => String(t));
    const record = input.syncedAt ? `Job information synced ${ago(input.syncedAt)}` : "Job information age unknown";
    const files = input.wipAt ? `Unfinished files backed up ${ago(input.wipAt)}`
      : input.wipError ? "Unfinished files could not be backed up" : "";
    // Only a computer we can reach right now has nothing newer that we are not seeing; anything else is a risk worth saying.
    const confirmFirst = !(conn.state === "online" || conn.state === "running");
    return {
      connection: conn, sync, freshness: [record, files].filter(Boolean), confirmFirst,
      confirm: confirmFirst ? {
        title: "Continue on this computer?",
        lead: `${conn.state === "unreachable" ? `Can't connect to ${name}` : `${name} is offline`}. Orchestrator will use the latest available copies.`,
        facts: [record.replace("Job information synced ", "Job information · synced "), files ? files.replace("Unfinished files ", "Unfinished files · ") : "No backup of unfinished files"],
        // The side branch is a best effort (wip_backup.keep_stranded, which records an error on the other computer when it fails).
        note: `More recent changes may still be on ${name}. If it reconnects with newer work, Orchestrator will try to save it separately instead of overwriting this copy, and the job page on ${name} says if it couldn't.`,
      } : null,
    };
  }

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function bannerHtml(view, { busy = false, canReach = true, machineName = "the other computer" } = {}) {
    const cta = busy
      ? `<button type="button" class="btn primary" data-switch-machine${canReach ? "" : ` disabled data-why="${esc(machineName)} is offline"`}>Switch to ${esc(machineName)}</button>
         <button type="button" class="btn danger" data-stop-and-take-over${canReach ? "" : ` disabled data-why="${esc(machineName)} is offline"`}>Stop run &amp; take over here</button>`
      : `<button type="button" class="btn primary" data-remote-continue>Continue on this computer</button>`;
    return `<section class="remote-notice notice ${view.connection.tone === "warn" ? "warn" : ""}" role="status" aria-label="Where this job is kept">
      <div class="remote-notice-main">
        <strong>${view.connection.tone === "warn" ? root.RunProgressView?.renderIcon("offline") || "" : ""}${esc(view.connection.text)}</strong>
        <span class="muted">${esc(view.sync.text)}</span>
        ${view.freshness.length ? `<span class="muted t-secondary remote-notice-fresh">${view.freshness.map(esc).join(" · ")}</span>` : ""}
      </div>
      <div class="row gap-8 wrap remote-notice-actions">${cta}</div>
    </section>`;
  }

  function confirmHtml(confirm) {
    return `<p>${esc(confirm.lead)}</p>
      <ul class="remote-confirm-facts">${confirm.facts.map((f) => `<li>${esc(f)}</li>`).join("")}</ul>
      <p class="muted">${esc(confirm.note)}</p>`;
  }

  root.RemoteJob = { describe, bannerHtml, confirmHtml, FRESH_SECONDS };
})(typeof window !== "undefined" ? window : globalThis);

(function (root) {
  "use strict";

  // Saved ways of doing a job (orchestrator/workflows.py). Choosing one on New job adds its text to the request; the job is then
  // like any other. The server decides what a workflow may hold; this only shows them and collects what the person typed.

  const GROUPS = [["project", "This project"], ["personal", "Yours"], ["skill", "From this project's AI skills"], ["builtin", "Built in"]];
  const SCOPE_NAMES = { project: "This project", personal: "Only me" };
  const TYPES = [["freestyle", "Decide when planning"], ["feature", "Feature"], ["bug", "Bug fix"], ["design", "Design"], ["coverage", "Tests"], ["quick", "Quick change"]];
  const refOf = (w) => `${w.scope}:${w.id}`;
  const find = (list, ref) => (list || []).find((w) => refOf(w) === ref) || null;

  // The + menu's row on New job. What each workflow is for needs a sentence, so they're chosen from a list with room for it.
  const menuHtml = (list) => (list?.length ? `<hr><button class="btn small" type="button" data-nj-workflow-pick>Use a workflow…</button>` : "");

  function pickerHtml(list, current = "") {
    const option = (w) => `<button type="button" class="import-option" data-workflow-pick="${esc(refOf(w))}"${refOf(w) === current ? ' aria-current="true"' : ""}><strong>${esc(w.name)}</strong>${
      w.summary ? `<span>${esc(w.summary)}</span>` : ""}</button>`;
    return `<p class="muted">Its steps are added to your request. You can still change what you wrote.</p>
      ${GROUPS.map(([scope, title]) => [title, list.filter((w) => w.scope === scope)]).filter(([, found]) => found.length)
        .map(([title, found]) => `<h3>${esc(title)}</h3><div class="import-options">${found.map(option).join("")}</div>`).join("")}
      <p><button type="button" class="linklike" data-workflow-pick="manage">Manage workflows…</button></p>`;
  }

  // The workflow they choose, "manage" to make or change one, or null.
  async function pick(list, current = "") {
    let chosen = null;
    const body = document.querySelector("#dialog-body");
    const choose = (e) => {
      const b = e.target.closest("[data-workflow-pick]");
      if (b) { chosen = b.dataset.workflowPick; document.querySelector("#dialog").close("chosen"); }
    };
    body.addEventListener("click", choose);
    await root.formDialog("Use a workflow", pickerHtml(list, current), "Close");
    body.removeEventListener("click", choose);
    return chosen;
  }

  function chipHtml(list, ref) {
    const w = find(list, ref);
    return w ? `<span class="chip" title="${esc(w.summary)}">Workflow: ${esc(w.name)}<button type="button" data-nj-workflow-remove aria-label="Remove ${esc(w.name)}">✕</button></span>` : "";
  }

  const area = (name, label, value, rows, hint = "") => `<label class="field"><span>${label}</span><textarea name="${name}" rows="${rows}">${esc(value)}</textarea>${hint ? `<small class="hint-text">${hint}</small>` : ""}</label>`;
  const lines = (items) => (items || []).join("\n");

  function formHtml(w = {}, scope = "project", fixedScope = false) {
    const note = scope === "project" || !fixedScope ? `<small class="hint-text">A project workflow is shared with everyone who works on this project.</small>` : "";
    return `<label class="field"><span>Name</span><input type="text" name="name" required maxlength="80" value="${esc(w.name || "")}" placeholder="e.g. Prepare a release"></label>
      <label class="field"><span>What it's for <span class="muted">(optional)</span></span><input type="text" name="summary" maxlength="200" value="${esc(w.summary || "")}"></label>
      ${area("instructions", "What to do", w.instructions || "", 7)}
      ${area("deliverables", `What to hand back <span class="muted">(optional, one per line)</span>`, lines(w.deliverables), 3)}
      ${area("verification", `Done when <span class="muted">(optional, one per line)</span>`, lines(w.verification), 3)}
      ${area("tools", `Useful tools <span class="muted">(optional, one per line)</span>`, lines(w.tools), 2)}
      <label class="field"><span>Kind of work</span><select name="type">${TYPES.map(([v, t]) => `<option value="${v}" ${v === (w.type || "freestyle") ? "selected" : ""}>${t}</option>`).join("")}</select></label>
      ${fixedScope ? note : `<label class="field"><span>Who can use it</span><select name="scope">${Object.entries(SCOPE_NAMES).map(([v, t]) =>
        `<option value="${v}" ${v === scope ? "selected" : ""}>${t}</option>`).join("")}</select>${note}</label>`}`;
  }

  // Asks for a workflow's text and saves it. What was typed comes back when the server refuses it, with the reason.
  async function edit(start = {}, { scope = "project", existing = false, title = "New workflow" } = {}) {
    let typed = start;
    for (;;) {
      const v = await formDialog(title, formHtml(typed, scope, existing), "Save");
      if (!v) return null;
      scope = existing ? scope : v.scope;
      typed = { ...v, id: existing ? start.id : undefined, from_job: start.from_job };
      for (const key of ["deliverables", "verification", "tools"]) typed[key] = String(v[key] || "").split("\n").map((x) => x.trim()).filter(Boolean);
      try {
        const saved = (await api("workflows", { method: "POST", body: { scope, workflow: typed, replace: existing } })).workflow;
        toast(`Saved “${saved.name}”. To use it, tap + on New job.`);
        return { ...saved, scope };
      } catch (err) { toast(err.message, true); }
    }
  }

  async function saveFromJob(jobId) {
    const { workflow } = await api(`workflows/from-job/${encodeURIComponent(jobId)}`);
    return edit(workflow, { title: "Save as workflow" });
  }

  function listHtml(list) {
    const own = list.filter((w) => w.scope === "project" || w.scope === "personal");
    const rest = list.filter((w) => w.scope === "builtin");
    const row = (w, buttons) => `<div class="item"><div class="main-col"><div class="title">${esc(w.name)}</div><div class="meta">${esc([SCOPE_NAMES[w.scope], w.summary].filter(Boolean).join(" · "))}</div></div>
      <div class="side row gap-8">${buttons}</div></div>`;
    const button = (op, w, text, danger = "") => `<button type="button" class="btn small${danger}" data-workflow-op="${op}" data-ref="${esc(refOf(w))}" aria-label="${text} ${esc(w.name)}">${text}</button>`;
    return `${own.length ? `<div class="list">${own.map((w) => row(w, button("edit", w, "Edit") + button("delete", w, "Delete", " danger"))).join("")}</div>`
      : `<p class="muted">None saved yet. Save one here, or from a finished job's More menu.</p>`}
      ${rest.length ? `<h3>Built in</h3><div class="list">${rest.map((w) => row(w, button("copy", w, "Copy"))).join("")}</div>` : ""}`;
  }

  // The list, then whatever the person chose to do with one of them, then the list again until they close it.
  async function manage() {
    for (;;) {
      const list = (await api("workflows")).workflows;
      let chosen = null;
      const pick = (e) => {
        const b = e.target.closest("[data-workflow-op]");
        if (b) { chosen = { op: b.dataset.workflowOp, w: find(list, b.dataset.ref) }; document.querySelector("#dialog").close("chosen"); }
      };
      const body = document.querySelector("#dialog-body");
      body.addEventListener("click", pick);
      const wantsNew = await formDialog("Workflows", listHtml(list), "New workflow", { cancelLabel: "Close" });
      body.removeEventListener("click", pick);
      if (!chosen && !wantsNew) return;
      const { op, w } = chosen || {};
      if (!chosen) await edit();
      else if (op === "edit") await edit(w, { scope: w.scope, existing: true, title: "Edit workflow" });
      else if (op === "copy") await edit({ ...w, id: undefined, name: `${w.name} (ours)` }, { title: "Copy workflow" });
      else if (await formDialog("Delete workflow", `<p>Delete “${esc(w.name)}”${w.scope === "project" ? " for everyone on this project" : ""}? Jobs that used it are not changed.</p>`, "Delete workflow", { danger: true, compact: true })) {
        try { await api("workflows/delete", { method: "POST", body: { scope: w.scope, id: w.id } }); toast("Deleted"); } catch (err) { toast(err.message, true); }
      }
    }
  }

  root.Workflows = { menuHtml, pickerHtml, pick, chipHtml, formHtml, listHtml, find, refOf, edit, manage, saveFromJob };
})(typeof window !== "undefined" ? window : globalThis);

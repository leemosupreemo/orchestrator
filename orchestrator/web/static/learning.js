(function (root) {
  "use strict";

  // What verified jobs taught that could become lasting guidance (orchestrator/project_learning.py). The server says what is proven or
  // out of date and what would be written; nothing changes until the person agrees here.

  const ACTIONS = { instruction: "Add…", workflow: "Save as workflow…", remove: "Remove…" };
  const title = (s) => s.kind === "remove" ? `No longer holds: ${s.text}` : s.what;

  // The card for the Product page: nothing when there is nothing to decide.
  function cardHtml(suggestions) {
    if (!suggestions?.length) return "";
    return `<section class="card mb-16" id="sec-learning"><div class="card-h"><h2>Learned from finished jobs <span class="count">${suggestions.length}</span></h2></div>
      <div class="list">${suggestions.map((s, i) => `<div class="item"><div class="main-col"><div class="title">${esc(title(s))}</div><div class="meta">${esc(s.why)}</div></div>
        <div class="side row gap-8"><button type="button" class="btn small ghost" data-learning="dismiss" data-n="${i}" aria-label="Don't suggest again: ${esc(title(s))}">Dismiss</button>
        <button type="button" class="btn small" data-learning="act" data-n="${i}" aria-label="${ACTIONS[s.kind]} ${esc(title(s))}">${ACTIONS[s.kind]}</button></div></div>`).join("")}</div></section>`;
  }

  const post = (op, body) => api(`learning/${op}`, { method: "POST", body });
  const written = (done, said) => toast(`${said} ${done.to}${done.committed ? " and committed" : ". Commit it so every job has it"}.`);

  async function act(s) {
    if (s.kind === "workflow") {
      const saved = await Workflows.saveFromJob(s.from_job);
      if (saved) await post("settle", { id: s.id, workflow: `${saved.scope}:${saved.id}` });
      return Boolean(saved);
    }
    if (s.kind === "remove") {
      if (!await formDialog("Remove instruction", `<p>Remove this line from ${esc(s.to)}?</p><blockquote>${esc(s.text)}</blockquote>`, "Remove", { danger: true })) return false;
      written(await post("remove", { id: s.id }), "Removed from");
      return true;
    }
    const v = await formDialog("Add to project instructions", `<p>Every AI that works on this project will follow this. It is added to ${esc(s.to)}.</p>
      <label class="field"><span>Instruction</span><textarea name="text" rows="4" required maxlength="500">${esc(s.text)}</textarea></label>`, "Add");
    if (!v) return false;
    written(await post("promote", { id: s.id, text: v.text }), "Added to");
    return true;
  }

  // Returns whether anything was decided, so the page can be drawn again.
  async function handle(button, suggestions) {
    const s = suggestions[Number(button.dataset.n)];
    try {
      if (button.dataset.learning === "act") return await act(s);
      await post("settle", { id: s.id });
      return true;
    } catch (err) { toast(err.message, true); return false; }
  }

  root.Learning = { cardHtml, handle };
})(typeof window !== "undefined" ? window : globalThis);

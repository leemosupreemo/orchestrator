(function (root) {
  "use strict";

  // The one HTML-escaping helper every page script uses for text it puts into markup. Load it first.
  const ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"};

  const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ENTITIES[c]);

  // Every status card: the state of a job or a run, whatever it is (working, blocked, failed, done). Its parts come in one order and take
  // their spacing from .status-card, so a part left out leaves no gap. All parts are markup: the caller escapes its text.
  //   attrs: its own attributes (a role, a data- hook)
  //   head: icon, step (small, before the title), title, corner (a pill or a button), and why (sentences under the title)
  //   body: what belongs to the explanation (a progress bar, a list, a form); fix: what the person does to resolve it
  //   note, actions, meta: what is saved, the one primary action with any lesser ones, and small facts about it
  //   extra: further sections, each under its own rule; foot: secondary, folded things
  function statusCard({id = "", kind = "", tone = "", variant = "expanded", running = false, label = "", attrs = "", icon = "", step = "", title = "", corner = "", overflowMenu = "", statusLabel = "", statusIcon = "", statusTone = "", description = "", why = [], body = "", progress = "", fix = "",
    note = "", settings = "", actions = "", primaryAction = "", secondaryAction = "", meta = "", extra = "", foot = ""}) {
    const has = (html) => String(html || "").trim();
    const part = (name, html) => (has(html) ? `<div class="status-${name}">${html}</div>` : "");
    const text = (html) => (has(html) ? `<p class="status-text">${html}</p>` : "");
    const normalizeActionBtn = (html) => html
      .replace(/(<button\b[^>]*>(?:(?!<\/button>)[\s\S])*?)\b(?:Retry [^<]+|Resume verification)(\s*<\/button>)/g, "$1Retry$2")
      .replace(/(<button\b[^>]*>)\s*(?:<svg\b[^>]*>[\s\S]*?<\/svg>\s*)?\bResume(?:\s+(?:run|planning|debugging))?(\s*<\/button>)/g, "$1Resume$2");
    const topRight = has(corner) ? normalizeActionBtn(corner) : overflowMenu;
    const actionBar = normalizeActionBtn(has(actions) ? actions : [secondaryAction, primaryAction].filter(has).join(""));
    const statusRow = has(statusLabel)
      ? `<div class="status-card-status${statusTone ? ` tone-${statusTone}` : ""}">${statusIcon}<span>${statusLabel}</span></div>`
      : "";
    const descRow = has(description) ? `<p class="status-card-description">${description}</p>` : "";
    const progRow = has(progress) ? `<div class="status-card-progress">${progress}</div>` : "";
    const classes = [
      "status-card",
      kind,
      tone ? `tone-${tone}` : "",
      variant === "compact" ? "variant-compact" : "",
      running ? "is-running-card" : "",
    ].filter(Boolean).join(" ");
    return `<section${id ? ` id="${id}" tabindex="-1"` : ""} class="${classes}"${label ? ` aria-label="${label}"` : ""}${attrs ? ` ${attrs}` : ""}>
      <div class="status-head"><div class="status-title-row">${icon}<h2 class="status-title">${step ? `<span class="status-step">${step}</span>` : ""}${title}</h2>${topRight}</div>${statusRow}${descRow}${why.map(text).join("")}</div>
      ${part("body", `${body}${progRow}`)}
      ${has(fix) ? `<div class="status-fix"><h3 class="status-label">How to resolve</h3>${fix}</div>` : ""}
      ${part("next", `${text(note)}${settings}${part("actions", actionBar)}${has(meta) ? `<p class="status-meta">${meta}</p>` : ""}`)}
      ${has(extra)}
      ${part("foot", foot)}
    </section>`;
  }

  // Every new button, or link that looks like one. `label` is plain text; `attrs` is markup (a data- hook, or act(...)).
  //   tone: "primary" (the one main action), "ghost", "danger", "go", or "" for a secondary action
  //   why: set to disable the button: the short reason it can't be used now, which a tap shows
  function button({label = "", tone = "", href = "", attrs = "", why = "", large = false}) {
    const classes = ["btn", large ? "" : "small", tone].filter(Boolean).join(" ");
    const more = attrs ? ` ${attrs}` : "";
    return href ? `<a class="${classes}" href="${escape(href)}"${more}>${escape(label)}</a>`
      : `<button type="button" class="${classes}"${why ? ` disabled data-why="${escape(why)}"` : ""}${more}>${escape(label)}</button>`;
  }

  // Title is plain text. Other slots are trusted markup, escaped by the caller.
  function actionRow({title, badges = "", meta = "", action = "", overflow = "", details = "",
                      attrs = "", leading = "", wideAction = false}) {
    const actions = action + overflow;
    return `<div class="item action-row${wideAction ? " wide-action" : ""}"${attrs ? " " + attrs : ""}>
      <div class="main-col">
        <div class="action-row-heading">${leading}<div class="title">${escape(title)}</div>${badges}</div>
        ${meta ? `<div class="meta">${meta}</div>` : ""}
      </div>
      ${actions ? `<div class="side">${actions}</div>` : ""}
      ${details ? `<div class="action-row-details">${details}</div>` : ""}
    </div>`;
  }

  // The ⋯ menu. Each item: [label, attributes (href=… makes it a link), hint, "danger"], or "---" for a line.
  // The one "Show N more": centred under a list, opening it in place (app.js grows it to fit).
  const showMore = (target, count, { attrs = "", cls = "" } = {}) =>
    `<div class="show-more${cls ? ` ${cls}` : ""}"><button type="button" class="btn small" data-show-all="${target}"${attrs ? ` ${attrs}` : ""}>Show ${count} more</button></div>`;

  function moreMenu(items, { label = "More", left = false, compact = false, icon = false, ariaLabel = "", symbol = "more", cls = "" } = {}) {
    const body = items.map((it) => {
      if (it === "---") return "<hr>";
      const tip = compact && it[2] ? ` title="${escape(it[2])}"` : "";
      const tag = it[1].startsWith("href=") ? "a" : "button";
      return `<${tag} class="btn${it[3] === "danger" ? " danger" : ""}" ${it[1]}${tip}>${escape(it[0])}</${tag}>${!compact && it[2] ? `<div class="hint">${escape(it[2])}</div>` : ""}`;
    }).join("");
    // The #i-more SVG icon unless the menu is about one thing (`symbol`, such as "share"); the label is what it's called on hover and for screen readers.
    const summary = icon
      ? `<summary class="btn small ghost icon-only more-icon-btn" aria-label="${escape(ariaLabel || label)}" title="${escape(ariaLabel || label)}"><svg class="icon icon-sm" aria-hidden="true"><use href="#i-more"/></svg></summary>`
      : `<summary class="btn icon-only more-icon-btn${cls ? ` ${cls}` : ""}" aria-label="${escape(ariaLabel || label)}" title="${escape(ariaLabel || label)}"><svg class="icon" aria-hidden="true"><use href="#i-${symbol}"/></svg></summary>`;
    return `<details class="more${left ? " left" : ""}">${summary}<div class="more-menu">${body}</div></details>`;
  }

  // What the open dialog can do now, in its one place for buttons: `main` at the right, `other` before it, each {label, run, why}, or
  // nothing while it works. For a dialog whose steps change while it is open; ✕ closes it. `body` is an element in it: once that is
  // gone, another dialog has taken over and the buttons are its own again.
  function dialogFooter(body, {main = null, other = null} = {}) {
    const find = (id) => root.document?.getElementById?.(id);
    const cancel = find("dialog-cancel");
    if (cancel) cancel.hidden = true;
    for (const [id, action] of [["dialog-ok", main], ["dialog-alt", other]]) {
      const el = find(id);
      if (!el) continue;
      el.hidden = !action;
      el.onclick = null;
      if (!action) continue;
      el.textContent = action.label;
      el.disabled = Boolean(action.why);
      if (el.dataset) el.dataset.why = action.why || "";
      if (action.run) el.onclick = (event) => {
        if (body?.isConnected === false) { el.onclick = null; return undefined; }
        event?.preventDefault?.();
        return action.run();
      };
    }
  }

  // Each surface supplies its own form names or event hooks and owns persistence.
  function executionSwitches({yolo, free, locked = false, why = "", busy = false,
                              yoloAttrs = 'name="yolo"', freeAttrs = 'name="free"'}) {
    const toggle = (label, attrs, checked, reason) => `<label class="yolo-switch">
      <input type="checkbox" role="switch" ${attrs} data-saved="${Boolean(checked)}"${checked ? " checked" : ""}${reason ? ` disabled data-why="${escape(reason)}"` : ""}>
      <span>${label}</span></label>`;
    const freeWhy = locked ? "Required by this project." : why || (busy ? "Change after this run finishes." : "");
    const notes = [...new Set([why, freeWhy].filter(Boolean))];
    return toggle("YOLO", yoloAttrs, yolo, why) + toggle("Free AI only", freeAttrs, locked || free, freeWhy)
      + notes.map(note => `<small class="muted t-secondary">${escape(note)}</small>`).join("");
  }

  root.Html = {escape, executionSwitches, button, actionRow, moreMenu, showMore, statusCard, dialogFooter};
})(typeof globalThis !== "undefined" ? globalThis : window);

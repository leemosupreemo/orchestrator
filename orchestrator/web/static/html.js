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
    const normalizeTitleBtn = (html) => html
      .replace(/(<button\b[^>]*>(?:(?!<\/button>)[\s\S])*?)\bRetry planning(\s*<\/button>)/g, "$1Retry$2")
      .replace(/(<button\b[^>]*>)\s*(?:<svg\b[^>]*>[\s\S]*?<\/svg>\s*)?\bResume(?:\s+(?:run|planning|debugging|verification))?(\s*<\/button>)/g, "$1Resume$2");
    let topRight = has(corner) ? normalizeTitleBtn(corner) : overflowMenu;
    let actionBar = has(actions) ? actions : [secondaryAction, primaryAction].filter(has).join("");
    actionBar = normalizeTitleBtn(actionBar);
    const titleActionMatch = actionBar.match(/<button\b[^>]*\bclass="[^"]*\bprimary\b[^"]*"[^>]*>(?:(?!<\/button>)[\s\S])*?\b(?:Retry|Resume)\s*<\/button>/);
    if (titleActionMatch) {
      actionBar = actionBar.replace(titleActionMatch[0], "").trim();
      topRight = has(topRight) ? `<div class="status-corner">${topRight}${titleActionMatch[0]}</div>` : titleActionMatch[0];
    }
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

  // The ⋯ menu. Each item: [label, attributes (href=… makes it a link), hint, "danger"], or "---" for a line.
  function moreMenu(items, { label = "More", left = false, compact = false, icon = false, ariaLabel = "" } = {}) {
    const body = items.map((it) => {
      if (it === "---") return "<hr>";
      const tip = compact && it[2] ? ` title="${escape(it[2])}"` : "";
      const tag = it[1].startsWith("href=") ? "a" : "button";
      return `<${tag} class="btn${it[3] === "danger" ? " danger" : ""}" ${it[1]}${tip}>${escape(it[0])}</${tag}>${!compact && it[2] ? `<div class="hint">${escape(it[2])}</div>` : ""}`;
    }).join("");
    // Always the #i-more SVG icon; the label is what it's called on hover and for screen readers.
    const summary = icon
      ? `<summary class="btn small ghost icon-only more-icon-btn" aria-label="${escape(ariaLabel || label)}" title="${escape(ariaLabel || label)}"><svg class="icon icon-sm" aria-hidden="true"><use href="#i-more"/></svg></summary>`
      : `<summary class="btn icon-only more-icon-btn" aria-label="${escape(ariaLabel || label)}" title="${escape(ariaLabel || label)}"><svg class="icon" aria-hidden="true"><use href="#i-more"/></svg></summary>`;
    return `<details class="more${left ? " left" : ""}">${summary}<div class="more-menu">${body}</div></details>`;
  }

  root.Html = {escape, button, moreMenu, statusCard};
})(typeof globalThis !== "undefined" ? globalThis : window);

/* global GALLERY, pages -- written into the page by ui_gallery.py; app.js */
// The component gallery's page (tests/ui_gallery.py). Runs after the app's own scripts, on the app's own page, with the server's answers
// saved in GALLERY: each state is drawn by pages.home, pages.job, liveRunCard and runStatus, exactly as the app draws it.
// No state's markup or wording is written here. window.galleryReady is set to true, or to the error, when it is all drawn.
(async () => {
  "use strict";
  const { esc } = { esc: Html.escape };
  const part = (html, selector) => {
    const box = document.createElement("div");
    box.innerHTML = html;
    return [...box.querySelectorAll(selector)].filter((el) => !el.parentElement.closest(selector)).map((el) => el.outerHTML).join("");
  };
  const frame = (key, place, label, html, wrap = (x) => x) => (html ? `<figure class="gallery-item" data-state="${key}" data-place="${place}">
      <figcaption class="t-secondary muted">${label}</figcaption>${wrap(html)}</figure>` : "");
  const answer = (path) => {
    const s = GALLERY.current;
    const [name] = path.split("?");
    if (name === "state") return state;
    if (name === "jobs") return { jobs: s?.list || (s ? [s.listed] : []) };
    if (s && name === `jobs/${s.key}`) return s.job;
    if (name === "jobs/archived") return { jobs: [] };
    if (name === "inbox") return { items: [] };
    if (name === "new-job/unfinished") return s?.unfinished || { requests: [] };
    return null; // not found: the pages carry on without it, as they do when a request fails
  };
  GALLERY.answer = (url) => answer(String(url).replace(/^.*?\/api\//, ""));

  // A run's card, or for one that simply works (it has none) the panel its info button opens.
  const runPart = (s) => {
    const part = (info) => globalThis.runStatus(s.run, null, s.job, { info });
    return part(false) || `<section class="run-stream"><div class="run-live is-open">${part(true)}</div></section>`;
  };

  const draw = async (key, s) => {
    s.key = key;
    s.listed = { ...s.listed, active_run: Boolean(s.run?.running) };
    s.job.runs = s.run ? [s.run] : []; // running, or only just ended: the server still has it; its record (job_runs) is the server's own
    s.job.overlaps = null; // the server saw every state's job in one project; here each is alone
    GALLERY.current = s;
    Object.assign(state, GALLERY.app, { jobs: [s.listed], runs: s.run ? [s.run] : [] });
    current = { page: "home", args: [], query: new URLSearchParams("filter=all"), rendered: "" };
    const home = await pages.home([], new URLSearchParams("filter=all"));
    current = { page: "job", args: [key], query: new URLSearchParams(), rendered: "" };
    const job = await pages.job([key], new URLSearchParams());
    const history = await pages.job([key, "history"], new URLSearchParams());
    current = { page: "run", args: [s.run?.id], query: new URLSearchParams(), rendered: "" };
    return `<section class="gallery-state" id="state-${key}"><h2 class="t-section">${esc(s.name)}</h2>
      ${frame(key, "home", "Home", part(home.html, ".job-swipe-wrap, .job-table-row"), (x) => `<div class="card" id="home-jobs"><div class="job-table">${x}</div></div>`)}
      ${s.run?.running ? frame(key, "live", "Home, running now", liveRunCard(s.run), (x) => `<div class="stack">${x}</div>`) : ""}
      ${frame(key, "job", "Job page", part(job.html, "#job-hero"))}
      ${s.run ? frame(key, "run", "Run page", runPart(s)) : ""}
    </section>`;
  };

  const buttons = [["Main", { tone: "primary" }], ["Secondary", {}], ["Quiet", { tone: "ghost" }], ["Stop", { tone: "danger" }], ["Not now", { why: "Another run is going." }]]
    .map(([label, more]) => Html.button({ label, ...more })).join("");

  const dialog = () => {
    formDialog("Remove MacBook Air?", "<p>Its jobs stay here. You can add it again later.</p>", "Remove computer", { danger: true });
    const box = document.getElementById("dialog");
    const html = `<dialog class="${box.className}" open>${box.innerHTML.replace(/ id="[^"]*"/g, "")}</dialog>`;
    box.close();
    return `<section class="gallery-state" id="dialog-sample"><h2 class="t-section">Dialog</h2>${html}</section>`;
  };

  // Home's whole Jobs card with several jobs, two of them on a computer that is off, and a request whose plan failed.
  const homeList = async () => {
    const away = { id: "pro", name: "Leemos MacBook Pro", online: false }, synced_at = GALLERY.now - 13 * 3600;
    const as = (key, id, title, more = {}) => ({ ...GALLERY.states[key].listed, id, title, active_run: false, ...more });
    const list = [
      as("approve", "l1", "[app/game] Snake engine: grid movement, food growth, collision end"),
      as("tests-failed", "l2", "[UI] Nokia-style presentation of the snake game"),
      as("paused", "l3", "[Flow] Start, game-over detection, and restart lifecycle for Snake", { remote_machine: away, synced_at }),
      as("review", "l4", "Player controls", { remote_machine: away, synced_at }),
      as("build-failed", "l5", "Sound and vibration"),
      as("question", "l6", "Sound effects", { part_of: { id: "l5", number: 1 } }),
      as("completed", "l7", "Vibration on collision", { part_of: { id: "l5", number: 2 } }),
      { id: "l8", title: "High scores", type: "epic", kind: "Epic", status: "backlog", updated: GALLERY.now, state: { group: "backlog", tone: "neutral", label: "Epic · no plan yet", next: { action: "plan_epic", label: "Make a plan" } } },
    ];
    const unfinished = { requests: [{ id: "req", summary: "A game of snake in style of Nokia phone Problem: Having fun Built for: iOS app, Android app", type: "freestyle", yolo: true,
      at: GALLERY.now - 9000, candidate_job_ids: [], outcome: { status: "failed", headline: "Planning failed", explanation: "The AI couldn’t make a usable plan. Your request is saved." } }], history: [], planning: false };
    GALLERY.current = { list, unfinished };
    Object.assign(state, GALLERY.app, { jobs: list, runs: [] });
    current = { page: "home", args: [], query: new URLSearchParams("filter=all"), rendered: "" };
    const home = await pages.home([], new URLSearchParams("filter=all"));
    return `<section class="gallery-state" id="home-list"><h2 class="t-section">Home, several jobs</h2>
      <figure class="gallery-item" data-place="home-list">${part(home.html, "#home-jobs")}</figure></section>`;
  };

  // What is wrong with what is drawn, as [state, place, rule, what]. The rules are docs/web-ui-conventions.md's.
  const RAW = /\b\w+(?:Error|Exception)\b:|Traceback|\[object |\bundefined\b|\bNaN\b|\(s\)|\[run-event\]/;
  const shown = (el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden";
  const canvas = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
  const rgba = (color) => { canvas.clearRect(0, 0, 1, 1); canvas.fillStyle = color; canvas.fillRect(0, 0, 1, 1); const [r, g, b, a] = canvas.getImageData(0, 0, 1, 1).data; return [r, g, b, a / 255]; };
  const over = (top, under) => [0, 1, 2].map((i) => top[i] * top[3] + under[i] * (1 - top[3])).concat(1);
  const behind = (el) => { const layers = []; for (let n = el; n; n = n.parentElement) layers.push(rgba(getComputedStyle(n).backgroundColor)); return layers.reverse().reduce((under, top) => over(top, under), [255, 255, 255, 1]); };
  const light = (c) => { const [r, g, b] = c.map((v) => { const x = v / 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; }); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const contrast = (el) => { const back = behind(el), text = over(rgba(getComputedStyle(el).color), back); const [hi, lo] = [light(text), light(back)].sort((a, b) => b - a); return (hi + 0.05) / (lo + 0.05); };
  window.galleryCheck = () => {
    const found = [], phone = innerWidth < 760;
    const dark = light(behind(document.body)) < 0.2;
    if (dark !== location.search.includes("dark")) found.push(["page", "", "theme", dark ? "dark" : "light"]);
    if (document.documentElement.scrollWidth > innerWidth) found.push(["page", "", "fits", `${document.documentElement.scrollWidth}px wide`]);
    // Home's Jobs card: buttons end on one edge, text starts on another (a part is indented), and each column stays put.
    const edges = (selector, side) => [...new Set([...document.querySelectorAll(`#home-list #home-jobs ${selector}`)].filter(shown).map((el) => Math.round(el.getBoundingClientRect()[side])))];
    // A job that needs you, or that you paused, has one button, and only then: never a status with no way on.
    for (const row of [...document.querySelectorAll("#home-list .home-job-main")].filter(shown)) {
      const job = GALLERY.current?.list.find((j) => j.id === row.closest("[data-swipe-job]")?.dataset.swipeJob), count = row.querySelectorAll(".home-job-action .btn").length;
      const wanted = !job || (!job.active_run && (job.state.group === "needs_you" || /^Paused/.test(job.state.label))) ? 1 : 0;
      if (count !== wanted) found.push(["home-list", "", "one button when it needs you", `${row.querySelector(".job-title").textContent}: ${count}`]);
      const away = job?.remote_machine && !job.remote_machine.online ? job.remote_machine.name : "", said = /is offline/.test(row.textContent);
      if (said !== Boolean(away) || !row.textContent.includes(away)) found.push(["home-list", "", "says its own computer is offline", row.querySelector(".job-title").textContent]);
    }
    if (/offline/.test(document.querySelector("#home-list #home-project-status")?.textContent || "")) found.push(["home-list", "", "says its own computer is offline", "in a notice above the list"]);
    for (const [what, selector, side] of [["row buttons", ".home-job-action .btn", "right"], ["titles", ":is(.job-swipe-wrap, [data-planning-request]) .job-title:not(.job-group-part *)", "left"],
      ["types", ".col-type .job-type-tag", "left"], ["statuses", ".col-status .pill", "left"]]) {
      const at = edges(selector, side);
      if (at.length > 1) found.push(["home-list", "", "lined up", `${what} at ${at.join(", ")}`]);
    }
    for (const item of document.querySelectorAll(".gallery-item[data-state]")) {
      const { state: key, place } = item.dataset, s = GALLERY.states[key], card = item.querySelector(".status-card, .job-swipe-wrap, .job-table-row, .job-stepper, .run-live");
      const say = (rule, what) => found.push([key, place, rule, String(what).replace(/\s+/g, " ").trim().slice(0, 140)]);
      const visible = (selector) => [...item.querySelectorAll(selector)].filter(shown);
      const edge = item.getBoundingClientRect().right + 1;
      const wide = visible("*").find((el) => !el.closest(".job-swipe-archive, svg") && el.getBoundingClientRect().right > edge);
      if (wide) say("fits", wide.className || wide.tagName);
      // A closed menu's choices aren't on the screen, whatever size the browser still reports for them.
      const buttons = visible(".btn").filter((b) => !b.classList.contains("icon-only") && !b.closest("details.more:not([open]) .more-menu"));
      const main = buttons.filter((b) => b.classList.contains("primary"));
      if (main.length > 1) say("one main action", main.map((b) => b.textContent).join(", "));
      if (buttons.length > 2) say("two buttons at most", buttons.map((b) => b.textContent.trim()).join(", "));
      const other = visible('[data-action="new_job"]')[0];
      if (other) say("acts on this job", `"${other.textContent.trim()}" starts another one`);
      for (const row of visible(".status-actions")) {
        const inRow = buttons.filter((b) => row.contains(b)), first = inRow.findIndex((b) => b.classList.contains("primary"));
        if (first >= 0 && first < inRow.length - 1) say("main action last", inRow.map((b) => b.textContent.trim()).join(", "));
      }
      for (const b of buttons) {
        const box = b.getBoundingClientRect(), target = Math.max(box.height, parseFloat(getComputedStyle(b, "::after").height) || 0);
        if (phone && target < 43.5) say("large enough to tap", `${b.textContent.trim()} ${target}px`);
        if (box.height > 34) say("one button size", `${b.textContent.trim()} is ${Math.round(box.height)}px tall`);
        if (phone && box.width > 170) say("as wide as its words", `${b.textContent.trim()} is ${Math.round(box.width)}px wide`);
        if (b.textContent.trim().split(/\s+/).filter((w) => /\w/.test(w)).length > 3) say("three words at most", b.textContent.trim());
      }
      // Every row of buttons ends at the card's right edge.
      const ends = visible(".status-actions, .job-steer-foot").map((row) => {
        const last = [...row.querySelectorAll(".btn")].filter(shown).map((b) => b.getBoundingClientRect().right);
        return last.length ? Math.round(row.getBoundingClientRect().right - Math.max(...last)) : 0;
      });
      if (ends.some((gap) => gap > 1)) say("buttons at the right", ends.join(", "));
      for (const b of visible("button:disabled")) if (!b.dataset.why) say("disabled says why", b.textContent);
      const text = card.innerText || "";
      const raw = text.match(RAW);
      if (raw) say("plain words", text.slice(Math.max(0, raw.index - 40), raw.index + 60));
      const lines = visible(".status-title, .status-text, .status-card-description").map((el) => el.innerText.trim().toLowerCase()).filter(Boolean);
      const twice = lines.find((line, i) => lines.indexOf(line) !== i);
      if (twice) say("said once", twice);
      const never = [...visible(".btn"), ...visible(".status-title, .pill, .activity-status")].map((el) => el.innerText.trim()).find((t) => (s.never || []).includes(t));
      if (never) say("true and useful", `says or offers "${never}"`);
      if (place === "stepper" && s.step) {
        const on = item.querySelector(".job-step.active .job-step-title")?.textContent.trim() || "none";
        if (on !== s.step) say("right step", `${on}, not ${s.step}`);
      }
      // The same colour in every place. A finished job has no current step.
      const quiet = card.matches(".run-live"); // a run that simply works has no card to colour
      const coloured = quiet ? null : place === "home" ? item.querySelector(".pill") : place === "stepper" ? item.querySelector(".job-step.active") : card;
      if (coloured) {
        const tone = ["working", "attention", "failed", "done"].find((t) => coloured.classList.contains(t) || coloured.classList.contains(`tone-${t}`)) || "plain";
        if (tone !== s.tone) say("right colour", `${tone}, not ${s.tone}`);
      } else if (!(place === "stepper" && s.tone === "done") && !quiet) say("right colour", "none");
      if (["job", "run"].includes(place) && !s.run?.running) {
        const said = visible(".status-title, .status-text, .status-body").map((el) => el.innerText).join(" ");
        if (s.says && !new RegExp(s.says, "i").test(said)) say("gives the reason", said || "nothing");
      }
      for (const el of visible("*")) {
        if (![...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim()) || el.closest(":disabled, .live-run-overlay, .stopping, [aria-disabled=true], .switch-off, svg")) continue;
        const ratio = contrast(el);
        if (ratio < 4.5 && !(getComputedStyle(el).opacity < 1)) { say("readable", `${el.textContent.trim().slice(0, 40)} ${ratio.toFixed(1)}:1`); break; }
      }
    }
    return found;
  };

  const drawn = [];
  try {
    for (const [key, s] of Object.entries(GALLERY.states)) drawn.push(await draw(key, s));
    const sample = dialog();
    const list = await homeList();
    document.documentElement.dataset.theme = new URLSearchParams(location.search).get("theme") || "light"; // the app chose its own as it started
    document.body.className = "gallery";
    document.body.dataset.page = "gallery";
    document.body.innerHTML = `${document.querySelector("svg:has(symbol)")?.outerHTML || ""}<main class="gallery-main">
      <header class="gallery-head"><h1 class="t-page">Component gallery</h1><div class="row gap-8">
        <button type="button" class="btn small" id="gallery-theme">Light or dark</button></div></header>
      <section class="gallery-state" id="buttons"><h2 class="t-section">Buttons</h2><div class="row gap-8 wrap">${buttons}</div></section>
      ${list}
      ${sample}
      ${drawn.join("")}</main>`;
    document.getElementById("gallery-theme").addEventListener("click", () => {
      const root = document.documentElement;
      root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
    });
    document.addEventListener("click", (e) => { // a picture of the app, not the app: nothing goes anywhere or starts anything
      if (e.target.closest("a, button") && !e.target.closest("#gallery-theme")) { e.preventDefault(); e.stopImmediatePropagation(); }
    }, true);
    window.galleryReady = true;
  } catch (error) {
    window.galleryReady = String(error?.stack || error);
  }
})();

(function (root) {
  "use strict";

  // The hosted app has no /api/… page for OpenRouter to come back to: it comes back to a page of the app itself, at an
  // address with no query string (openrouter-auth.js), and `state` is its own parameter. Both are set here as well as by
  // the Mac, so a Mac that hasn't updated yet (state inside the callback address) still returns to the right place.
  function hostedReturn(authUrl, answerState = "") {
    try {
      const parsed = new URL(authUrl), cb = parsed.searchParams.get("callback_url") || "";
      const state = parsed.searchParams.get("state") || (cb ? new URL(cb).searchParams.get("state") : "") || answerState || "";
      if (root.Account?.isHosted?.()) {
        parsed.searchParams.set("callback_url", new URL("openrouter-auth.html", root.location.origin + "/").toString());
        if (state) parsed.searchParams.set("state", state);
      }
      return { url: parsed.toString(), state };
    } catch { return { url: authUrl, state: answerState || "" }; }  // as the server gave it
  }

  async function open({ provider = "", retryJob = "", providers = null, api, formDialog, toast, route, esc, $ }) {
    let list = Array.isArray(providers) ? providers : null;
    if (!list) {
      try {
        if (retryJob) {
          const jobRes = await api(`jobs/${encodeURIComponent(retryJob)}`);
          list = Array.isArray(jobRes?.state?.unconnected_free_providers) ? jobRes.state.unconnected_free_providers : [];
        } else {
          const ai = await api("ai-providers");
          list = (ai.opencode_providers || []).filter((p) => !["opencode-zen", "groq"].includes(p.id));
        }
      } catch (err) {
        toast((err && err.message) || "Could not load eligible AI providers.", true);
        return;
      }
    }
    const available = list.filter((p) => !p.connected && p.id !== "opencode-zen");
    const pickerList = provider ? [] : (available.length ? available : list);
    let chosen = provider ? list.find((p) => p.id === provider) : (pickerList[0] || list[0]);
    if (!chosen) return;
    let authBusy = false;

    const renderPicker = () => {
      if (pickerList.length <= 1) return "";
      const options = pickerList.map((p) => {
        const note = p.verified_free ? "Free models included" : (p.subtitle || "Free tier");
        const selected = p.id === chosen.id;
        return `
          <button type="button" class="item row between align-center gap-8" data-oc-pick="${esc(p.id)}" aria-pressed="${selected ? "true" : "false"}"${authBusy ? ' disabled data-why="Finish or cancel the current sign-in first."' : ""}>
            <span class="stack gap-4"><strong>${root.AiIcons?.html(p.id) || ""}${esc(p.name)}</strong><small class="muted">${esc(note)}</small></span>
            ${selected ? `<span class="pill done">Selected</span>` : ""}
          </button>
        `;
      }).join("");
      return `<div class="stack gap-8"><span class="label">Choose a free provider</span><div class="list">${options}</div></div>`;
    };

    let byKey = false;  // OpenRouter: an API key instead of approving in the browser
    const usesKey = () => byKey || !["openrouter", "github-copilot"].includes(chosen.id);
    const renderBody = () => {
      const name = esc(chosen.name);
      const what = usesKey() ? `<label class="field"><span>${name} API key</span><input type="password" id="oc-api-key" autocomplete="off" spellcheck="false" placeholder="${{openrouter: "sk-or-v1-…", groq: "gsk_…", google: "AIza…"}[chosen.id] || "API key"}"></label>
          ${chosen.uses_test_prompt ? '<p class="muted">Use a free account key. Connecting sends a short test prompt without project data.</p>' : ""}
          <p class="t-secondary"><a href="${esc(chosen.key_url || "https://openrouter.ai/keys")}" target="_blank" rel="noopener">Get a key ↗</a></p>`
        : chosen.id === "openrouter" ? `<p class="muted">Approve it in your browser. You'll come back here connected.</p>`
        : `<div id="oc-copilot-output" class="stack gap-8"><p class="muted">GitHub asks for a one-time code, which is shown here.</p></div>`;
      return `${renderPicker()}${what}<div id="oc-connect-status" role="status" aria-live="polite"></div>`;
    };

    const dlgPromise = formDialog(
      (retryJob && pickerList.length > 1) ? "Add free AI" : `Connect ${chosen.name}`,
      `<div id="oc-connect-modal" class="stack gap-12">${renderBody()}</div>`,
      "Connect",
    );
    let closed = false;
    dlgPromise.then(() => { closed = true; });

    const wireModal = () => {
      const box = $("#oc-connect-modal");
      if (!box || closed) return;
      const setAuthBusy = (busy) => {
        authBusy = busy;
        box.querySelectorAll("[data-oc-pick]").forEach((b) => {
          b.disabled = busy;
          b.dataset.why = busy ? "Finish or cancel the current sign-in first." : "";
        });
      };
      const outcomeMessage = (res, name) => {
        if (retryJob) {
          if (res.job_resumed) return [`Connected ${name} — resuming job`, false];
          if (res.remaining_blocker) return [`Connected ${name}, but the job did not resume: ${res.remaining_blocker}`, true];
          if (res.ready === null) return [`Connected ${name} (readiness unknown)`, true];
          return [`Connected ${name}, but no eligible models are ready for this job yet.`, true];
        }
        if (res.ready === true) return [`${name} connected and ready`, false];
        if (res.ready === null) return [`Connected ${name} (readiness unknown)`, true];
        return [`Connected ${name} (no models ready yet)`, false];
      };
      const setStatus = (msg, bad = false) => {
        const st = $("#oc-connect-status");
        if (!st) return;
        st.className = bad ? "notice bad" : "muted";
        st.textContent = msg;
      };
      const redraw = () => { box.innerHTML = renderBody(); wireModal(); if (usesKey()) $("#oc-api-key")?.focus?.(); };
      box.querySelectorAll("[data-oc-pick]").forEach((btn) => {
        btn.onclick = () => {
          if (authBusy) return;
          const next = list.find((p) => p.id === btn.dataset.ocPick);
          if (!next) return;
          chosen = next;
          byKey = false;
          redraw();
        };
      });
      const connect = (body) => api("ai-providers/opencode/connect", { method: "POST", body: { provider: chosen.id, ...body, retry_job: retryJob } });
      const done = async (res) => {
        const [msg, isWarn] = outcomeMessage(res, chosen.name);
        toast(msg, isWarn);
        $("#dialog-cancel")?.click();
        await route();
      };
      // One step: its button waits while it works, and comes back if it fails.
      const attempt = async (doing, failed, work) => {
        setAuthBusy(true);
        footer(doing);
        setStatus(doing);
        try { await work(); } catch (err) {
          if (closed) return;
          setAuthBusy(false);
          footer();
          setStatus(err.message || failed, true);
        }
      };
      const approve = () => attempt("Opening OpenRouter…", "Could not start OpenRouter authorization.", async () => {
        const returnHash = retryJob ? `/jobs/${encodeURIComponent(retryJob)}` : "/config/ai";
        const res = await connect({ mode: "oauth", return_hash: returnHash });
        if (res.auth_url) {
          const back = hostedReturn(res.auth_url, res.state);
          root.OAuthReturn?.begin("openrouter", { state: back.state });  // so a return that carries only a code can still be matched
          root.location.assign(back.url);
        }
      });
      const saveKey = () => {
        const apiKey = $("#oc-api-key")?.value?.trim() || "";
        if (!apiKey) { setStatus("Paste an API key first.", true); return undefined; }
        return attempt("Checking the key…", "Could not validate API key.", async () => done(await connect({ api_key: apiKey })));
      };
      const deviceSignIn = () => attempt("Getting a code…", "GitHub Copilot sign-in failed.", async () => {
        const started = await connect({});
        const runId = started.run?.id;
        if (!runId) throw new Error("Could not start GitHub Copilot sign-in.");
        let offset = 0, log = "", finished = false, exitCode = null, shown = "";
        const decoder = new TextDecoder();
        while (!closed && !finished) {
          const out = await api(`runs/${encodeURIComponent(runId)}/output?offset=${offset}&wait=1`);
          offset = out.offset;
          const bytes = Uint8Array.from(root.atob(out.data || ""), (c) => c.charCodeAt(0));
          log += decoder.decode(bytes, { stream: !out.finished });
          finished = Boolean(out.finished);
          exitCode = out.exit_code;
          const url = log.match(/https:\/\/github\.com\/login\/device[^\s]*/)?.[0], code = log.match(/\b[A-Z0-9]{4}-[A-Z0-9]{4}\b/)?.[0];
          const outBox = $("#oc-copilot-output");
          if (closed || !outBox || !(url || code) || shown === `${url} ${code}`) continue;
          shown = `${url} ${code}`;
          outBox.innerHTML = code ? `<p class="muted">Enter this code on GitHub:</p><p><strong class="mono connect-approval-code">${esc(code)}</strong></p>` : "";
          setStatus("Waiting for you to approve it on GitHub…");
          if (url) root.Html.dialogFooter(box, { main: { label: "Open GitHub ↗", run: () => root.open(url, "_blank", "noopener") } });
        }
        if (closed) return;
        if (exitCode !== 0) throw new Error("GitHub Copilot sign-in did not complete.");
        await done(await connect({ finalize: true }));
      });
      const footer = (doing = "") => {
        const go = chosen.id === "github-copilot" ? ["Get code", deviceSignIn] : usesKey() ? ["Connect", saveKey] : ["OAuth", approve];
        const swap = chosen.id === "openrouter" ? { label: byKey ? "Use OAuth" : "Use API key", run: () => { byKey = !byKey; redraw(); }, why: doing } : null;
        root.Html.dialogFooter(box, { main: { label: go[0], run: go[1], why: doing }, other: swap });
      };
      const input = $("#oc-api-key");
      if (input) input.onkeydown = (event) => { if (event.key === "Enter") { event.preventDefault(); if (!authBusy) saveKey(); } };
      footer();
    };
    wireModal();
  }

  root.OpenCodeConnect = { open, hostedReturn };
})(window);

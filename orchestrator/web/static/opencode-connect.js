(function (root) {
  "use strict";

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

    const renderBody = () => {
      if (chosen.id === "openrouter") {
        return `
          ${renderPicker()}
          <p class="muted">Authorize OpenRouter in your browser and return here automatically. No manual key copying required.</p>
          <div class="row"><button type="button" class="btn primary" id="oc-openrouter-oauth">Continue with OpenRouter</button></div>
          <details class="fold">
            <summary>Or paste an OpenRouter API key</summary>
            <div class="stack gap-8 mt-8">
              <label class="field"><span>API key</span><input type="password" id="oc-api-key" autocomplete="off" spellcheck="false" placeholder="sk-or-v1-…"></label>
              <div class="row"><button type="button" class="btn" id="oc-save-key">Save &amp; connect</button></div>
            </div>
          </details>
          <div id="oc-connect-status" role="status" aria-live="polite"></div>
        `;
      }
      if (chosen.id === "github-copilot") {
        return `
          ${renderPicker()}
          <p class="muted">Sign in with GitHub using a one-time device code via OpenCode.</p>
          <div class="row"><button type="button" class="btn primary" id="oc-copilot-start">Start sign-in</button></div>
          <div id="oc-copilot-output" class="stack gap-8" hidden></div>
          <div id="oc-connect-status" role="status" aria-live="polite"></div>
        `;
      }
      const hint = chosen.id === "groq" ? "gsk_…" : "AIza…";
      return `
        ${renderPicker()}
        <p class="muted">1. Generate a free ${esc(chosen.name)} API key in your browser, then paste it below.</p>
        <div class="row"><a class="btn small" href="${esc(chosen.key_url)}" target="_blank" rel="noopener">Get ${esc(chosen.name)} API key ↗</a></div>
        <label class="field"><span>2. Paste ${esc(chosen.name)} API key</span><input type="password" id="oc-api-key" autocomplete="off" spellcheck="false" placeholder="${hint}"></label>
        <div class="row"><button type="button" class="btn primary" id="oc-save-key">Connect ${esc(chosen.name)}</button></div>
        <div id="oc-connect-status" role="status" aria-live="polite"></div>
      `;
    };

    const dlgPromise = formDialog(
      (retryJob && pickerList.length > 1) ? "Add free AI" : `Connect ${chosen.name}`,
      `<div id="oc-connect-modal" class="stack gap-12">${renderBody()}</div>`,
      "Done",
      { cancelLabel: "Close" },
    );
    const okBtn = $("#dialog-ok");
    if (okBtn) okBtn.hidden = true;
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
      box.querySelectorAll("[data-oc-pick]").forEach((btn) => {
        btn.onclick = () => {
          if (authBusy) return;
          const next = list.find((p) => p.id === btn.dataset.ocPick);
          if (!next) return;
          chosen = next;
          box.innerHTML = renderBody();
          wireModal();
        };
      });
      const oauthBtn = $("#oc-openrouter-oauth");
      if (oauthBtn) {
        oauthBtn.onclick = async () => {
          setAuthBusy(true);
          oauthBtn.disabled = true;
          setStatus("Opening OpenRouter authorization…");
          try {
            const returnHash = retryJob ? `/jobs/${encodeURIComponent(retryJob)}` : "/config/ai";
            const res = await api("ai-providers/opencode/connect", {
              method: "POST",
              body: { provider: "openrouter", mode: "oauth", retry_job: retryJob, return_hash: returnHash },
            });
            if (res.auth_url) {
              let authUrl = res.auth_url;
              try {
                if (root.Account?.isHosted?.()) {
                  const parsed = new URL(authUrl);
                  const cb = parsed.searchParams.get("callback_url") || "";
                  if (cb.includes("/api/opencode/openrouter/callback")) {
                    const cbUrl = new URL(cb);
                    cbUrl.pathname = "/";
                    cbUrl.searchParams.set("oc_oauth", "openrouter");
                    parsed.searchParams.set("callback_url", cbUrl.toString());
                    authUrl = parsed.toString();
                  }
                }
              } catch { /* keep server auth_url */ }
              root.location.assign(authUrl);
            }
          } catch (err) {
            setStatus(err.message || "Could not start OpenRouter authorization.", true);
            setAuthBusy(false);
            oauthBtn.disabled = false;
          }
        };
      }
      const saveBtn = $("#oc-save-key");
      if (saveBtn) {
        saveBtn.onclick = async () => {
          const input = $("#oc-api-key");
          const apiKey = input?.value?.trim() || "";
          if (!apiKey) { setStatus("Paste an API key first.", true); return; }
          setAuthBusy(true);
          saveBtn.disabled = true;
          setStatus("Validating key…");
          try {
            const res = await api("ai-providers/opencode/connect", {
              method: "POST",
              body: { provider: chosen.id, api_key: apiKey, retry_job: retryJob },
            });
            const [msg, isWarn] = outcomeMessage(res, chosen.name);
            toast(msg, isWarn);
            $("#dialog-cancel")?.click();
            await route();
          } catch (err) {
            setStatus(err.message || "Could not validate API key.", true);
            setAuthBusy(false);
            saveBtn.disabled = false;
          }
        };
      }
      const copilotBtn = $("#oc-copilot-start");
      if (copilotBtn) {
        copilotBtn.onclick = async () => {
          setAuthBusy(true);
          copilotBtn.disabled = true;
          setStatus("Starting GitHub device authorization…");
          try {
            const started = await api("ai-providers/opencode/connect", {
              method: "POST",
              body: { provider: "github-copilot", retry_job: retryJob },
            });
            const runId = started.run?.id;
            if (!runId) throw new Error("Could not start GitHub Copilot sign-in.");
            const outBox = $("#oc-copilot-output");
            let offset = 0, log = "", finished = false, exitCode = null;
            const decoder = new TextDecoder();
            while (!closed && !finished) {
              const out = await api(`runs/${encodeURIComponent(runId)}/output?offset=${offset}&wait=1`);
              offset = out.offset;
              const bytes = Uint8Array.from(root.atob(out.data || ""), (c) => c.charCodeAt(0));
              log += decoder.decode(bytes, { stream: !out.finished });
              finished = Boolean(out.finished);
              exitCode = out.exit_code;
              const urlMatch = log.match(/https:\/\/github\.com\/login\/device[^\s]*/);
              const codeMatch = log.match(/\b[A-Z0-9]{4}-[A-Z0-9]{4}\b/);
              if (outBox && (urlMatch || codeMatch)) {
                outBox.hidden = false;
                outBox.innerHTML = `
                  ${codeMatch ? `<p>Enter code: <strong><code>${esc(codeMatch[0])}</code></strong></p>` : ""}
                  ${urlMatch ? `<div class="row"><a class="btn small primary" href="${esc(urlMatch[0])}" target="_blank" rel="noopener">Open GitHub ↗</a></div>` : ""}
                `;
                setStatus("Waiting for you to approve in GitHub…");
              }
            }
            if (closed) return;
            if (exitCode !== 0) {
              setStatus("GitHub Copilot sign-in did not complete.", true);
              setAuthBusy(false);
              copilotBtn.disabled = false;
              return;
            }
            const fin = await api("ai-providers/opencode/connect", {
              method: "POST",
              body: { provider: "github-copilot", finalize: true, retry_job: retryJob },
            });
            const [msg, isWarn] = outcomeMessage(fin, "GitHub Copilot");
            toast(msg, isWarn);
            $("#dialog-cancel")?.click();
            await route();
          } catch (err) {
            setStatus(err.message || "GitHub Copilot sign-in failed.", true);
            setAuthBusy(false);
            copilotBtn.disabled = false;
          }
        };
      }
    };
    wireModal();
  }

  root.OpenCodeConnect = { open };
})(window);
